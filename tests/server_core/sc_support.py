"""Shared builders for the ``tests/server_core`` suites (this is NOT a test module).

``contracts/API_CONTRACTS.md`` freezes the public surface but leaves a handful of seams open.  Every
seam the suites had to pin is listed here, in ONE place, so a builder who disagrees with a decision
only has to touch this file (and say so in the review).

Pinned seams
------------
* ``SSEBus`` is imported from the first module that defines it among ``board_harness.server.sse``,
  ``board_harness.server.api.sse``, ``board_harness.server.state.sse``.  Constructor:
  ``SSEBus(db, *, replay_limit: int | None = None)``; ``replay_limit`` is the number of most recent events
  kept replayable for ``Last-Event-ID`` (default: implementation choice, at least a few hundred).
* ``AgentFailedError`` is imported from the first module that defines it among
  ``board_harness.server.state.engine`` / ``.errors`` / the ``state`` package.
* ``create_app`` is called with the contract keywords ``db, engine, board, shared, sse, vault, proxy,
  session_secret, agent_tokens`` where ``agent_tokens`` maps ``agent name -> raw token`` and ``vault`` /
  ``proxy`` are ``None`` (Lane 2 is not wired in these suites).  Optional extras (``testing``,
  ``session_dir``) are passed ONLY when the signature accepts them.
* ``agents.token_hash`` is the lowercase hex SHA-256 of the raw agent token.
* A pending wake is read straight from the frozen ``agents`` columns (``wake_in_flight_seq``,
  ``wake_reason``, ``wake_pending_post_ids_json``, ``wake_pending_dm_ids_json``); ``wake_reason`` uses the
  same literals as ``WakePayload.reason``.
* A turn is numbered when its wake is acknowledged (``ack_wake``): first acked wake -> ``turn_number == 1``.
* ``SessionEngine.on_usage_recorded(summary: SpendSummary)`` is the Lane-1 hook that turns a
  ``SpendSummary.new_milestone_usd`` into a ``spend_milestone`` notification (the contract does not name
  one).

Engine behaviour the tests deliberately leave open: whether ``mark_agent_failed`` / ``pause_*`` /
``interrupt_agent`` / ``restart_agent`` themselves run the stall check (the tests never depend on it), and
whether ``ack_wake`` clears the ``wake_pending_*`` columns (they are only read while ``wake_in_flight``).

Shared-folder behaviour the spec implies but does not spell out (pinned deliberately in
``test_shared_store.py``):

* ``safety.FileStatEntry`` exposes ``size``, ``mtime_ns``, ``is_symlink`` and ``symlink_target``.
* Overlap ambiguity is symmetric and retroactive: once two commands whose intervals overlap have BOTH
  reported the same path, BOTH versions carry ``ambiguous = True`` (a version cannot be trusted if another
  agent could have written the bytes that were hashed).  Overlap on different paths never marks anything.
* Deleting writes a ``deleted`` event (``blob_sha256 = None``, ``size_bytes = 0``); a same-command
  delete + create with identical SHA-256 writes ``renamed`` (with ``old_path``) for the new path and
  ``deleted`` for the old one.  Rewriting identical bytes is not a change.
* ``poll_out_of_command`` stays silent while any command is running (attribution is deferred to that
  command's report) and never credits ``user``.
* ``command_finished`` for a command whose start was lost (server restart) is attributed to the reporting
  agent, never raises.
* ``SharedDiffView.summary`` contains ``+<added>`` and ``-<removed>`` line counts, and the word ``binary``
  for binary content.
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import itertools
import json
import os
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from board_harness.core.catalog import load_catalog
from board_harness.core.db import Database
from board_harness.core.models import PostView, TurnEndResponse, utc_now_iso

# isort: split
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import SessionEngine

AGENT_NAMES: tuple[str, ...] = ("heron", "cedar", "flint")
AGENT_MODEL_ALIASES: dict[str, str] = {"heron": "opus", "cedar": "gemini", "flint": "gpt-6.1"}
SESSION_SECRET = "sess-secret-0f8e1d7c4b3a29651e0d8c7b6a594837"
SESSION_TITLE = "Refactor the tokenizer"
LOCAL_HOST = "localhost:8123"
LOCAL_ORIGIN = "http://localhost:8123"

_MTIME_NS = itertools.count(1_700_000_000_000_000_000, 1_000_000_000)


def agent_token(name: str) -> str:
    return f"agent-token-{name}-9c1f4b7e2a60d385"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def import_first(attr: str, *modules: str) -> Any:
    """Return ``attr`` from the first importable module in ``modules`` that defines it."""
    problems: list[str] = []
    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            problems.append(f"{module_name}: {exc}")
            continue
        if hasattr(module, attr):
            return getattr(module, attr)
        problems.append(f"{module_name}: no attribute {attr!r}")
    raise ImportError(f"Cannot locate {attr!r}: " + "; ".join(problems))


SSEBus = import_first(
    "SSEBus",
    "board_harness.server.sse",
    "board_harness.server.api.sse",
    "board_harness.server.state.sse",
)
AgentFailedError = import_first(
    "AgentFailedError",
    "board_harness.server.state.engine",
    "board_harness.server.state.errors",
    "board_harness.server.state",
)


def make_sse(db: Database, replay_limit: int | None = None) -> Any:
    if replay_limit is None:
        return SSEBus(db)
    return SSEBus(db, replay_limit=replay_limit)


# --------------------------------------------------------------------------------------------------
# Database seeding (the schema is frozen, so direct SQL is contract-safe)
# --------------------------------------------------------------------------------------------------
def seed_session(
    db: Database,
    *,
    title: str = SESSION_TITLE,
    network_mode: str = "open",
    status: str = "active",
    armed: bool = True,
    shared_path: str = "/Users/dev/board-harness-sessions/s1/shared",
) -> None:
    now = utc_now_iso()
    db.execute(
        "INSERT INTO session_meta (id, session_id, title, network_mode, status, stall_nudge_armed,"
        " host_shared_path, created_at, updated_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("sess-0001", title, network_mode, status, int(armed), shared_path, now, now),
    )


def seed_agent(
    db: Database,
    name: str,
    *,
    alias: str | None = None,
    state: str = "idle",
    container_alive: bool = True,
) -> None:
    model = load_catalog().resolve(alias or AGENT_MODEL_ALIASES.get(name, "opus"))
    db.execute(
        "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, model_id,"
        " reasoning_effort, context_window, state, container_alive, token_hash, openrouter_session_uuid,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            name,
            model.model_alias,
            model.display_name,
            model.provider_route,
            model.freehand_provider,
            model.model_id,
            model.reasoning_effort,
            model.context_window,
            state,
            int(container_alive),
            sha256_hex(agent_token(name).encode()),
            str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{name}.board-harness.test")),
            utc_now_iso(),
        ),
    )


def put_file(root: Path, rel: str, data: bytes | str = b"") -> Path:
    """Write ``data`` to ``root/rel`` and stamp a unique, strictly increasing mtime.

    Unique mtimes keep ``(mtime_ns, size)`` change detection deterministic on coarse-timestamp filesystems.
    """
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    stamp = next(_MTIME_NS)
    os.utime(path, ns=(stamp, stamp))
    return path


def run_shared_command(
    svc: SharedFolderService,
    root: Path,
    agent: str,
    cmd_id: str,
    *,
    start: float,
    end: float,
    write: dict[str, bytes | str] | None = None,
    remove: tuple[str, ...] = (),
) -> list[Any]:
    """Simulate one agent command: start -> filesystem effects -> finish (reporting what changed)."""
    svc.command_started(agent, cmd_id, start)
    for rel, data in (write or {}).items():
        put_file(root, rel, data)
    for rel in remove:
        (root / rel).unlink()
    return svc.command_finished(agent, cmd_id, end, sorted(write or {}), list(remove))


# --------------------------------------------------------------------------------------------------
# The engine harness
# --------------------------------------------------------------------------------------------------
@dataclass
class Harness:
    db: Database
    board: BoardService
    shared: SharedFolderService
    sse: Any
    engine: SessionEngine
    session_dir: Path
    shared_root: Path
    store_dir: Path
    agents: tuple[str, ...] = AGENT_NAMES

    # ---- raw DB peeks -------------------------------------------------------------------------
    def agent_row(self, name: str) -> sqlite3.Row:
        row = self.db.query_one("SELECT * FROM agents WHERE name = ?", (name,))
        assert row is not None, f"unknown agent {name!r}"
        return row

    def state(self, name: str) -> str:
        return str(self.agent_row(name)["state"])

    def wake_seq(self, name: str) -> int:
        return int(self.agent_row(name)["wake_in_flight_seq"])

    def wake_reason(self, name: str) -> str | None:
        value = self.agent_row(name)["wake_reason"]
        return None if value is None else str(value)

    def wake_post_ids(self, name: str) -> list[int]:
        """Post ids carried by the pending wake; only meaningful (else ``[]``) while ``wake_in_flight``."""
        row = self.agent_row(name)
        if row["state"] != "wake_in_flight":
            return []
        return [int(x) for x in json.loads(row["wake_pending_post_ids_json"])]

    def wake_dm_ids(self, name: str) -> list[int]:
        """Direct-message ids carried by the pending wake; only meaningful while ``wake_in_flight``."""
        row = self.agent_row(name)
        if row["state"] != "wake_in_flight":
            return []
        return [int(x) for x in json.loads(row["wake_pending_dm_ids_json"])]

    def turn_number(self, name: str) -> int:
        return int(self.agent_row(name)["turn_number"])

    def session_row(self) -> sqlite3.Row:
        row = self.db.query_one("SELECT * FROM session_meta WHERE id = 1")
        assert row is not None
        return row

    def session_status(self) -> str:
        return str(self.session_row()["status"])

    def nudge_armed(self) -> bool:
        return bool(self.session_row()["stall_nudge_armed"])

    def read_ids(self, name: str) -> set[int]:
        rows = self.db.query_all("SELECT post_id FROM post_reads WHERE agent_name = ?", (name,))
        return {int(r["post_id"]) for r in rows}

    def unread_ids(self, name: str) -> list[int]:
        return [p.id for p in self.board.read_unread(name, mark_read=False)]

    def unread_count(self, name: str) -> int:
        return self.board.unread_summary(name).count

    def posts(self) -> list[PostView]:
        return self.board.list_posts()

    def system_posts(self) -> list[PostView]:
        return [p for p in self.posts() if p.author == "system"]

    def dm_rows(self, name: str, direction: str | None = None) -> list[sqlite3.Row]:
        if direction is None:
            return self.db.query_all("SELECT * FROM direct_messages WHERE agent_name = ? ORDER BY id", (name,))
        return self.db.query_all(
            "SELECT * FROM direct_messages WHERE agent_name = ? AND direction = ? ORDER BY id",
            (name, direction),
        )

    # ---- drivers ------------------------------------------------------------------------------
    def ack(self, name: str) -> None:
        """Acknowledge the wake currently in flight for ``name`` (what the wrapper does after delivery)."""
        assert self.state(name) == "wake_in_flight", f"{name} is {self.state(name)}, expected wake_in_flight"
        assert self.engine.ack_wake(name, self.wake_seq(name)) is True
        assert self.state(name) == "working"

    def begin(self, problem: str = "Please design and build the tokenizer together.") -> PostView:
        """User posts the problem (post 1): every agent is woken, then acks -> all ``working``."""
        post = self.engine.post_from_user(problem)
        assert post.id == 1
        assert sorted(post.woke_agents) == sorted(self.agents)
        for name in self.agents:
            self.ack(name)
        return post

    def finish(self, name: str, reply: str = "", **kwargs: Any) -> TurnEndResponse:
        return self.engine.complete_turn(name, reply, **kwargs)

    def make_idle(self, *names: str) -> None:
        """End the current turn of each named (working) agent and assert it simply went idle."""
        for name in names:
            resp = self.finish(name)
            assert resp.action == "idle", f"{name}: expected idle, got {resp.action}"
            assert self.state(name) == "idle"

    def dm_wake(self, name: str, body: str = "ping") -> Any:
        """Wake an idle agent through a direct message and ack it (agent is now ``working``)."""
        dm = self.engine.send_dm_from_user(name, body)
        self.ack(name)
        return dm

    def assert_wake_pending(self, name: str, reason: str, resp: TurnEndResponse | None = None) -> int:
        """Assert ``name`` has a not-yet-acked wake with ``reason`` and return its ``wake_seq``.

        Accepts both valid designs for a wake produced while the agent finishes its own turn:
        ``action == "continue"`` carrying the payload, or ``action == "idle"`` with the wake delivered
        on the next poll.  Either way the database must say ``wake_in_flight`` with the same reason.
        """
        assert self.state(name) == "wake_in_flight", f"{name} is {self.state(name)}"
        assert self.wake_reason(name) == reason
        seq = self.wake_seq(name)
        assert seq >= 1
        if resp is not None and resp.action == "continue":
            assert resp.wake is not None
            assert resp.wake.reason == reason
            assert resp.wake.wake_seq == seq
        return seq

    def assert_no_wake_anywhere(self) -> None:
        for name in self.agents:
            assert self.state(name) != "wake_in_flight", f"{name} unexpectedly woken"


# --------------------------------------------------------------------------------------------------
# App construction
# --------------------------------------------------------------------------------------------------
def build_app(h: Harness, *, testing: bool | None = None, **extra: Any) -> Any:
    """Build the FastAPI app for ``h`` with the contract keywords; optional extras only if accepted."""
    from board_harness.server.api.app import create_app

    required: dict[str, Any] = {
        "db": h.db,
        "engine": h.engine,
        "board": h.board,
        "shared": h.shared,
        "sse": h.sse,
        "vault": None,
        "proxy": None,
        "session_secret": SESSION_SECRET,
        "agent_tokens": {name: agent_token(name) for name in h.agents},
    }
    optional: dict[str, Any] = {"session_dir": h.session_dir, "port": 8123, "server_port": 8123, **extra}
    if testing is not None:
        optional["testing"] = testing
    params = inspect.signature(create_app).parameters
    accepts_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    for key, value in optional.items():
        if accepts_any or key in params:
            required[key] = value
    return create_app(**required)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


Predicate = Callable[[Any], bool]
