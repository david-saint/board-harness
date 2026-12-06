"""Authoritative session state machine for board-harness.

Owns agent lifecycle states, waking rules, wake-in-flight tracking, atomic pre-idle checks,
single stall-nudge settlement (quiet vs stalled), direct messages, controls, resume, and
Mac-sleep-resilient heartbeat monitoring.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Literal

from board_harness.core.db import Database
from board_harness.core.models import (
    AgentPollResponse,
    AgentState,
    AgentStepView,
    AgentView,
    CommandEndRequest,
    CommandStartRequest,
    DirectMessageView,
    NotificationEvent,
    PostView,
    PublicAgentState,
    SessionHeaderView,
    SessionSnapshot,
    SpendSummary,
    SpendTotals,
    StatusLineResponse,
    TurnEndResponse,
    WakePayload,
    utc_now_iso,
)
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService

WakeReason = Literal["mention", "user_post", "dm", "system_failure", "stall_nudge"]


class AgentFailedError(Exception):
    """Raised when sending a direct message to a failed agent."""


class AgentNotFoundError(KeyError):
    """Raised when an unknown agent name is referenced."""


class InvalidAgentStateError(Exception):
    """Raised when an operation is invalid for the agent's current lifecycle state."""


class SessionPausedError(InvalidAgentStateError):
    """Raised when an action (such as sending a DM) is refused because the whole session is paused."""


def _public_state(internal_state: AgentState) -> PublicAgentState:
    if internal_state == "wake_in_flight":
        return "working"
    return internal_state


def _ring_tail_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Keep at most the trailing *max_bytes* of UTF-8 text without splitting a codepoint."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    tail = raw[-max_bytes:]
    idx = 0
    while idx < len(tail) and (tail[idx] & 0xC0) == 0x80:
        idx += 1
    return tail[idx:].decode("utf-8", errors="replace"), True


def _format_board_segment(unread_count: int, authors: list[str], mentions_you: int) -> str:
    if unread_count <= 0:
        return "board: 0 unread"
    base = f"board: {unread_count} unread"
    if authors:
        base += f" ({', '.join(authors)})"
    if mentions_you > 0:
        base += f", {mentions_you} mentions you"
    return base


class SessionEngine:
    """Server-side control plane state machine."""

    def __init__(
        self,
        db: Database,
        board: BoardService,
        shared: SharedFolderService,
        sse: SSEBus,
        *,
        heartbeat_timeout_s: float = 45.0,
        sleep_jump_grace_s: float = 15.0,
        sse_stdout_ring_bytes: int = 16_384,
    ) -> None:
        self.db = db
        self.board = board
        self.shared = shared
        self.sse = sse
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.sleep_jump_grace_s = sleep_jump_grace_s
        self.sse_stdout_ring_bytes = sse_stdout_ring_bytes

        self._lock = threading.RLock()
        self._pause_after_turn: set[str] = set()
        self._pending_cancel: set[str] = set()
        self._pending_restart: set[str] = set()
        self._stopping: bool = False
        self._stop_observed_agents: set[str] = set()
        # Maps waking system post_id -> excluded agent name (if any)
        self._waking_system_posts: dict[int, str | None] = {}
        # Server-authoritative per-turn tracking of what the model has actually seen (Finding #6).
        self._turn_has_model_call: set[str] = set()
        self._turn_confirmed_post_id: dict[str, int] = {}
        self._turn_pending_status_post_id: dict[str, int] = {}
        self._turn_unseen_polled_dms: dict[str, list[int]] = {}

    def _clear_turn_tracking(self, agent_name: str | None = None) -> None:
        if agent_name is None:
            self._turn_has_model_call.clear()
            self._turn_confirmed_post_id.clear()
            self._turn_pending_status_post_id.clear()
            self._turn_unseen_polled_dms.clear()
            return
        self._turn_has_model_call.discard(agent_name)
        self._turn_confirmed_post_id.pop(agent_name, None)
        self._turn_pending_status_post_id.pop(agent_name, None)
        self._turn_unseen_polled_dms.pop(agent_name, None)

    def on_model_call_started(self, agent_name: str) -> None:
        """Record that *agent_name* started a model call, promoting any pending status-line cursor."""
        with self._lock:
            self._turn_has_model_call.add(agent_name)
            pending_seen = self._turn_pending_status_post_id.pop(agent_name, None)
            if pending_seen is not None:
                prev = self._turn_confirmed_post_id.get(agent_name, 0)
                self._turn_confirmed_post_id[agent_name] = max(prev, pending_seen)
                self._turn_unseen_polled_dms.pop(agent_name, None)

    def all_live_agents_observed_stop(self) -> bool:
        """Return True once every live container-backed agent has observed `stop=True` on poll."""
        with self._lock:
            rows = self.db.query_all(
                "SELECT name, container_alive, last_heartbeat_mono FROM agents"
            )
            live_names = {
                str(r["name"])
                for r in rows
                if bool(r["container_alive"]) and r["last_heartbeat_mono"] is not None
            }
            return live_names.issubset(self._stop_observed_agents)

    # ------------------------------------------------------------------
    # Internal DB helpers
    # ------------------------------------------------------------------
    def _all_agent_names(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute("SELECT name FROM agents ORDER BY rowid ASC").fetchall()
        return [str(r["name"]) for r in rows]

    def _require_agent(self, conn: sqlite3.Connection, agent_name: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM agents WHERE name = ?", (agent_name,)).fetchone()
        if row is None:
            raise AgentNotFoundError(f"Unknown agent: {agent_name!r}")
        return row

    def _session_meta(self, conn: sqlite3.Connection) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM session_meta WHERE id = 1").fetchone()
        if row is None:
            raise RuntimeError("session_meta row (id=1) is missing.")
        return row

    def _latest_post_id(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS latest FROM posts").fetchone()
        return int(row["latest"]) if row is not None else 0

    def _row_to_dm(self, row: sqlite3.Row) -> DirectMessageView:
        return DirectMessageView(
            id=int(row["id"]),
            agent_name=str(row["agent_name"]),
            direction=row["direction"],
            body=str(row["body"]),
            delivered=bool(row["delivered"]),
            turn_number=int(row["turn_number"]) if row["turn_number"] is not None else None,
            created_at=str(row["created_at"]),
        )

    def _row_to_step(self, row: sqlite3.Row) -> AgentStepView:
        return AgentStepView(
            id=int(row["id"]),
            agent_name=str(row["agent_name"]),
            turn_number=int(row["turn_number"]),
            step_kind=row["step_kind"],
            cmd_id=str(row["cmd_id"]) if row["cmd_id"] is not None else None,
            description=str(row["description"]),
            command=str(row["command"]),
            exit_code=int(row["exit_code"]) if row["exit_code"] is not None else None,
            output_preview=str(row["output_preview"]),
            output_truncated=bool(row["output_truncated"]),
            linked_post_id=int(row["linked_post_id"]) if row["linked_post_id"] is not None else None,
            linked_file_path=str(row["linked_file_path"]) if row["linked_file_path"] is not None else None,
            linked_file_version=(
                int(row["linked_file_version"]) if row["linked_file_version"] is not None else None
            ),
            started_at=str(row["started_at"]),
            ended_at=str(row["ended_at"]) if row["ended_at"] is not None else None,
        )

    def _agent_spend(self, conn: sqlite3.Connection, agent_name: str) -> SpendTotals:
        rows = conn.execute(
            "SELECT input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, "
            "reasoning_tokens, cost_usd, cost_known FROM spend_ledger WHERE agent_name = ?",
            (agent_name,),
        ).fetchall()
        if not rows:
            return SpendTotals()
        input_tokens = sum(int(r["input_tokens"]) for r in rows)
        cached_input_tokens = sum(int(r["cached_input_tokens"]) for r in rows)
        cache_write_tokens = sum(int(r["cache_write_tokens"]) for r in rows)
        output_tokens = sum(int(r["output_tokens"]) for r in rows)
        reasoning_tokens = sum(int(r["reasoning_tokens"]) for r in rows)
        cost_known = all(bool(r["cost_known"]) for r in rows)
        cost_usd = sum(float(r["cost_usd"]) for r in rows if bool(r["cost_known"]))
        return SpendTotals(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            cost_usd=cost_usd,
            cost_known=cost_known,
        )

    def _session_spend_usd(self, conn: sqlite3.Connection) -> float:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM spend_ledger WHERE cost_known = 1"
        ).fetchone()
        return float(row["total"]) if row is not None else 0.0

    def _undelivered_dm_ids(self, conn: sqlite3.Connection, agent_name: str) -> list[int]:
        rows = conn.execute(
            "SELECT id FROM direct_messages "
            "WHERE agent_name = ? AND direction = 'user_to_agent' AND delivered = 0 "
            "ORDER BY id ASC",
            (agent_name,),
        ).fetchall()
        return [int(r["id"]) for r in rows]

    @staticmethod
    def _slim_agent_payload(view: AgentView) -> dict[str, object]:
        return view.model_dump(mode="json", exclude={"recent_steps", "direct_messages"})

    def _build_agent_state_payload(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, object]:
        """Build a slim SSE `agent_state` payload without full transcript/DM lists."""
        name = str(row["name"])
        internal_state: AgentState = row["state"]
        return {
            "name": name,
            "model_alias": str(row["model_alias"]),
            "display_name": str(row["display_name"]),
            "provider_route": row["provider_route"],
            "freehand_provider": row["freehand_provider"],
            "model_id": str(row["model_id"]),
            "reasoning_effort": str(row["reasoning_effort"]),
            "state": _public_state(internal_state),
            "internal_state": internal_state,
            "container_alive": bool(row["container_alive"]),
            "turn_number": int(row["turn_number"]),
            "turn_started_at": str(row["turn_started_at"]) if row["turn_started_at"] is not None else None,
            "current_activity_desc": (
                str(row["current_activity_desc"]) if row["current_activity_desc"] is not None else None
            ),
            "current_activity_cmd": (
                str(row["current_activity_cmd"]) if row["current_activity_cmd"] is not None else None
            ),
            "current_activity_started_at": (
                str(row["current_activity_started_at"])
                if row["current_activity_started_at"] is not None
                else None
            ),
            "last_failure_reason": (
                str(row["last_failure_reason"]) if row["last_failure_reason"] is not None else None
            ),
            "last_failed_at": str(row["last_failed_at"]) if row["last_failed_at"] is not None else None,
            "last_restarted_at": (
                str(row["last_restarted_at"]) if row["last_restarted_at"] is not None else None
            ),
            "spend": self._agent_spend(conn, name).model_dump(mode="json"),
        }

    def _build_agent_view(self, conn: sqlite3.Connection, row: sqlite3.Row) -> AgentView:
        name = str(row["name"])
        internal_state: AgentState = row["state"]
        step_rows = conn.execute(
            "SELECT * FROM agent_steps WHERE agent_name = ? ORDER BY id ASC",
            (name,),
        ).fetchall()
        dm_rows = conn.execute(
            "SELECT * FROM direct_messages WHERE agent_name = ? ORDER BY id ASC",
            (name,),
        ).fetchall()
        return AgentView(
            name=name,
            model_alias=str(row["model_alias"]),
            display_name=str(row["display_name"]),
            provider_route=row["provider_route"],
            freehand_provider=row["freehand_provider"],
            model_id=str(row["model_id"]),
            reasoning_effort=str(row["reasoning_effort"]),
            state=_public_state(internal_state),
            internal_state=internal_state,
            container_alive=bool(row["container_alive"]),
            turn_number=int(row["turn_number"]),
            turn_started_at=str(row["turn_started_at"]) if row["turn_started_at"] is not None else None,
            current_activity_desc=(
                str(row["current_activity_desc"]) if row["current_activity_desc"] is not None else None
            ),
            current_activity_cmd=(
                str(row["current_activity_cmd"]) if row["current_activity_cmd"] is not None else None
            ),
            current_activity_started_at=(
                str(row["current_activity_started_at"])
                if row["current_activity_started_at"] is not None
                else None
            ),
            last_failure_reason=(
                str(row["last_failure_reason"]) if row["last_failure_reason"] is not None else None
            ),
            last_failed_at=str(row["last_failed_at"]) if row["last_failed_at"] is not None else None,
            last_restarted_at=(
                str(row["last_restarted_at"]) if row["last_restarted_at"] is not None else None
            ),
            spend=self._agent_spend(conn, name),
            recent_steps=[self._row_to_step(r) for r in step_rows],
            direct_messages=[self._row_to_dm(r) for r in dm_rows],
        )

    def _build_session_header(self, conn: sqlite3.Connection) -> SessionHeaderView:
        meta = self._session_meta(conn)
        return SessionHeaderView(
            session_id=str(meta["session_id"]),
            title=str(meta["title"]),
            network_mode=meta["network_mode"],
            status=meta["status"],
            spend_usd=self._session_spend_usd(conn),
            spend_alert_step_usd=float(meta["spend_alert_step_usd"]),
            host_shared_path=str(meta["host_shared_path"]),
            created_at=str(meta["created_at"]),
            updated_at=str(meta["updated_at"]),
        )

    def _build_wake_payload(self, conn: sqlite3.Connection, row: sqlite3.Row) -> WakePayload:
        agent_name = str(row["name"])
        post_ids = [int(x) for x in json.loads(row["wake_pending_post_ids_json"])]
        dm_ids = [int(x) for x in json.loads(row["wake_pending_dm_ids_json"])]
        posts = self.board.get_posts_by_ids(post_ids)
        dms: list[DirectMessageView] = []
        if dm_ids:
            placeholders = ", ".join("?" for _ in dm_ids)
            dm_rows = conn.execute(
                f"SELECT * FROM direct_messages WHERE id IN ({placeholders}) ORDER BY id ASC",
                tuple(dm_ids),
            ).fetchall()
            dms = [self._row_to_dm(r) for r in dm_rows]

        unread_rows = conn.execute(
            "SELECT p.id FROM posts p "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM post_reads r WHERE r.agent_name = ? AND r.post_id = p.id"
            ")",
            (agent_name,),
        ).fetchall()
        waking_set = set(post_ids)
        other_unread = sum(1 for r in unread_rows if int(r["id"]) not in waking_set)

        reason: WakeReason = row["wake_reason"] or "user_post"
        nudge_text = str(row["wake_prompt"]) if row["wake_prompt"] is not None else None
        return WakePayload(
            wake_seq=int(row["wake_in_flight_seq"]),
            reason=reason,
            posts=posts,
            other_unread_count=other_unread,
            direct_messages=dms,
            nudge_text=nudge_text,
        )

    def _schedule_wake(
        self,
        conn: sqlite3.Connection,
        agent_name: str,
        *,
        reason: WakeReason,
        post_ids: list[int] | None = None,
        dm_ids: list[int] | None = None,
        nudge_text: str | None = None,
    ) -> WakePayload:
        row = self._require_agent(conn, agent_name)
        new_seq = int(row["wake_in_flight_seq"]) + 1
        p_ids = [int(x) for x in (post_ids or [])]
        d_ids = [int(x) for x in (dm_ids or [])]

        conn.execute(
            "UPDATE agents SET "
            "state = 'wake_in_flight', "
            "wake_in_flight_seq = ?, "
            "wake_reason = ?, "
            "wake_pending_post_ids_json = ?, "
            "wake_pending_dm_ids_json = ?, "
            "wake_prompt = ? "
            "WHERE name = ?",
            (
                new_seq,
                reason,
                json.dumps(p_ids),
                json.dumps(d_ids),
                nudge_text,
                agent_name,
            ),
        )
        updated = self._require_agent(conn, agent_name)
        return self._build_wake_payload(conn, updated)

    # ------------------------------------------------------------------
    # Public queries
    # ------------------------------------------------------------------
    def get_agent_view(self, agent_name: str) -> AgentView:
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            return self._build_agent_view(conn, row)

    def get_agent_transcript(self, agent_name: str) -> list[AgentStepView]:
        with self._lock, self.db.transaction() as conn:
            self._require_agent(conn, agent_name)
            rows = conn.execute(
                "SELECT * FROM agent_steps WHERE agent_name = ? ORDER BY id ASC",
                (agent_name,),
            ).fetchall()
            return [self._row_to_step(r) for r in rows]

    def get_command_output_record(
        self, agent_name: str, cmd_id: str
    ) -> tuple[str, str | None] | None:
        """Return ``(output_preview, output_full_path)`` for a command step, or None."""
        with self._lock, self.db.transaction() as conn:
            self._require_agent(conn, agent_name)
            row = conn.execute(
                "SELECT output_preview, output_full_path FROM agent_steps "
                "WHERE agent_name = ? AND cmd_id = ? ORDER BY id DESC LIMIT 1",
                (agent_name, cmd_id),
            ).fetchone()
            if row is None:
                return None
            full_path = str(row["output_full_path"]) if row["output_full_path"] is not None else None
            return str(row["output_preview"]), full_path

    def get_snapshot(self) -> SessionSnapshot:
        with self._lock, self.db.transaction() as conn:
            header = self._build_session_header(conn)
            agent_rows = conn.execute("SELECT * FROM agents ORDER BY rowid ASC").fetchall()
            agents = [self._build_agent_view(conn, r) for r in agent_rows]
        posts = self.board.list_posts()
        shared_files = self.shared.list_files()
        return SessionSnapshot(
            last_event_id=self.sse.last_event_id(),
            session=header,
            posts=posts,
            agents=agents,
            shared_files=shared_files,
        )

    # ------------------------------------------------------------------
    # Board posting & waking
    # ------------------------------------------------------------------
    def post_from_user(self, body: str) -> PostView:
        BoardService.validate_body(body)
        woken_payloads: list[dict[str, object]] = []
        session_header: SessionHeaderView | None = None

        with self._lock, self.db.transaction() as conn:
            agent_names = self._all_agent_names(conn)
            post = self.board.create_post(
                "user",
                body,
                valid_agent_names=set(agent_names),
                woke_agents=[],
                notified_user=False,
            )
            meta = self._session_meta(conn)
            woke: list[str] = []
            if meta["status"] != "paused":
                rows = conn.execute(
                    "SELECT name FROM agents WHERE state = 'idle' ORDER BY rowid ASC"
                ).fetchall()
                for r in rows:
                    target = str(r["name"])
                    self._schedule_wake(conn, target, reason="user_post", post_ids=[post.id])
                    woke.append(target)
                now = utc_now_iso()
                conn.execute(
                    "UPDATE session_meta SET stall_nudge_armed = 1, status = 'active', updated_at = ? "
                    "WHERE id = 1",
                    (now,),
                )
                if woke:
                    self.board.update_post_woke(post.id, woke)
                    post = post.model_copy(update={"woke_agents": woke})
                woken_payloads = [
                    self._build_agent_state_payload(conn, self._require_agent(conn, n)) for n in woke
                ]
                session_header = self._build_session_header(conn)

        self.sse.publish("post", post)
        for payload in woken_payloads:
            self.sse.publish("agent_state", payload)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        return post

    def post_from_agent(self, agent_name: str, body: str) -> PostView:
        BoardService.validate_body(body)
        woken_payloads: list[dict[str, object]] = []
        session_header: SessionHeaderView | None = None
        notify_user = False

        with self._lock, self.db.transaction() as conn:
            self._require_agent(conn, agent_name)
            agent_names = self._all_agent_names(conn)
            valid_set = set(agent_names)
            post = self.board.create_post(
                agent_name,
                body,
                valid_agent_names=valid_set,
                woke_agents=[],
                notified_user=False,
            )
            notify_user = "user" in post.mentions
            meta = self._session_meta(conn)
            woke: list[str] = []
            if meta["status"] != "paused":
                if "all" in post.mentions:
                    candidates = [n for n in agent_names if n != agent_name]
                else:
                    candidates = [m for m in post.mentions if m in valid_set and m != agent_name]

                for target in candidates:
                    row = self._require_agent(conn, target)
                    if row["state"] == "idle":
                        self._schedule_wake(conn, target, reason="mention", post_ids=[post.id])
                        woke.append(target)

                now = utc_now_iso()
                new_status = "active" if (woke or meta["status"] in ("quiet", "stalled")) else meta["status"]
                conn.execute(
                    "UPDATE session_meta SET stall_nudge_armed = 1, status = ?, updated_at = ? WHERE id = 1",
                    (new_status, now),
                )
                session_header = self._build_session_header(conn)
                woken_payloads = [
                    self._build_agent_state_payload(conn, self._require_agent(conn, n)) for n in woke
                ]

            if woke or notify_user:
                self.board.update_post_woke(post.id, woke, notified_user=notify_user)
                post = post.model_copy(update={"woke_agents": woke, "notified_user": notify_user})

        self.sse.publish("post", post)
        for payload in woken_payloads:
            self.sse.publish("agent_state", payload)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        if notify_user:
            self.sse.publish(
                "notification",
                NotificationEvent(
                    kind="mention_user",
                    title=f"{agent_name} mentioned @user",
                    body=post.body[:240],
                    agent_name=agent_name,
                    post_id=post.id,
                ),
            )
        return post

    def post_system_notice(
        self,
        body: str,
        *,
        wake_idle_peers: bool = False,
        exclude_agent: str | None = None,
    ) -> PostView:
        BoardService.validate_body(body)
        woken_payloads: list[dict[str, object]] = []

        session_header: SessionHeaderView | None = None
        with self._lock, self.db.transaction() as conn:
            agent_names = self._all_agent_names(conn)
            post = self.board.create_post(
                "system",
                body,
                valid_agent_names=set(agent_names),
                woke_agents=[],
                notified_user=False,
            )
            woke: list[str] = []
            if wake_idle_peers:
                self._waking_system_posts[post.id] = exclude_agent
                meta = self._session_meta(conn)
                if meta["status"] != "paused":
                    for target in agent_names:
                        if target == exclude_agent:
                            continue
                        row = self._require_agent(conn, target)
                        if row["state"] == "idle":
                            self._schedule_wake(
                                conn, target, reason="system_failure", post_ids=[post.id]
                            )
                            woke.append(target)
                    if woke:
                        self.board.update_post_woke(post.id, woke)
                        post = post.model_copy(update={"woke_agents": woke})
                        conn.execute(
                            "UPDATE session_meta SET status = 'active', updated_at = ? WHERE id = 1",
                            (utc_now_iso(),),
                        )
                        session_header = self._build_session_header(conn)
                        woken_payloads = [
                            self._build_agent_state_payload(conn, self._require_agent(conn, n))
                            for n in woke
                        ]

        self.sse.publish("post", post)
        for payload in woken_payloads:
            self.sse.publish("agent_state", payload)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        return post

    # ------------------------------------------------------------------
    # Direct messages
    # ------------------------------------------------------------------
    def send_dm_from_user(self, agent_name: str, body: str) -> DirectMessageView:
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Direct message body cannot be empty.")

        woken_payload: dict[str, object] | None = None
        session_header: SessionHeaderView | None = None
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            state: AgentState = row["state"]
            if state == "failed":
                raise AgentFailedError(
                    f"Agent {agent_name!r} is failed; restart it before sending a direct message."
                )
            meta = self._session_meta(conn)
            if meta["status"] == "paused":
                raise SessionPausedError(
                    "Session is paused; unpause the session before sending a direct message."
                )

            now = utc_now_iso()
            cur = conn.execute(
                "INSERT INTO direct_messages (agent_name, direction, body, delivered, turn_number, created_at) "
                "VALUES (?, 'user_to_agent', ?, 0, NULL, ?)",
                (agent_name, body, now),
            )
            dm_id = int(cur.lastrowid)  # type: ignore[arg-type]
            dm = DirectMessageView(
                id=dm_id,
                agent_name=agent_name,
                direction="user_to_agent",
                body=body,
                delivered=False,
                turn_number=None,
                created_at=now,
            )

            if state == "idle":
                pending_dms = self._undelivered_dm_ids(conn, agent_name)
                self._schedule_wake(conn, agent_name, reason="dm", dm_ids=pending_dms)
                if meta["status"] in ("quiet", "stalled"):
                    conn.execute(
                        "UPDATE session_meta SET status = 'active', updated_at = ? WHERE id = 1",
                        (now,),
                    )
                    session_header = self._build_session_header(conn)
                woken_payload = self._build_agent_state_payload(
                    conn, self._require_agent(conn, agent_name)
                )
            elif state == "paused":
                # Wake for exactly 1 turn and return to paused afterwards.
                pending_dms = self._undelivered_dm_ids(conn, agent_name)
                self._pause_after_turn.add(agent_name)
                self._schedule_wake(conn, agent_name, reason="dm", dm_ids=pending_dms)
                woken_payload = self._build_agent_state_payload(
                    conn, self._require_agent(conn, agent_name)
                )
            # If working or wake_in_flight: stays queued (delivered=0) for mid-turn poll or pre-idle check.

        self.sse.publish("dm", dm)
        if woken_payload is not None:
            self.sse.publish("agent_state", woken_payload)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        return dm

    # ------------------------------------------------------------------
    # Agent polling, wake acknowledgement, status line, turn end
    # ------------------------------------------------------------------
    def poll_agent(self, agent_name: str) -> AgentPollResponse:
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            state: AgentState = row["state"]
            wake: WakePayload | None = None
            queued_dms: list[DirectMessageView] = []

            if state == "wake_in_flight":
                wake = self._build_wake_payload(conn, row)
            elif state == "working":
                dm_rows = conn.execute(
                    "SELECT * FROM direct_messages "
                    "WHERE agent_name = ? AND direction = 'user_to_agent' AND delivered = 0 "
                    "ORDER BY id ASC",
                    (agent_name,),
                ).fetchall()
                if dm_rows:
                    turn_num = int(row["turn_number"])
                    dm_ids = [int(r["id"]) for r in dm_rows]
                    placeholders = ", ".join("?" for _ in dm_ids)
                    conn.execute(
                        f"UPDATE direct_messages SET delivered = 1, turn_number = ? "
                        f"WHERE id IN ({placeholders})",
                        (turn_num, *dm_ids),
                    )
                    queued_dms = [
                        self._row_to_dm(r).model_copy(update={"delivered": True, "turn_number": turn_num})
                        for r in dm_rows
                    ]
                    if agent_name in self._turn_has_model_call:
                        self._turn_unseen_polled_dms.setdefault(agent_name, []).extend(dm_ids)

            cancel = agent_name in self._pending_cancel
            if cancel:
                self._pending_cancel.discard(agent_name)

            restart = agent_name in self._pending_restart
            if restart:
                self._pending_restart.discard(agent_name)

            if self._stopping:
                self._stop_observed_agents.add(agent_name)

            return AgentPollResponse(
                wake=wake,
                queued_dms=queued_dms,
                cancel=cancel,
                stop=self._stopping,
                restart=restart,
            )

    def ack_wake(self, agent_name: str, wake_seq: int) -> bool:
        updated_payload: dict[str, object] | None = None
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            if row["state"] != "wake_in_flight":
                return False
            if int(row["wake_in_flight_seq"]) != int(wake_seq):
                return False

            post_ids = [int(x) for x in json.loads(row["wake_pending_post_ids_json"])]
            dm_ids = [int(x) for x in json.loads(row["wake_pending_dm_ids_json"])]
            new_turn = int(row["turn_number"]) + 1
            now = utc_now_iso()

            if post_ids:
                self.board.mark_posts_read(agent_name, post_ids)

            if dm_ids:
                placeholders = ", ".join("?" for _ in dm_ids)
                conn.execute(
                    f"UPDATE direct_messages SET delivered = 1, turn_number = ? "
                    f"WHERE id IN ({placeholders})",
                    (new_turn, *dm_ids),
                )

            prev_seen = int(row["last_seen_board_post_id"])
            new_seen = max(prev_seen, max(post_ids)) if post_ids else prev_seen
            self._clear_turn_tracking(agent_name)
            self._turn_confirmed_post_id[agent_name] = new_seen

            conn.execute(
                "UPDATE agents SET "
                "state = 'working', "
                "turn_number = ?, "
                "turn_started_at = ?, "
                "last_seen_board_post_id = ?, "
                "wake_pending_post_ids_json = '[]', "
                "wake_pending_dm_ids_json = '[]', "
                "wake_reason = NULL, "
                "wake_prompt = NULL "
                "WHERE name = ?",
                (new_turn, now, new_seen, agent_name),
            )
            updated_payload = self._build_agent_state_payload(
                conn, self._require_agent(conn, agent_name)
            )

        if updated_payload is not None:
            self.sse.publish("agent_state", updated_payload)
        return True

    def fetch_status_line(self, agent_name: str) -> StatusLineResponse:
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            summary = self.board.unread_summary(agent_name)
            prev_shared_seq = int(row["last_status_shared_seq"])
            changes, new_shared_seq = self.shared.unseen_changes_for(agent_name, prev_shared_seq)
            board_segment = _format_board_segment(
                summary.count, summary.authors, summary.mentions_you_count
            )
            shared_segment = self.shared.format_status_segment(changes)

            conn.execute(
                "UPDATE agents SET last_seen_board_post_id = ?, last_status_shared_seq = ? WHERE name = ?",
                (summary.latest_post_id, new_shared_seq, agent_name),
            )
            self._turn_pending_status_post_id[agent_name] = summary.latest_post_id
            return StatusLineResponse(
                board_segment=board_segment,
                shared_segment=shared_segment,
                last_seen_board_post_id=summary.latest_post_id,
                last_status_shared_seq=new_shared_seq,
            )

    def _find_unseen_waking_posts(
        self, conn: sqlite3.Connection, agent_name: str, cursor_post_id: int
    ) -> tuple[list[int], WakeReason | None]:
        rows = conn.execute(
            "SELECT p.* FROM posts p "
            "WHERE p.id > ? "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM post_reads r WHERE r.agent_name = ? AND r.post_id = p.id"
            ") ORDER BY p.id ASC",
            (int(cursor_post_id), agent_name),
        ).fetchall()

        waking_ids: list[int] = []
        has_user = False
        has_failure = False
        has_mention = False
        target = agent_name.lower()

        for row in rows:
            pid = int(row["id"])
            author = str(row["author"])
            if author == agent_name:
                continue
            if author == "user":
                waking_ids.append(pid)
                has_user = True
            elif author == "system":
                if pid in self._waking_system_posts and self._waking_system_posts[pid] != agent_name:
                    waking_ids.append(pid)
                    has_failure = True
            else:
                mentions = list(json.loads(row["mentions_json"]))
                if target in mentions or "all" in mentions:
                    waking_ids.append(pid)
                    has_mention = True

        if not waking_ids:
            return [], None
        if has_user:
            return waking_ids, "user_post"
        if has_failure:
            return waking_ids, "system_failure"
        if has_mention:
            return waking_ids, "mention"
        return waking_ids, "user_post"

    def _evaluate_settlement(
        self,
        conn: sqlite3.Connection,
        finishing_agent: str,
        *,
        allow_stall_nudge: bool = True,
    ) -> tuple[
        WakePayload | None,
        list[dict[str, object]],
        SessionHeaderView | None,
        NotificationEvent | None,
    ]:
        meta = self._session_meta(conn)
        if meta["status"] == "paused":
            return None, [], None, None

        agent_rows = conn.execute("SELECT * FROM agents ORDER BY rowid ASC").fetchall()
        active_rows = [r for r in agent_rows if r["state"] not in ("paused", "failed")]
        if not active_rows:
            if (
                agent_rows
                and any(r["state"] == "failed" for r in agent_rows)
                and str(meta["status"]) != "failed"
            ):
                conn.execute(
                    "UPDATE session_meta SET status = 'failed', updated_at = ? WHERE id = 1",
                    (utc_now_iso(),),
                )
                return None, [], self._build_session_header(conn), None
            return None, [], None, None

        if any(r["state"] != "idle" for r in active_rows):
            return None, [], None, None

        holders: list[tuple[str, int]] = []
        for r in active_rows:
            name = str(r["name"])
            cnt = self.board.unread_summary(name).count
            if cnt > 0:
                holders.append((name, cnt))

        now = utc_now_iso()
        prev_status = str(meta["status"])

        if not holders:
            conn.execute(
                "UPDATE session_meta SET status = 'quiet', updated_at = ? WHERE id = 1",
                (now,),
            )
            header = self._build_session_header(conn)
            notif = None
            if prev_status != "quiet":
                notif = NotificationEvent(
                    kind="session_quiet",
                    title="Session is quiet",
                    body="All active agents are idle with no unread board posts.",
                )
            return None, [], header, notif

        latest_post_id = self._latest_post_id(conn)
        armed = bool(meta["stall_nudge_armed"])
        last_nudged_at = (
            int(meta["stall_nudged_at_post_id"])
            if meta["stall_nudged_at_post_id"] is not None
            else None
        )

        if allow_stall_nudge and armed and (last_nudged_at is None or latest_post_id > last_nudged_at):
            conn.execute(
                "UPDATE session_meta SET status = 'active', stall_nudged_at_post_id = ?, updated_at = ? "
                "WHERE id = 1",
                (latest_post_id, now),
            )
            nudged_payloads: list[dict[str, object]] = []
            finishing_wake: WakePayload | None = None
            for name, unread_cnt in holders:
                noun = "post" if unread_cnt == 1 else "posts"
                nudge_text = (
                    f"All active agents are idle. You have {unread_cnt} unread board {noun}."
                )
                payload = self._schedule_wake(
                    conn,
                    name,
                    reason="stall_nudge",
                    post_ids=[],
                    dm_ids=[],
                    nudge_text=nudge_text,
                )
                nudged_payloads.append(
                    self._build_agent_state_payload(conn, self._require_agent(conn, name))
                )
                if name == finishing_agent:
                    finishing_wake = payload
            header = self._build_session_header(conn)
            return finishing_wake, nudged_payloads, header, None

        # Already nudged at this post id (or nudge disarmed on resume) -> stalled.
        conn.execute(
            "UPDATE session_meta SET status = 'stalled', updated_at = ? WHERE id = 1",
            (now,),
        )
        header = self._build_session_header(conn)
        notif = None
        if prev_status != "stalled":
            holder_names = ", ".join(name for name, _ in holders)
            notif = NotificationEvent(
                kind="session_stalled",
                title="Session stalled",
                body=f"All active agents are idle with unread posts remaining ({holder_names}).",
            )
        return None, [], header, notif

    def complete_turn(
        self,
        agent_name: str,
        reply_text: str,
        *,
        last_seen_post_id: int | None = None,
    ) -> TurnEndResponse:
        reply_dm: DirectMessageView | None = None
        dm_notif: NotificationEvent | None = None
        settlement_notif: NotificationEvent | None = None
        changed_payloads: list[dict[str, object]] = []
        session_header: SessionHeaderView | None = None

        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            state: AgentState = row["state"]
            if state != "working":
                raise InvalidAgentStateError(
                    f"Cannot complete turn for agent {agent_name!r} in state {state!r}; expected 'working'."
                )
            turn_num = int(row["turn_number"])
            now = utc_now_iso()
            self._pending_cancel.discard(agent_name)
            clear_after.append(agent_name)

            had_model_call = agent_name in self._turn_has_model_call
            confirmed_seen = self._turn_confirmed_post_id.get(agent_name)
            unseen_polled_dms = list(self._turn_unseen_polled_dms.get(agent_name, ()))
            self._clear_turn_tracking(agent_name)

            # Finding #6: DMs handed out by /agent/poll during the final model call were never
            # pulled by Freehand's take_pending(). Reset them to undelivered so this turn-end
            # check starts a follow-up turn instead of dropping them (and does not emit a false
            # dm_reply notification for a DM this turn never saw).
            if unseen_polled_dms:
                placeholders = ", ".join("?" for _ in unseen_polled_dms)
                conn.execute(
                    f"UPDATE direct_messages SET delivered = 0, turn_number = NULL "
                    f"WHERE agent_name = ? AND id IN ({placeholders})",
                    (agent_name, *unseen_polled_dms),
                )

            # Check whether this turn handled a user DM (either waking DM or mid-turn queued DM).
            dm_turn_row = conn.execute(
                "SELECT 1 FROM direct_messages "
                "WHERE agent_name = ? AND direction = 'user_to_agent' AND delivered = 1 AND turn_number = ? "
                "LIMIT 1",
                (agent_name, turn_num),
            ).fetchone()
            had_dm = dm_turn_row is not None

            if isinstance(reply_text, str) and reply_text.strip():
                cur = conn.execute(
                    "INSERT INTO direct_messages "
                    "(agent_name, direction, body, delivered, turn_number, created_at) "
                    "VALUES (?, 'agent_to_user', ?, 1, ?, ?)",
                    (agent_name, reply_text, turn_num, now),
                )
                reply_dm = DirectMessageView(
                    id=int(cur.lastrowid),  # type: ignore[arg-type]
                    agent_name=agent_name,
                    direction="agent_to_user",
                    body=reply_text,
                    delivered=True,
                    turn_number=turn_num,
                    created_at=now,
                )
                if had_dm:
                    dm_notif = NotificationEvent(
                        kind="dm_reply",
                        title=f"{agent_name} replied to your message",
                        body=reply_text[:240],
                        agent_name=agent_name,
                    )

            # Clear live activity on turn end.
            conn.execute(
                "UPDATE agents SET "
                "current_activity_desc = NULL, "
                "current_activity_cmd = NULL, "
                "current_activity_started_at = NULL "
                "WHERE name = ?",
                (agent_name,),
            )

            meta = self._session_meta(conn)
            session_paused = meta["status"] == "paused"
            if had_model_call and confirmed_seen is not None:
                cursor = (
                    min(int(last_seen_post_id), confirmed_seen)
                    if last_seen_post_id is not None
                    else confirmed_seen
                )
            else:
                cursor = (
                    int(last_seen_post_id)
                    if last_seen_post_id is not None
                    else int(row["last_seen_board_post_id"])
                )

            undelivered_dm_ids = (
                [] if session_paused else self._undelivered_dm_ids(conn, agent_name)
            )

            # If paused while working (or executing a 1-turn DM while paused), deliver any
            # remaining queued DMs (still cut off from the board) before settling to paused.
            if agent_name in self._pause_after_turn:
                if undelivered_dm_ids:
                    conn.execute(
                        "UPDATE agents SET last_seen_board_post_id = ? WHERE name = ?",
                        (cursor, agent_name),
                    )
                    wake = self._schedule_wake(
                        conn,
                        agent_name,
                        reason="dm",
                        post_ids=[],
                        dm_ids=undelivered_dm_ids,
                    )
                    changed_payloads.append(
                        self._build_agent_state_payload(conn, self._require_agent(conn, agent_name))
                    )
                    response = TurnEndResponse(action="continue", wake=wake)
                else:
                    self._pause_after_turn.discard(agent_name)
                    conn.execute(
                        "UPDATE agents SET state = 'paused', turn_started_at = NULL WHERE name = ?",
                        (agent_name,),
                    )
                    changed_payloads.append(
                        self._build_agent_state_payload(conn, self._require_agent(conn, agent_name))
                    )
                    _, nudged_payloads, session_header, settlement_notif = self._evaluate_settlement(
                        conn, agent_name
                    )
                    changed_payloads.extend(nudged_payloads)
                    response = TurnEndResponse(action="paused", wake=None)
            else:
                waking_post_ids: list[int] = []
                post_reason: WakeReason | None = None
                if not session_paused:
                    waking_post_ids, post_reason = self._find_unseen_waking_posts(
                        conn, agent_name, cursor
                    )

                if waking_post_ids or undelivered_dm_ids:
                    conn.execute(
                        "UPDATE agents SET last_seen_board_post_id = ? WHERE name = ?",
                        (cursor, agent_name),
                    )
                    reason: WakeReason = (
                        post_reason if post_reason is not None else "dm"
                    )
                    wake = self._schedule_wake(
                        conn,
                        agent_name,
                        reason=reason,
                        post_ids=waking_post_ids,
                        dm_ids=undelivered_dm_ids,
                    )
                    changed_payloads.append(
                        self._build_agent_state_payload(conn, self._require_agent(conn, agent_name))
                    )
                    response = TurnEndResponse(action="continue", wake=wake)
                else:
                    latest_post_id = self._latest_post_id(conn)
                    conn.execute(
                        "UPDATE agents SET state = 'idle', turn_started_at = NULL, "
                        "last_seen_board_post_id = ? WHERE name = ?",
                        (max(cursor, latest_post_id), agent_name),
                    )
                    finishing_wake, nudged_payloads, session_header, settlement_notif = (
                        self._evaluate_settlement(conn, agent_name)
                    )
                    if finishing_wake is not None:
                        changed_payloads.extend(nudged_payloads)
                        response = TurnEndResponse(action="continue", wake=finishing_wake)
                    else:
                        changed_payloads.append(
                            self._build_agent_state_payload(
                                conn, self._require_agent(conn, agent_name)
                            )
                        )
                        changed_payloads.extend(nudged_payloads)
                        response = TurnEndResponse(action="idle", wake=None)

        if reply_dm is not None:
            self.sse.publish("dm", reply_dm)
        for payload in changed_payloads:
            self.sse.publish("agent_state", payload)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        if dm_notif is not None:
            self.sse.publish("notification", dm_notif)
        if settlement_notif is not None:
            self.sse.publish("notification", settlement_notif)

        return response

    # ------------------------------------------------------------------
    # Agent & session controls
    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def _clear_commands_after_commit(self) -> Iterator[list[str | None]]:
        """Collect agents whose active shared-folder commands must be cleared, and clear them on exit.

        Lock order is shared-folder lock first, database second: the poller and command-end hold the
        shared-folder lock and then need the database. The engine must therefore never wait for the
        shared-folder lock while it holds a database transaction, or the two sides deadlock. Enter
        this *before* ``self.db.transaction()`` in the same ``with`` statement so it exits after the
        commit, still under the engine lock. Nothing is cleared if the transaction raises.
        """
        pending: list[str | None] = []
        yield pending
        for agent_name in pending:
            self.shared.clear_active_commands(agent_name)

    def interrupt_agent(self, agent_name: str) -> AgentView:
        nudged_payloads: list[dict[str, object]] = []
        session_header: SessionHeaderView | None = None
        settlement_notif: NotificationEvent | None = None
        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            state: AgentState = row["state"]
            transitioned = False
            if state == "working":
                self._pending_cancel.add(agent_name)
                self._clear_turn_tracking(agent_name)
                clear_after.append(agent_name)
                target_state = "paused" if agent_name in self._pause_after_turn else "idle"
                self._pause_after_turn.discard(agent_name)
                conn.execute(
                    "UPDATE agents SET "
                    "state = ?, "
                    "turn_started_at = NULL, "
                    "last_seen_board_post_id = ?, "
                    "current_activity_desc = NULL, "
                    "current_activity_cmd = NULL, "
                    "current_activity_started_at = NULL "
                    "WHERE name = ?",
                    (target_state, self._latest_post_id(conn), agent_name),
                )
                transitioned = True
            elif state == "wake_in_flight":
                self._clear_turn_tracking(agent_name)
                target_state = "paused" if agent_name in self._pause_after_turn else "idle"
                self._pause_after_turn.discard(agent_name)
                conn.execute(
                    "UPDATE agents SET "
                    "state = ?, "
                    "wake_reason = NULL, "
                    "wake_prompt = NULL, "
                    "wake_pending_post_ids_json = '[]', "
                    "wake_pending_dm_ids_json = '[]' "
                    "WHERE name = ?",
                    (target_state, agent_name),
                )
                transitioned = True
            if transitioned:
                _, nudged_payloads, session_header, settlement_notif = self._evaluate_settlement(
                    conn, agent_name
                )
            view = self._build_agent_view(conn, self._require_agent(conn, agent_name))

        self.sse.publish("agent_state", self._slim_agent_payload(view))
        for np in nudged_payloads:
            if np.get("name") != agent_name:
                self.sse.publish("agent_state", np)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        if settlement_notif is not None:
            self.sse.publish("notification", settlement_notif)
        return view

    def pause_agent(self, agent_name: str) -> AgentView:
        nudged_payloads: list[dict[str, object]] = []
        session_header: SessionHeaderView | None = None
        settlement_notif: NotificationEvent | None = None
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            state: AgentState = row["state"]
            if state == "working":
                # Do NOT interrupt a running turn; settle into paused at turn end.
                self._pause_after_turn.add(agent_name)
            elif state == "wake_in_flight":
                # Finding #7: Preserve any undelivered DMs (pause only cuts the agent off from the board).
                undelivered_dm_ids = self._undelivered_dm_ids(conn, agent_name)
                if undelivered_dm_ids and self._session_meta(conn)["status"] != "paused":
                    self._pause_after_turn.add(agent_name)
                    existing_posts = [int(x) for x in json.loads(row["wake_pending_post_ids_json"])]
                    existing_dms = [int(x) for x in json.loads(row["wake_pending_dm_ids_json"])]
                    if not (
                        row["wake_reason"] == "dm"
                        and not existing_posts
                        and row["wake_prompt"] is None
                        and existing_dms == undelivered_dm_ids
                    ):
                        self._schedule_wake(
                            conn,
                            agent_name,
                            reason="dm",
                            post_ids=[],
                            dm_ids=undelivered_dm_ids,
                        )
                else:
                    self._pause_after_turn.discard(agent_name)
                    self._clear_turn_tracking(agent_name)
                    conn.execute(
                        "UPDATE agents SET "
                        "state = 'paused', "
                        "wake_reason = NULL, "
                        "wake_prompt = NULL, "
                        "wake_pending_post_ids_json = '[]', "
                        "wake_pending_dm_ids_json = '[]' "
                        "WHERE name = ?",
                        (agent_name,),
                    )
                    _, nudged_payloads, session_header, settlement_notif = (
                        self._evaluate_settlement(conn, agent_name)
                    )
            elif state == "idle":
                self._pause_after_turn.discard(agent_name)
                conn.execute(
                    "UPDATE agents SET "
                    "state = 'paused', "
                    "wake_reason = NULL, "
                    "wake_prompt = NULL, "
                    "wake_pending_post_ids_json = '[]', "
                    "wake_pending_dm_ids_json = '[]' "
                    "WHERE name = ?",
                    (agent_name,),
                )
            view = self._build_agent_view(conn, self._require_agent(conn, agent_name))

        self.sse.publish("agent_state", self._slim_agent_payload(view))
        for np in nudged_payloads:
            self.sse.publish("agent_state", np)
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        if settlement_notif is not None:
            self.sse.publish("notification", settlement_notif)
        return view

    def unpause_agent(self, agent_name: str) -> AgentView:
        session_header: SessionHeaderView | None = None
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            self._pause_after_turn.discard(agent_name)
            if row["state"] == "paused":
                conn.execute(
                    "UPDATE agents SET state = 'idle', last_seen_board_post_id = ? WHERE name = ?",
                    (self._latest_post_id(conn), agent_name),
                )
                meta = self._session_meta(conn)
                if meta["status"] == "failed":
                    conn.execute(
                        "UPDATE session_meta SET status = 'active', updated_at = ? WHERE id = 1",
                        (utc_now_iso(),),
                    )
                    session_header = self._build_session_header(conn)
            view = self._build_agent_view(conn, self._require_agent(conn, agent_name))

        self.sse.publish("agent_state", self._slim_agent_payload(view))
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        return view

    def pause_session(self) -> SessionSnapshot:
        changed_payloads: list[dict[str, object]] = []
        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            now = utc_now_iso()
            latest_post_id = self._latest_post_id(conn)
            conn.execute(
                "UPDATE session_meta SET status = 'paused', updated_at = ? WHERE id = 1",
                (now,),
            )
            rows = conn.execute("SELECT * FROM agents ORDER BY rowid ASC").fetchall()
            for r in rows:
                name = str(r["name"])
                state: AgentState = r["state"]
                if state == "working":
                    self._pending_cancel.add(name)
                    self._clear_turn_tracking(name)
                    clear_after.append(name)
                    target_state = "paused" if name in self._pause_after_turn else "idle"
                    self._pause_after_turn.discard(name)
                    conn.execute(
                        "UPDATE agents SET "
                        "state = ?, "
                        "turn_started_at = NULL, "
                        "last_seen_board_post_id = ?, "
                        "current_activity_desc = NULL, "
                        "current_activity_cmd = NULL, "
                        "current_activity_started_at = NULL "
                        "WHERE name = ?",
                        (target_state, latest_post_id, name),
                    )
                    changed_payloads.append(
                        self._build_agent_state_payload(conn, self._require_agent(conn, name))
                    )
                elif state == "wake_in_flight":
                    self._clear_turn_tracking(name)
                    target_state = "paused" if name in self._pause_after_turn else "idle"
                    self._pause_after_turn.discard(name)
                    conn.execute(
                        "UPDATE agents SET "
                        "state = ?, "
                        "wake_reason = NULL, "
                        "wake_prompt = NULL, "
                        "wake_pending_post_ids_json = '[]', "
                        "wake_pending_dm_ids_json = '[]' "
                        "WHERE name = ?",
                        (target_state, name),
                    )
                    changed_payloads.append(
                        self._build_agent_state_payload(conn, self._require_agent(conn, name))
                    )
            header = self._build_session_header(conn)

        for payload in changed_payloads:
            self.sse.publish("agent_state", payload)
        self.sse.publish("session_state", header)
        return self.get_snapshot()

    def unpause_session(self) -> SessionSnapshot:
        with self._lock, self.db.transaction() as conn:
            now = utc_now_iso()
            latest_post_id = self._latest_post_id(conn)
            conn.execute(
                "UPDATE session_meta SET status = 'active', updated_at = ? WHERE id = 1",
                (now,),
            )
            # Advance last_seen_board_post_id for active idle agents so held posts do not auto-wake.
            conn.execute(
                "UPDATE agents SET last_seen_board_post_id = ? WHERE state = 'idle'",
                (latest_post_id,),
            )
            header = self._build_session_header(conn)

        self.sse.publish("session_state", header)
        return self.get_snapshot()

    def request_stop(self) -> None:
        """Signal all wrappers/supervisors to stop cleanly and interrupt working agents."""
        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            self._stopping = True
            self._stop_observed_agents.clear()
            self._clear_turn_tracking(None)
            clear_after.append(None)
            rows = conn.execute("SELECT name, state FROM agents").fetchall()
            for r in rows:
                name = str(r["name"])
                if r["state"] == "working":
                    self._pending_cancel.add(name)
                if r["state"] in ("working", "wake_in_flight"):
                    target_state = "paused" if name in self._pause_after_turn else "idle"
                    self._pause_after_turn.discard(name)
                    conn.execute(
                        "UPDATE agents SET "
                        "state = ?, "
                        "turn_started_at = NULL, "
                        "wake_reason = NULL, "
                        "wake_prompt = NULL, "
                        "wake_pending_post_ids_json = '[]', "
                        "wake_pending_dm_ids_json = '[]', "
                        "current_activity_desc = NULL, "
                        "current_activity_cmd = NULL, "
                        "current_activity_started_at = NULL "
                        "WHERE name = ?",
                        (target_state, name),
                    )

    # ------------------------------------------------------------------
    # Failure, restart, resume, heartbeats
    # ------------------------------------------------------------------
    def mark_agent_failed(
        self, agent_name: str, reason: str, *, container_alive: bool = True
    ) -> AgentView:
        already_failed = False
        session_header: SessionHeaderView | None = None
        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            # Finding #4: Ignore spurious wrapper failure reports racing with stop or an in-flight cancel.
            if self._stopping or (container_alive and agent_name in self._pending_cancel):
                return self._build_agent_view(conn, row)

            already_failed = row["state"] == "failed"
            now = utc_now_iso()
            self._pause_after_turn.discard(agent_name)
            self._pending_cancel.discard(agent_name)
            self._clear_turn_tracking(agent_name)
            clear_after.append(agent_name)

            if already_failed:
                # Preserve original failure timestamp/notice; update container_alive if container died.
                conn.execute(
                    "UPDATE agents SET container_alive = ? WHERE name = ?",
                    (int(container_alive), agent_name),
                )
            else:
                conn.execute(
                    "UPDATE agents SET "
                    "state = 'failed', "
                    "container_alive = ?, "
                    "turn_started_at = NULL, "
                    "wake_reason = NULL, "
                    "wake_prompt = NULL, "
                    "wake_pending_post_ids_json = '[]', "
                    "wake_pending_dm_ids_json = '[]', "
                    "current_activity_desc = NULL, "
                    "current_activity_cmd = NULL, "
                    "current_activity_started_at = NULL, "
                    "last_failure_reason = ?, "
                    "last_failed_at = ? "
                    "WHERE name = ?",
                    (int(container_alive), reason, now, agent_name),
                )
                meta = self._session_meta(conn)
                if meta["status"] != "paused":
                    all_rows = conn.execute("SELECT state FROM agents").fetchall()
                    active_rows = [r for r in all_rows if r["state"] not in ("paused", "failed")]
                    if not active_rows and str(meta["status"]) != "failed":
                        conn.execute(
                            "UPDATE session_meta SET status = 'failed', updated_at = ? WHERE id = 1",
                            (now,),
                        )
                        session_header = self._build_session_header(conn)
            view = self._build_agent_view(conn, self._require_agent(conn, agent_name))

        self.sse.publish("agent_state", self._slim_agent_payload(view))
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        if not already_failed:
            # Finding #13: Keep the shared board notice model-agnostic; detailed diagnostics stay on
            # `agents.last_failure_reason` for the user's panel and CLI status only.
            self.post_system_notice(
                f"Agent {agent_name} failed.",
                wake_idle_peers=True,
                exclude_agent=agent_name,
            )
        return view

    def restart_agent(self, agent_name: str, *, container_alive: bool = True) -> AgentView:
        session_header: SessionHeaderView | None = None
        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            state: AgentState = row["state"]
            if state != "failed":
                raise InvalidAgentStateError(
                    f"Cannot restart agent {agent_name!r} in state {state!r}; only failed agents can be restarted."
                )
            now = utc_now_iso()
            self._pause_after_turn.discard(agent_name)
            self._pending_cancel.discard(agent_name)
            self._pending_restart.add(agent_name)
            self._clear_turn_tracking(agent_name)
            clear_after.append(agent_name)
            conn.execute(
                "UPDATE agents SET "
                "state = 'idle', "
                "container_alive = ?, "
                "last_heartbeat_mono = NULL, "
                "last_heartbeat_wall = NULL, "
                "turn_started_at = NULL, "
                "wake_reason = NULL, "
                "wake_prompt = NULL, "
                "wake_pending_post_ids_json = '[]', "
                "wake_pending_dm_ids_json = '[]', "
                "current_activity_desc = NULL, "
                "current_activity_cmd = NULL, "
                "current_activity_started_at = NULL, "
                "last_seen_board_post_id = ?, "
                "last_restarted_at = ? "
                "WHERE name = ?",
                (int(container_alive), self._latest_post_id(conn), now, agent_name),
            )
            meta = self._session_meta(conn)
            if meta["status"] == "failed":
                conn.execute(
                    "UPDATE session_meta SET status = 'active', updated_at = ? WHERE id = 1",
                    (now,),
                )
                session_header = self._build_session_header(conn)
            view = self._build_agent_view(conn, self._require_agent(conn, agent_name))

        self.sse.publish("agent_state", self._slim_agent_payload(view))
        if session_header is not None:
            self.sse.publish("session_state", session_header)
        self.post_system_notice(
            f"Agent {agent_name} restarted and is back online.",
            wake_idle_peers=False,
        )
        return view

    def resume_session(self) -> SessionSnapshot:
        with self._lock, self._clear_commands_after_commit() as clear_after, self.db.transaction() as conn:
            now = utc_now_iso()
            latest_post_id = self._latest_post_id(conn)
            self._pause_after_turn.clear()
            self._pending_cancel.clear()
            self._stop_observed_agents.clear()
            self._clear_turn_tracking(None)
            self._stopping = False
            clear_after.append(None)

            conn.execute(
                "UPDATE session_meta SET stall_nudge_armed = 0, updated_at = ? WHERE id = 1",
                (now,),
            )
            conn.execute(
                "UPDATE agents SET "
                "state = 'idle', "
                "turn_started_at = NULL, "
                "wake_reason = NULL, "
                "wake_prompt = NULL, "
                "wake_pending_post_ids_json = '[]', "
                "wake_pending_dm_ids_json = '[]', "
                "current_activity_desc = NULL, "
                "current_activity_cmd = NULL, "
                "current_activity_started_at = NULL, "
                "last_seen_board_post_id = ? "
                "WHERE state IN ('idle', 'working', 'wake_in_flight')",
                (latest_post_id,),
            )
            conn.execute(
                "UPDATE agents SET "
                "last_heartbeat_mono = NULL, "
                "last_heartbeat_wall = NULL, "
                "container_alive = 1 "
                "WHERE state != 'failed'"
            )

        # Pick up edits made on disk while the session was stopped (unattributed).
        changes = self.shared.poll_out_of_command()
        for ch in changes:
            self.sse.publish("shared_change", ch)

        return self.get_snapshot()

    def record_heartbeat(self, agent_name: str, wrapper_mono: float, wall_ts: float) -> None:
        with self._lock, self.db.transaction() as conn:
            self._require_agent(conn, agent_name)
            conn.execute(
                "UPDATE agents SET last_heartbeat_mono = ?, last_heartbeat_wall = ?, container_alive = 1 "
                "WHERE name = ?",
                (float(wrapper_mono), float(wall_ts), agent_name),
            )

    def check_heartbeats(self, now_mono: float, now_wall: float) -> list[str]:
        stale: list[tuple[str, float]] = []
        with self._lock, self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT name, state, last_heartbeat_mono, last_heartbeat_wall FROM agents ORDER BY rowid ASC"
            ).fetchall()
            for r in rows:
                if r["state"] == "failed":
                    continue
                if r["last_heartbeat_mono"] is None or r["last_heartbeat_wall"] is None:
                    continue
                name = str(r["name"])
                last_mono = float(r["last_heartbeat_mono"])
                last_wall = float(r["last_heartbeat_wall"])
                mono_delta = float(now_mono) - last_mono
                wall_delta = float(now_wall) - last_wall

                # Guard against laptop sleep/wake clock jumps.
                if (wall_delta - mono_delta) > self.sleep_jump_grace_s:
                    conn.execute(
                        "UPDATE agents SET last_heartbeat_mono = ?, last_heartbeat_wall = ? WHERE name = ?",
                        (float(now_mono), float(now_wall), name),
                    )
                    continue

                if mono_delta > self.heartbeat_timeout_s:
                    stale.append((name, mono_delta))

        failed: list[str] = []
        for name, mono_delta in stale:
            self.mark_agent_failed(
                name,
                f"Missed heartbeat ({mono_delta:.1f}s without heartbeat)",
                container_alive=False,
            )
            failed.append(name)
        return failed

    # ------------------------------------------------------------------
    # Command steps, activity & spend hook
    # ------------------------------------------------------------------
    def record_command_start(self, agent_name: str, req: CommandStartRequest) -> int:
        self.shared.command_started(agent_name, req.cmd_id, req.started_mono)
        now = utc_now_iso()
        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            turn_num = int(row["turn_number"])
            desc = req.description if req.description else None
            cmd = req.command if req.command else None
            conn.execute(
                "UPDATE agents SET "
                "current_activity_desc = ?, "
                "current_activity_cmd = ?, "
                "current_activity_started_at = ? "
                "WHERE name = ?",
                (desc, cmd, now, agent_name),
            )
            cur = conn.execute(
                "INSERT INTO agent_steps ("
                "agent_name, turn_number, step_kind, cmd_id, description, command, started_at"
                ") VALUES (?, ?, 'command', ?, ?, ?, ?)",
                (agent_name, turn_num, req.cmd_id, req.description, req.command, now),
            )
            step_id = int(cur.lastrowid)  # type: ignore[arg-type]
            step_row = conn.execute("SELECT * FROM agent_steps WHERE id = ?", (step_id,)).fetchone()
            assert step_row is not None
            step = self._row_to_step(step_row)

        self.sse.publish(
            "agent_activity",
            {
                "agent_name": agent_name,
                "cmd_id": req.cmd_id,
                "description": req.description,
                "command": req.command,
                "started_at": now,
            },
        )
        self.sse.publish("agent_step", step)
        return 1

    def record_command_end(
        self,
        agent_name: str,
        req: CommandEndRequest,
        *,
        session_dir: Path | None = None,
    ) -> int:
        versions = self.shared.command_finished(
            agent_name,
            req.cmd_id,
            req.ended_mono,
            req.changed_paths,
            req.deleted_paths,
        )
        preview, was_capped = _ring_tail_utf8(req.output_preview, self.sse_stdout_ring_bytes)
        truncated = bool(req.output_truncated or was_capped)

        safe_full_path = self._validate_output_path(agent_name, req.output_full_path, session_dir)
        linked_path = versions[0].path if versions else None
        linked_ver = versions[0].version_num if versions else None
        now = utc_now_iso()

        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            turn_num = int(row["turn_number"])
            conn.execute(
                "UPDATE agents SET "
                "current_activity_desc = NULL, "
                "current_activity_cmd = NULL, "
                "current_activity_started_at = NULL "
                "WHERE name = ?",
                (agent_name,),
            )
            existing = conn.execute(
                "SELECT id FROM agent_steps WHERE agent_name = ? AND cmd_id = ? ORDER BY id DESC LIMIT 1",
                (agent_name, req.cmd_id),
            ).fetchone()
            if existing is not None:
                step_id = int(existing["id"])
                conn.execute(
                    "UPDATE agent_steps SET "
                    "exit_code = ?, "
                    "output_preview = ?, "
                    "output_truncated = ?, "
                    "output_full_path = ?, "
                    "linked_file_path = COALESCE(?, linked_file_path), "
                    "linked_file_version = COALESCE(?, linked_file_version), "
                    "ended_at = ? "
                    "WHERE id = ?",
                    (
                        req.exit_code,
                        preview,
                        int(truncated),
                        safe_full_path,
                        linked_path,
                        linked_ver,
                        now,
                        step_id,
                    ),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO agent_steps ("
                    "agent_name, turn_number, step_kind, cmd_id, exit_code, output_preview, "
                    "output_truncated, output_full_path, linked_file_path, linked_file_version, "
                    "started_at, ended_at"
                    ") VALUES (?, ?, 'command', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        agent_name,
                        turn_num,
                        req.cmd_id,
                        req.exit_code,
                        preview,
                        int(truncated),
                        safe_full_path,
                        linked_path,
                        linked_ver,
                        now,
                        now,
                    ),
                )
                step_id = int(cur.lastrowid)  # type: ignore[arg-type]

            step_row = conn.execute("SELECT * FROM agent_steps WHERE id = ?", (step_id,)).fetchone()
            assert step_row is not None
            step = self._row_to_step(step_row)

        self.sse.publish("agent_step", step)
        for v in versions:
            self.sse.publish("shared_change", v)
        return len(versions)

    @staticmethod
    def _validate_output_path(
        agent_name: str, raw_path: str | None, session_dir: Path | None
    ) -> str | None:
        if not raw_path or "\x00" in raw_path or session_dir is None:
            return None
        try:
            transcripts_root = (session_dir / "transcripts" / agent_name).resolve()
            legacy_root = (session_dir / "agents" / agent_name).resolve()

            allowed_roots: tuple[Path, ...]
            posix = PurePosixPath(raw_path)
            if posix.is_absolute() and posix.parts[:2] == ("/", "freehand"):
                rel_parts = posix.parts[2:]
                if not rel_parts or any(p in ("", ".", "..") for p in rel_parts):
                    return None
                candidate = transcripts_root.joinpath(*rel_parts)
                allowed_roots = (transcripts_root,)
            else:
                candidate = Path(raw_path)
                if not candidate.is_absolute():
                    return None
                allowed_roots = (transcripts_root, legacy_root)

            for root in allowed_roots:
                try:
                    resolved = candidate.resolve()
                    rel = resolved.relative_to(root)
                except ValueError:
                    continue
                # Reject symlinks anywhere along the path inside the allowed root.
                walk = root
                for part in rel.parts:
                    walk = walk / part
                    if walk.is_symlink():
                        return None
                return str(resolved)
            return None
        except (OSError, ValueError):
            return None

    def record_agent_event(self, agent_name: str, payload: dict[str, object]) -> None:
        """Record a live observer event (activity, assistant step, or notice) from wrapper."""
        now = utc_now_iso()
        raw_kind = str(payload.get("kind") or payload.get("step_kind") or "").strip()

        # Internal Freehand lifecycle events must not pollute agent_steps with blank notices.
        if raw_kind == "model_call":
            self.on_model_call_started(agent_name)
            return
        if raw_kind == "delivered":
            with self._lock:
                self._turn_unseen_polled_dms.pop(agent_name, None)
            return
        if raw_kind in ("", "stream", "tool_end", "log", "transcript_edit"):
            return

        data_dict = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        description = str(payload.get("description") or "").strip()
        command = str(payload.get("command") or "").strip()

        # Live streaming stdout tail for a running command (Finding #15a).
        if raw_kind == "command_output":
            cmd_id = str(payload["cmd_id"]) if payload.get("cmd_id") is not None else None
            raw_preview = str(payload.get("output_preview") or "")
            preview, was_capped = _ring_tail_utf8(raw_preview, self.sse_stdout_ring_bytes)
            truncated = bool(payload.get("output_truncated") or was_capped)
            with self._lock, self.db.transaction() as conn:
                self._require_agent(conn, agent_name)
                if cmd_id is not None:
                    conn.execute(
                        "UPDATE agent_steps SET output_preview = ?, output_truncated = ? "
                        "WHERE agent_name = ? AND cmd_id = ? AND ended_at IS NULL",
                        (preview, int(truncated), agent_name, cmd_id),
                    )
            self.sse.publish(
                "command_output",
                {
                    "agent_name": agent_name,
                    "cmd_id": cmd_id,
                    "output_preview": preview,
                    "output_truncated": truncated,
                },
            )
            return

        # Bash tool_start updates live activity only; /agent/shared/cmd-start owns the agent_steps row.
        if raw_kind == "tool_start":
            if not description and isinstance(data_dict, dict):
                args_val = data_dict.get("args")
                if isinstance(args_val, dict):
                    description = str(args_val.get("description") or "").strip()
                    command = command or str(args_val.get("command") or "").strip()
            if not description and not command:
                return
            with self._lock, self.db.transaction() as conn:
                self._require_agent(conn, agent_name)
                conn.execute(
                    "UPDATE agents SET current_activity_desc = COALESCE(NULLIF(?, ''), current_activity_desc), "
                    "current_activity_cmd = COALESCE(NULLIF(?, ''), current_activity_cmd), "
                    "current_activity_started_at = COALESCE(current_activity_started_at, ?) WHERE name = ?",
                    (description, command, now, agent_name),
                )
            self.sse.publish(
                "agent_activity",
                {
                    "agent_name": agent_name,
                    "cmd_id": str(payload["cmd_id"]) if payload.get("cmd_id") is not None else None,
                    "description": description,
                    "command": command,
                    "started_at": now,
                },
            )
            return

        kind_map: dict[str, Literal["command", "assistant", "notice", "error"]] = {
            "command": "command",
            "assistant": "assistant",
            "notice": "notice",
            "error": "error",
            "retry": "notice",
            "transport_fallback": "notice",
            "compaction_start": "notice",
        }
        kind = kind_map.get(raw_kind)
        if kind is None:
            return

        raw_preview = str(payload.get("output_preview") or payload.get("text") or "").strip()
        if not description and isinstance(data_dict, dict):
            if raw_kind == "retry":
                reason = str(data_dict.get("reason") or "retrying model call").strip()
                attempt = data_dict.get("attempt")
                description = f"Retrying model call ({reason}, attempt {attempt})" if attempt else f"Retrying model call ({reason})"
            elif raw_kind == "transport_fallback":
                description = str(data_dict.get("message") or "Switched transport").strip()
            elif raw_kind == "compaction_start":
                reason = str(data_dict.get("reason") or "context threshold").strip()
                description = f"Compacting context ({reason})"
            else:
                description = str(data_dict.get("description") or data_dict.get("message") or "").strip()
        if not raw_preview and isinstance(data_dict, dict):
            raw_preview = str(data_dict.get("text") or data_dict.get("detail") or "").strip()

        if not description and not command and not raw_preview:
            return

        preview, was_capped = _ring_tail_utf8(raw_preview, self.sse_stdout_ring_bytes)
        truncated = bool(payload.get("output_truncated") or was_capped)
        cmd_id = str(payload["cmd_id"]) if payload.get("cmd_id") is not None else None

        with self._lock, self.db.transaction() as conn:
            row = self._require_agent(conn, agent_name)
            turn_num = int(row["turn_number"])
            if description and kind == "command":
                conn.execute(
                    "UPDATE agents SET current_activity_desc = ?, current_activity_cmd = ?, "
                    "current_activity_started_at = COALESCE(current_activity_started_at, ?) WHERE name = ?",
                    (description, command or None, now, agent_name),
                )
            cur = conn.execute(
                "INSERT INTO agent_steps ("
                "agent_name, turn_number, step_kind, cmd_id, description, command, "
                "output_preview, output_truncated, started_at, ended_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    agent_name,
                    turn_num,
                    kind,
                    cmd_id,
                    description,
                    command,
                    preview,
                    int(truncated),
                    now,
                    now,
                ),
            )
            step_id = int(cur.lastrowid)  # type: ignore[arg-type]
            step_row = conn.execute("SELECT * FROM agent_steps WHERE id = ?", (step_id,)).fetchone()
            assert step_row is not None
            step = self._row_to_step(step_row)

        self.sse.publish("agent_step", step)

    def on_usage_recorded(self, summary: SpendSummary) -> None:
        """Lane-1 hook called when CostMeter records usage; emits spend_milestone notifications."""
        self.sse.publish("spend_update", summary)
        if summary.new_milestone_usd is not None:
            self.sse.publish(
                "notification",
                NotificationEvent(
                    kind="spend_milestone",
                    title=f"Spend milestone: ${summary.new_milestone_usd:.2f}",
                    body=f"Session spend reached ${summary.session_total_usd:.2f}.",
                    agent_name=summary.agent_name,
                    milestone_usd=summary.new_milestone_usd,
                ),
            )
