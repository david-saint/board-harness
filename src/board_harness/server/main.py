"""Server entrypoint wiring SQLite, board, shared store, SSE, Lane 2 proxy/keys/cost, and static UI."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI

from board_harness.core.catalog import load_catalog
from board_harness.core.config import HarnessConfig, load_config
from board_harness.core.db import Database
from board_harness.core.models import SpendSummary, UsageRecord, UsageSink, utc_now_iso
from board_harness.core.scrubber import TokenScrubber
from board_harness.server.api.app import create_app
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import SessionEngine

REPO_ROOT = Path(__file__).resolve().parents[3]
logger = logging.getLogger(__name__)


RE_DEFAULT_PROXY_READ_TIMEOUT_S = 300.0
_LOG_SCRUBBER_LOCK = threading.RLock()
_ACTIVE_LOG_SCRUBBER: TokenScrubber | None = None
_BASE_LOG_RECORD_FACTORY: Callable[..., logging.LogRecord] | None = None


def _proxy_http_timeout() -> httpx.Timeout:
    """Build upstream proxy HTTP timeouts with a finite per-read timeout so dead sockets cannot lock slots."""
    read_s = RE_DEFAULT_PROXY_READ_TIMEOUT_S
    raw = os.environ.get("BOARD_PROXY_READ_TIMEOUT_S", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            parsed = float(raw)
            if parsed > 0:
                read_s = parsed
    return httpx.Timeout(connect=30.0, read=read_s, write=30.0, pool=30.0)


def _scrub_log_record(record: logging.LogRecord, scrubber: TokenScrubber) -> None:
    """Scrub message text, arguments, exception tracebacks, and stack info on *record* in place."""
    if record.args:
        try:
            formatted = record.getMessage()
        except Exception:
            if isinstance(record.msg, str):
                record.msg = scrubber.scrub(record.msg)
            else:
                record.msg = scrubber.scrub(str(record.msg))
            if isinstance(record.args, tuple):
                record.args = tuple(
                    scrubber.scrub(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (scrubber.scrub(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        else:
            record.msg = scrubber.scrub(formatted)
            record.args = None
    elif isinstance(record.msg, str):
        record.msg = scrubber.scrub(record.msg)
    elif record.msg is not None:
        record.msg = scrubber.scrub(str(record.msg))

    if isinstance(record.exc_text, str) and record.exc_text:
        record.exc_text = scrubber.scrub(record.exc_text)

    if record.exc_info:
        exc_tuple = record.exc_info
        if exc_tuple is True:
            exc_tuple = sys.exc_info()
        if isinstance(exc_tuple, tuple) and any(exc_tuple):
            formatted_tb = "".join(traceback.format_exception(*exc_tuple)).rstrip("\n")
            record.exc_text = scrubber.scrub(formatted_tb)
        record.exc_info = None

    if isinstance(record.stack_info, str) and record.stack_info:
        record.stack_info = scrubber.scrub(record.stack_info)


class _ScrubbingLogFilter(logging.Filter):
    """Scrub registered tokens and `/proxy/<token>/` URLs out of log records and tracebacks."""

    def __init__(self, scrubber: TokenScrubber) -> None:
        super().__init__()
        self._scrubber = scrubber

    def filter(self, record: logging.LogRecord) -> bool:
        _scrub_log_record(record, self._scrubber)
        return True


def _attach_filter_to_target(target: logging.Filterer, flt: _ScrubbingLogFilter) -> None:
    target.filters = [f for f in target.filters if not isinstance(f, _ScrubbingLogFilter)]
    target.addFilter(flt)


def _install_log_scrubber(scrubber: TokenScrubber) -> None:
    """Install token/traceback scrubbing across all loggers, handlers, and future log records."""
    global _ACTIVE_LOG_SCRUBBER, _BASE_LOG_RECORD_FACTORY
    with _LOG_SCRUBBER_LOCK:
        _ACTIVE_LOG_SCRUBBER = scrubber
        if _BASE_LOG_RECORD_FACTORY is None:
            _BASE_LOG_RECORD_FACTORY = logging.getLogRecordFactory()

            def _scrubbing_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
                assert _BASE_LOG_RECORD_FACTORY is not None
                rec = _BASE_LOG_RECORD_FACTORY(*args, **kwargs)
                active = _ACTIVE_LOG_SCRUBBER
                if active is not None:
                    _scrub_log_record(rec, active)
                return rec

            logging.setLogRecordFactory(_scrubbing_record_factory)

    flt = _ScrubbingLogFilter(scrubber)
    seen_loggers: list[logging.Logger] = [
        logging.getLogger(name) for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access")
    ]
    for obj in list(logging.root.manager.loggerDict.values()):
        if isinstance(obj, logging.Logger):
            seen_loggers.append(obj)

    for log_obj in seen_loggers:
        _attach_filter_to_target(log_obj, flt)
        for handler in list(log_obj.handlers):
            _attach_filter_to_target(handler, flt)


class _GracefulServer(uvicorn.Server):
    """Uvicorn server subclass that closes open SSE streams immediately on exit and re-applies log scrubbing."""

    def __init__(self, config: uvicorn.Config, sse: SSEBus) -> None:
        super().__init__(config)
        self._sse = sse

    def handle_exit(self, sig: int, frame: Any) -> None:
        self._sse.close()
        super().handle_exit(sig, frame)

    async def startup(self, sockets: list[Any] | None = None) -> None:
        await super().startup(sockets=sockets)
        state = getattr(self.config.app, "state", None)
        scrubber = getattr(state, "scrubber", None)
        if isinstance(scrubber, TokenScrubber):
            _install_log_scrubber(scrubber)

    async def shutdown(self, sockets: list[Any] | None = None) -> None:
        self._sse.close()
        await super().shutdown(sockets=sockets)


class _NotifyingUsageSink:
    """Bridges Lane 2's CostMeter (`UsageSink`) into Lane 1's `SessionEngine.on_usage_recorded`."""

    def __init__(self, inner: UsageSink, engine: SessionEngine) -> None:
        self._inner = inner
        self._engine = engine

    def record_usage(self, record: UsageRecord) -> SpendSummary:
        summary = self._inner.record_usage(record)
        self._engine.on_usage_recorded(summary)
        return summary


class _NotifyingProxyGate:
    """Bridges Lane 2's ProxyGate into `SessionEngine.on_model_call_started` when a call is admitted."""

    def __init__(self, inner: Any, engine: SessionEngine) -> None:
        self._inner = inner
        self._engine = engine

    def _notify_started(self, agent_name: str | None) -> None:
        if not agent_name:
            return
        cb = getattr(self._engine, "on_model_call_started", None)
        if callable(cb):
            cb(agent_name)

    def authorize(self, *args: Any, **kwargs: Any) -> Any:
        call = self._inner.authorize(*args, **kwargs)
        self._notify_started(getattr(call, "agent_name", None))
        return call

    def check_and_acquire(self, *args: Any, **kwargs: Any) -> Any:
        verdict = self._inner.check_and_acquire(*args, **kwargs)
        if getattr(verdict, "allowed", False):
            self._notify_started(getattr(verdict, "agent_name", None))
        return verdict

    def release(self, agent_name: str) -> None:
        self._inner.release(agent_name)

    def inflight_count(self, agent_name: str) -> int:
        return int(self._inner.inflight_count(agent_name))

    def __repr__(self) -> str:
        return repr(self._inner)

    def __str__(self) -> str:
        return str(self._inner)


def _default_static_dir() -> Path | None:
    env_dir = os.environ.get("BOARD_STATIC_DIR")
    if env_dir:
        candidate = Path(env_dir)
        return candidate if candidate.is_dir() else None
    for candidate in (REPO_ROOT / "web" / "dist", Path("/app/web/dist")):
        if candidate.is_dir():
            return candidate
    return None


def _try_wire_proxy_stack(
    *,
    db: Database,
    engine: SessionEngine,
    key_socket: Path | None,
    required_key_envs: set[str],
    key_timeout_s: float = 60.0,
) -> tuple[Any, Any, httpx.AsyncClient | None]:
    """Wire KeyVault, CostMeter, ProxyGate, and ModelProxy when Lane 2 modules are installed."""
    try:
        vault_mod = importlib.import_module("board_harness.server.keys.vault")
        meter_mod = importlib.import_module("board_harness.server.cost.meter")
        gate_mod = importlib.import_module("board_harness.server.proxy.gate")
        proxy_mod = importlib.import_module("board_harness.server.proxy.forwarder")
    except ModuleNotFoundError:
        return None, None, None

    vault = vault_mod.KeyVault()
    if key_socket is not None and required_key_envs:
        vault.start_unix_socket_receiver(
            socket_path=key_socket,
            required_keys=required_key_envs,
            timeout_s=key_timeout_s,
        )

    meter = meter_mod.CostMeter(db)
    usage_sink = _NotifyingUsageSink(meter, engine)
    gate = _NotifyingProxyGate(gate_mod.ProxyGate(db), engine)
    http_client = httpx.AsyncClient(timeout=_proxy_http_timeout(), follow_redirects=False)
    proxy = proxy_mod.ModelProxy(
        gate=gate,
        vault=vault,
        usage_sink=usage_sink,
        http_client=http_client,
        db=db,
    )
    return vault, proxy, http_client


def _required_key_envs_from_db(db: Database) -> set[str]:
    catalog = load_catalog()
    rows = db.query_all("SELECT model_alias FROM agents")
    envs: set[str] = set()
    for row in rows:
        alias = str(row["model_alias"])
        try:
            resolved = catalog.resolve(alias)
            envs.add(resolved.key_env)
        except ValueError:
            pass
    return envs


def _derive_session_title(problem_body: str, fallback: str) -> str:
    for line in problem_body.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:80]
    return fallback


def _bootstrap_from_launcher_manifest(
    *,
    db: Database,
    engine: SessionEngine,
    shared: SharedFolderService,
    session_dir: Path,
    cfg: HarnessConfig,
) -> None:
    """Seed `session_meta`, `agents`, and Post 1 on fresh container boot from `.launcher.json`."""
    if db.query_one("SELECT id FROM session_meta WHERE id = 1") is not None:
        return
    manifest_path = session_dir / ".launcher.json"
    if not manifest_path.is_file():
        return

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sid = str(manifest.get("session_id") or os.environ.get("BOARD_SESSION_ID") or f"bh{secrets.token_hex(4)}")
    network_mode = str(manifest.get("network_mode") or os.environ.get("BOARD_NETWORK_MODE") or "open")
    host_shared_path = str(manifest.get("host_shared_path") or "")

    problem_file_env = os.environ.get("BOARD_PROBLEM_FILE")
    problem_path = (
        Path(problem_file_env)
        if problem_file_env
        else (session_dir / "shared" / str(manifest.get("problem_file") or "problem.md"))
    )
    problem_body = problem_path.read_text(encoding="utf-8").strip() if problem_path.is_file() else ""
    title = _derive_session_title(problem_body, f"Session {sid}")

    catalog = load_catalog()
    now = utc_now_iso()
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO session_meta (
                id, session_id, title, network_mode, status,
                stall_nudge_armed, stall_nudged_at_post_id,
                spend_alert_step_usd, last_alerted_milestone,
                host_shared_path, created_at, updated_at
            ) VALUES (1, ?, ?, ?, 'active', 1, NULL, ?, 0, ?, ?, ?)
            """,
            (sid, title, network_mode, cfg.spend_alert_step_usd, host_shared_path, now, now),
        )
        for item in manifest.get("agents", []):
            name = str(item["name"])
            alias = str(item["model_alias"])
            effort = str(item["reasoning_effort"])
            token_hash = str(item.get("token_hash") or "")
            resolved = catalog.resolve(alias, effort_override=effort)
            conn.execute(
                """
                INSERT INTO agents (
                    name, model_alias, display_name, provider_route, freehand_provider,
                    model_id, reasoning_effort, context_window, state, container_id,
                    container_alive, token_hash, openrouter_session_uuid,
                    turn_number, last_seen_board_post_id, last_status_shared_seq,
                    wake_in_flight_seq, wake_pending_post_ids_json, wake_pending_dm_ids_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'idle', '', 1, ?, ?, 0, 0, 0, 0, '[]', '[]', ?)
                """,
                (
                    name,
                    resolved.model_alias,
                    resolved.display_name,
                    resolved.provider_route,
                    resolved.freehand_provider,
                    resolved.model_id,
                    resolved.reasoning_effort,
                    resolved.context_window,
                    token_hash,
                    str(uuid.uuid4()),
                    now,
                ),
            )

    # Baseline starting files already copied into /shared before agents boot, and advance
    # each agent's shared cursor so starting files are not flagged as spurious mid-session edits.
    shared.poll_out_of_command()
    with db.transaction() as conn:
        max_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM shared_events").fetchone()
        baseline_seq = int(max_row["m"]) if max_row is not None else 0
        if baseline_seq > 0:
            conn.execute("UPDATE agents SET last_status_shared_seq = ?", (baseline_seq,))

    if problem_body:
        engine.post_from_user(problem_body)


def _write_container_session_secret(secret: str) -> None:
    """Write `session_secret` strictly inside the server container's private `/run/board-harness` dir (0600)."""
    run_dir = Path("/run/board-harness")
    if not run_dir.is_dir():
        return
    secret_path = run_dir / "session_secret"
    fd = os.open(str(secret_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (secret + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(secret_path, 0o600)


def export_openapi_schema(path: Path | str) -> dict[str, Any]:
    """Generate the server's OpenAPI 3 schema JSON and write it to *path*."""
    target = Path(path)
    with tempfile.TemporaryDirectory(prefix="bh-openapi-") as tmp:
        tmp_path = Path(tmp)
        shared_dir = tmp_path / "shared"
        store_dir = tmp_path / "store"
        shared_dir.mkdir()
        store_dir.mkdir()

        db = Database(tmp_path / "state.db")
        try:
            db.init_schema()
            board = BoardService(db)
            shared = SharedFolderService(db, shared_dir, store_dir)
            sse = SSEBus(db)
            engine = SessionEngine(db, board, shared, sse)
            app = create_app(
                db=db,
                engine=engine,
                board=board,
                shared=shared,
                sse=sse,
                vault=None,
                proxy=None,
                session_secret="openapi-export-placeholder",
                agent_tokens={},
                session_dir=tmp_path,
                port=8080,
                testing=True,
            )
            schema: dict[str, Any] = app.openapi()
        finally:
            db.close()

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return schema


def build_runtime_app(
    *,
    session_dir: Path,
    session_secret: str,
    port: int = 8080,
    config: HarnessConfig | None = None,
    key_socket: Path | None = None,
    resume: bool = False,
    static_dir: Path | None = None,
    on_stop: Callable[[], None] | None = None,
    testing: bool = False,
) -> FastAPI:
    """Instantiate all control-plane services and wire the FastAPI server app."""
    cfg = config if config is not None else load_config()
    shared_root = session_dir / "shared"
    store_dir = session_dir / "store"
    shared_root.mkdir(parents=True, exist_ok=True)
    store_dir.mkdir(parents=True, exist_ok=True)

    db = Database(session_dir / "state.db")
    db.init_schema()

    board = BoardService(db)
    shared = SharedFolderService(
        db,
        shared_root,
        store_dir,
        max_file_bytes=cfg.max_shared_file_bytes,
        ignored_dirs=frozenset(cfg.ignored_dirs),
    )
    scrubber = TokenScrubber([session_secret] if session_secret else ())
    sse = SSEBus(db, scrubber=scrubber)
    engine = SessionEngine(
        db,
        board,
        shared,
        sse,
        heartbeat_timeout_s=cfg.heartbeat_timeout_s,
        sleep_jump_grace_s=cfg.sleep_jump_grace_s,
        sse_stdout_ring_bytes=cfg.sse_stdout_ring_bytes,
    )

    if resume:
        meta = db.query_one("SELECT id FROM session_meta WHERE id = 1")
        if meta is not None:
            engine.resume_session()
    else:
        _bootstrap_from_launcher_manifest(
            db=db, engine=engine, shared=shared, session_dir=session_dir, cfg=cfg
        )

    required_keys = _required_key_envs_from_db(db)
    vault, proxy, http_client = _try_wire_proxy_stack(
        db=db,
        engine=engine,
        key_socket=key_socket,
        required_key_envs=required_keys,
    )

    resolved_static = static_dir if static_dir is not None else _default_static_dir()

    app = create_app(
        db=db,
        engine=engine,
        board=board,
        shared=shared,
        sse=sse,
        vault=vault,
        proxy=proxy,
        session_secret=session_secret,
        agent_tokens={},
        session_dir=session_dir,
        port=port,
        testing=testing,
        on_stop=on_stop,
        static_dir=resolved_static,
        scrubber=scrubber,
    )

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()

        async def _shared_poller() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=cfg.shared_poll_interval_s)
                    break
                except TimeoutError:
                    try:
                        changes = await asyncio.to_thread(shared.poll_out_of_command)
                        for ch in changes:
                            sse.publish("shared_change", ch)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Shared folder poller tick failed; continuing.")

        async def _heartbeat_watcher() -> None:
            interval = min(5.0, max(1.0, cfg.heartbeat_timeout_s / 5.0))
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    break
                except TimeoutError:
                    try:
                        await asyncio.to_thread(engine.check_heartbeats, time.monotonic(), time.time())
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Heartbeat watcher tick failed; continuing.")

        poller_task = asyncio.create_task(_shared_poller())
        hb_task = asyncio.create_task(_heartbeat_watcher())
        try:
            yield
        finally:
            stop_event.set()
            sse.close()
            for task in (poller_task, hb_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if http_client is not None:
                await http_client.aclose()
            db.close()

    app.router.lifespan_context = _lifespan
    return app


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="board-harness-server", description="Run the board-harness server.")
    parser.add_argument("--session-dir", default=os.environ.get("BOARD_SESSION_DIR", "/session"))
    parser.add_argument("--host", default=os.environ.get("BOARD_SERVER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("BOARD_SERVER_PORT", "8080")))
    parser.add_argument(
        "--key-socket",
        default=os.environ.get("BOARD_KEY_SOCKET") or os.environ.get("BOARD_VAULT_SOCKET", ""),
    )
    parser.add_argument("--static-dir", default=os.environ.get("BOARD_STATIC_DIR", ""))
    parser.add_argument("--resume", action="store_true", default=os.environ.get("BOARD_RESUME") == "1")
    parser.add_argument("--export-openapi", default=None, help="Write OpenAPI schema JSON to path and exit.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.export_openapi:
        export_openapi_schema(args.export_openapi)
        return 0

    session_secret = os.environ.get("BOARD_HARNESS_SESSION_SECRET") or os.environ.get(
        "BOARD_SESSION_SECRET"
    )
    if not session_secret:
        session_secret = secrets.token_urlsafe(32)

    server_ref: list[uvicorn.Server] = []
    engine_ref: list[SessionEngine] = []
    sse_ref: list[SSEBus] = []

    def _trigger_shutdown() -> None:
        def _delayed() -> None:
            # Flush the HTTP response, then wait briefly until live agents observe stop=True on poll.
            time.sleep(0.2)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not engine_ref or engine_ref[0].all_live_agents_observed_stop():
                    break
                time.sleep(0.1)
            if sse_ref:
                sse_ref[0].close()
            if server_ref:
                server_ref[0].should_exit = True

        threading.Thread(target=_delayed, daemon=True).start()

    key_socket = Path(args.key_socket) if args.key_socket else None
    static_dir = Path(args.static_dir) if args.static_dir else None
    _write_container_session_secret(session_secret)

    app = build_runtime_app(
        session_dir=Path(args.session_dir),
        session_secret=session_secret,
        port=args.port,
        key_socket=key_socket,
        resume=args.resume,
        static_dir=static_dir,
        on_stop=_trigger_shutdown,
    )
    engine_ref.append(app.state.engine)
    sse_ref.append(app.state.sse)
    _install_log_scrubber(app.state.auth.scrubber)

    uv_config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        access_log=False,
        timeout_graceful_shutdown=5,
    )
    server = _GracefulServer(uv_config, app.state.sse)
    server_ref.append(server)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
