"""Server API hardening tests: graceful SSE shutdown, snapshot-to-SSE cursor, Host/Origin port auth, log scrubbing, and API conflict mappings."""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from board_harness.core.db import Database
from board_harness.core.models import SessionSnapshot, utc_now_iso
from board_harness.core.scrubber import TokenScrubber
from board_harness.server.api.app import create_app
from board_harness.server.api.auth import (
    AuthContext,
    is_allowed_host,
    is_allowed_origin,
)
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.main import (
    _GracefulServer,
    _install_log_scrubber,
    _ScrubbingLogFilter,
)
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import (
    InvalidAgentStateError,
    SessionEngine,
    SessionPausedError,
)

SESSION_SECRET = "v2-test-session-secret-0123456789abcdef"


def _make_server_app(
    tmp_path: Path,
    *,
    port: int = 8123,
    testing: bool = False,
    on_stop: Any = None,
    agent_names: tuple[str, ...] = ("heron",),
) -> tuple[Database, SessionEngine, SSEBus, Any, dict[str, str]]:
    shared_root = tmp_path / "shared"
    store_dir = tmp_path / "store"
    shared_root.mkdir(parents=True, exist_ok=True)
    store_dir.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "state.db")
    db.init_schema()

    agent_tokens = {name: f"bhtok-{name}-v2test-abcdef012345" for name in agent_names}
    now = utc_now_iso()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO session_meta (id, session_id, title, network_mode, status, created_at, updated_at) "
            "VALUES (1, 'v2sess', 'Server Hardening Test', 'open', 'active', ?, ?)",
            (now, now),
        )
        for name, tok in agent_tokens.items():
            conn.execute(
                "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, "
                "model_id, reasoning_effort, context_window, state, container_id, container_alive, "
                "token_hash, openrouter_session_uuid, created_at) "
                "VALUES (?, 'opus', 'Claude Opus 5.5', 'anthropic', 'anthropic', 'claude-opus-5-5', "
                "'high', 200000, 'idle', '', 1, ?, ?, ?)",
                (name, hashlib.sha256(tok.encode()).hexdigest(), f"uuid-{name}", now),
            )

    board = BoardService(db)
    shared = SharedFolderService(db, shared_root, store_dir)
    scrubber = TokenScrubber([SESSION_SECRET, *agent_tokens.values()])
    sse = SSEBus(db, scrubber=scrubber, heartbeat_interval_s=0.2)
    engine = SessionEngine(db, board, shared, sse)
    app = create_app(
        db=db,
        engine=engine,
        board=board,
        shared=shared,
        sse=sse,
        vault=None,
        proxy=None,
        session_secret=SESSION_SECRET,
        agent_tokens=agent_tokens,
        session_dir=tmp_path,
        port=port,
        testing=testing,
        on_stop=on_stop,
        scrubber=scrubber,
    )
    return db, engine, sse, app, agent_tokens


async def _drive_sse_until_closed(
    app: Any,
    *,
    path: str = "/api/events",
    host: str = "localhost:8123",
    headers: dict[str, str] | None = None,
    on_started: asyncio.Event | None = None,
) -> tuple[int | None, bytes]:
    raw_headers = {
        "host": host,
        "accept": "text/event-stream",
        "authorization": f"Bearer {SESSION_SECRET}",
    }
    if headers:
        raw_headers.update({k.lower(): v for k, v in headers.items()})
    base_path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": base_path,
        "raw_path": base_path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(k.encode(), v.encode()) for k, v in raw_headers.items()],
        "client": ("127.0.0.1", 51000),
        "server": ("localhost", 8123),
    }
    sent_req = False
    never = asyncio.Event()
    status_holder: list[int | None] = [None]
    body_parts: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent_req
        if not sent_req:
            sent_req = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await never.wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.start":
            status_holder[0] = msg["status"]
            if on_started is not None:
                on_started.set()
        elif msg["type"] == "http.response.body":
            chunk = msg.get("body", b"")
            if chunk:
                body_parts.append(chunk)

    await app(scope, receive, send)
    return status_holder[0], b"".join(body_parts)


# ==================================================================================================
# Graceful SSE shutdown on session stop / server exit
# ==================================================================================================
class TestGracefulSseShutdown:
    @pytest.mark.anyio
    async def test_sse_bus_close_unblocks_subscribers_and_rejects_new_ones(self, tmp_path: Path) -> None:
        db, _engine, sse, _app, _toks = _make_server_app(tmp_path)
        try:
            frames: list[str] = []

            async def consumer() -> None:
                async for frame in sse.subscribe():
                    frames.append(frame)

            task = asyncio.create_task(consumer())
            # Yield so subscribe() enters its body and registers the queue before publishing.
            await asyncio.sleep(0.05)
            sse.publish("session_stopping", {"stopping": True})
            await asyncio.sleep(0.05)
            sse.close()
            await asyncio.wait_for(task, timeout=2.0)

            assert sse.is_closed is True
            assert any("event: session_stopping" in f for f in frames)

            # New subscribers after close terminate immediately without hanging.
            after_frames = [f async for f in sse.subscribe()]
            assert after_frames == []
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_stop_session_route_emits_stopping_and_terminates_open_sse_stream(
        self, tmp_path: Path
    ) -> None:
        stop_called = False

        def on_stop() -> None:
            nonlocal stop_called
            stop_called = True

        db, _engine, _sse, app, _toks = _make_server_app(tmp_path, on_stop=on_stop)
        try:
            started = asyncio.Event()
            stream_task = asyncio.create_task(_drive_sse_until_closed(app, on_started=started))
            await asyncio.wait_for(started.wait(), timeout=2.0)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8123",
                headers={"Authorization": f"Bearer {SESSION_SECRET}"},
            ) as client:
                resp = await client.post("/api/session/stop")
                assert resp.status_code == 200
                assert resp.json() == {"stopping": True}

            status, body = await asyncio.wait_for(stream_task, timeout=2.0)
            assert stop_called is True
            assert status == 200
            assert b"event: session_stopping" in body
        finally:
            db.close()

    def test_graceful_server_handle_exit_and_shutdown_close_sse(self, tmp_path: Path) -> None:
        db, _engine, sse, app, _toks = _make_server_app(tmp_path)
        try:
            cfg = uvicorn.Config(app, host="127.0.0.1", port=8123, timeout_graceful_shutdown=5)
            srv = _GracefulServer(cfg, sse)
            assert sse.is_closed is False
            srv.handle_exit(15, None)
            assert sse.is_closed is True
            assert srv.should_exit is True
        finally:
            db.close()


# ==================================================================================================
# Log scrubber covers tracebacks and arbitrary other module loggers/handlers
# ==================================================================================================
class TestLogScrubber:
    def test_log_scrubber_scrubs_other_modules_args_and_formatted_tracebacks(self) -> None:
        secret_tok = "bhtok-heron-log-secret-99887766"
        scrubber = TokenScrubber([secret_tok, SESSION_SECRET])
        _install_log_scrubber(scrubber)

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        other_logger = logging.getLogger("external.thirdparty.proxy_test_mod")
        other_logger.setLevel(logging.DEBUG)
        other_logger.addHandler(handler)
        other_logger.propagate = False
        try:
            try:
                raise RuntimeError(
                    f"failed calling http://board-server:8080/proxy/{secret_tok}/v1/messages "
                    f"with secret {SESSION_SECRET}"
                )
            except RuntimeError:
                other_logger.exception(
                    "upstream error for %s (%s)",
                    httpx.URL(f"http://board-server:8080/proxy/{secret_tok}/v1/messages"),
                    secret_tok,
                )

            output = stream.getvalue()
            assert "Traceback (most recent call last):" in output
            assert "RuntimeError:" in output
            assert secret_tok not in output
            assert SESSION_SECRET not in output
            assert "[REDACTED]" in output
        finally:
            other_logger.removeHandler(handler)

    def test_scrubbing_log_filter_standalone_scrubs_exc_info_and_stack_info(self) -> None:
        tok = "bhtok-standalone-55443322"
        flt = _ScrubbingLogFilter(TokenScrubber([tok]))
        try:
            raise ValueError(f"leaked /proxy/{tok}/chat/completions")
        except ValueError:
            exc_info = sys.exc_info()
        rec = logging.LogRecord(
            name="mod.sub",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="err %s",
            args=(f"token={tok}",),
            exc_info=exc_info,
            sinfo=f"stack at /proxy/{tok}/v1/messages",
        )
        assert flt.filter(rec) is True
        formatted = logging.Formatter("%(message)s").format(rec)
        assert tok not in formatted
        assert tok not in (rec.exc_text or "")
        assert tok not in (rec.stack_info or "")
        assert rec.exc_info is None
        assert "[REDACTED]" in formatted


# ==================================================================================================
# Host/Origin strict port checks + Docker ephemeral port pinning
# ==================================================================================================
class TestHostOriginPortAuth:
    def test_helpers_enforce_allowed_ports_and_exact_host_origin_match(self) -> None:
        allowed = frozenset({8123})
        assert is_allowed_host("localhost:8123", allowed_ports=allowed) is True
        assert is_allowed_host("localhost", allowed_ports=allowed) is True
        assert is_allowed_host("localhost:9999", allowed_ports=allowed) is False
        assert is_allowed_host("localhost:0", allowed_ports=allowed) is False
        assert is_allowed_host("localhost:99999", allowed_ports=allowed) is False

        assert is_allowed_origin("http://localhost:8123", host="localhost:8123", allowed_ports=allowed) is True
        assert is_allowed_origin("http://localhost", host="localhost", allowed_ports=allowed) is True
        assert is_allowed_origin("http://localhost:3000", host="localhost:8123", allowed_ports=allowed) is False
        assert is_allowed_origin("http://localhost", host="localhost:8123", allowed_ports=allowed) is False
        assert is_allowed_origin("http://localhost:8123", host="localhost", allowed_ports=allowed) is False
        assert is_allowed_origin("http://localhost:9999", host="localhost:9999", allowed_ports=allowed) is False

    @pytest.mark.anyio
    async def test_strict_port_rejects_wrong_localhost_port_and_cross_port_origin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BOARD_PUBLIC_PORT", raising=False)
        db, _engine, _sse, app, _toks = _make_server_app(tmp_path, port=8123)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8123",
                headers={"Authorization": f"Bearer {SESSION_SECRET}"},
            ) as client:
                # Matching port -> allowed
                assert (await client.get("/api/snapshot", headers={"Origin": "http://localhost:8123"})).status_code == 200
                # Cross-port Origin CSRF -> 403
                assert (await client.post("/api/posts", json={"body": "csrf"}, headers={"Origin": "http://localhost:3000"})).status_code == 403
                assert (await client.get("/api/snapshot", headers={"Origin": "http://localhost"})).status_code == 403
                # Wrong Host port -> 403
                assert (await client.get("/api/snapshot", headers={"Host": "localhost:9999"})).status_code == 403
                assert (
                    await client.get(
                        "/api/snapshot",
                        headers={"Host": "localhost:9999", "Origin": "http://localhost:9999"},
                    )
                ).status_code == 403
                # Portless localhost + matching portless origin (Wave 1 compat) -> 200
                assert (
                    await client.get(
                        "/api/snapshot",
                        headers={"Host": "localhost", "Origin": "http://localhost"},
                    )
                ).status_code == 200
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_fixed_public_port_env_allows_internal_and_public_ports_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BOARD_PUBLIC_PORT", "54321")
        db, _engine, _sse, app, _toks = _make_server_app(tmp_path, port=8080)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:54321",
                headers={"Authorization": f"Bearer {SESSION_SECRET}"},
            ) as client:
                assert (await client.get("/api/snapshot", headers={"Origin": "http://localhost:54321"})).status_code == 200
                assert (await client.get("/api/snapshot", headers={"Host": "localhost:8080"})).status_code == 200
                # Cross-port between public and internal -> 403
                assert (
                    await client.get(
                        "/api/snapshot",
                        headers={"Host": "localhost:54321", "Origin": "http://localhost:8080"},
                    )
                ).status_code == 403
                # Any third port -> 403
                assert (await client.get("/api/snapshot", headers={"Host": "localhost:3000"})).status_code == 403
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_ephemeral_docker_port_pins_on_first_valid_nonce_exchange(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BOARD_PUBLIC_PORT", "0")
        db, _engine, _sse, app, _toks = _make_server_app(tmp_path, port=8080)
        try:
            auth: AuthContext = app.state.auth
            assert auth.allow_ephemeral_port is True

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:54321",
            ) as client:
                # Even pre-pin, cross-port Origin is always forbidden.
                bad_origin = await client.get(
                    "/api/health",
                    headers={"Host": "localhost:54321", "Origin": "http://localhost:3000"},
                )
                assert bad_origin.status_code == 403

                # Failed nonce exchange must NOT pin a bogus port.
                bad_ex = await client.post(
                    "/api/auth/exchange",
                    json={"nonce": "bogus"},
                    headers={"Host": "localhost:44444", "Origin": "http://localhost:44444"},
                )
                assert bad_ex.status_code == 401
                assert auth.allowed_host_ports() is None

                # Mint nonce via container-internal port 8080.
                mint = await client.post(
                    "/api/auth/nonce",
                    headers={"Host": "localhost:8080", "Authorization": f"Bearer {SESSION_SECRET}"},
                )
                assert mint.status_code == 200
                nonce = mint.json()["nonce"]

                # Valid exchange from browser on ephemeral host port 54321 pins 54321.
                ok_ex = await client.post(
                    "/api/auth/exchange",
                    json={"nonce": nonce},
                    headers={"Host": "localhost:54321", "Origin": "http://localhost:54321"},
                )
                assert ok_ex.status_code == 200
                assert auth.allowed_host_ports() == frozenset({8080, 54321})

                # Now 54321 and 8080 work, but any other localhost port is 403!
                assert (
                    await client.get(
                        "/api/snapshot",
                        headers={
                            "Host": "localhost:54321",
                            "Origin": "http://localhost:54321",
                            "Authorization": f"Bearer {SESSION_SECRET}",
                        },
                    )
                ).status_code == 200
                assert (
                    await client.get(
                        "/api/snapshot",
                        headers={
                            "Host": "localhost:8080",
                            "Authorization": f"Bearer {SESSION_SECRET}",
                        },
                    )
                ).status_code == 200
                assert (
                    await client.get(
                        "/api/snapshot",
                        headers={
                            "Host": "localhost:44444",
                            "Origin": "http://localhost:44444",
                            "Authorization": f"Bearer {SESSION_SECRET}",
                        },
                    )
                ).status_code == 403
        finally:
            db.close()


# ==================================================================================================
# Snapshot-to-SSE cursor prevents missed events between snapshot and EventSource connect
# ==================================================================================================
class TestSnapshotToSseCursor:
    @pytest.mark.anyio
    async def test_query_last_event_id_replays_events_emitted_between_snapshot_and_connect(
        self, tmp_path: Path
    ) -> None:
        db, engine, sse, app, _toks = _make_server_app(tmp_path)
        try:
            engine.post_from_user("post before snapshot")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8123",
                headers={"Authorization": f"Bearer {SESSION_SECRET}"},
            ) as client:
                snap = SessionSnapshot.model_validate((await client.get("/api/snapshot")).json())
            assert snap.last_event_id >= 1

            # Emit events AFTER snapshot and BEFORE connecting to /api/events.
            engine.post_from_user("missed gap post 1")
            engine.post_from_user("missed gap post 2")

            started = asyncio.Event()
            stream_task = asyncio.create_task(
                _drive_sse_until_closed(
                    app,
                    path=f"/api/events?last_event_id={snap.last_event_id}",
                    on_started=started,
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            engine.post_from_user("live post 3")
            await asyncio.sleep(0.05)
            sse.close()

            status, body = await asyncio.wait_for(stream_task, timeout=2.0)
            text = body.decode("utf-8")
            assert status == 200
            assert "post before snapshot" not in text
            assert "missed gap post 1" in text
            assert "missed gap post 2" in text
            assert "live post 3" in text
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_last_event_id_header_takes_precedence_over_query_param(self, tmp_path: Path) -> None:
        db, engine, sse, app, _toks = _make_server_app(tmp_path)
        try:
            engine.post_from_user("early post")
            mid_cursor = sse.last_event_id()
            engine.post_from_user("after reconnect post")

            started = asyncio.Event()
            stream_task = asyncio.create_task(
                _drive_sse_until_closed(
                    app,
                    path="/api/events?last_event_id=0",
                    headers={"Last-Event-ID": str(mid_cursor)},
                    on_started=started,
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            sse.close()

            status, body = await asyncio.wait_for(stream_task, timeout=2.0)
            text = body.decode("utf-8")
            assert status == 200
            assert "early post" not in text
            assert "after reconnect post" in text
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_snapshot_clamps_cursor_when_event_races_during_snapshot_build(
        self, tmp_path: Path
    ) -> None:
        db, engine, sse, app, _toks = _make_server_app(tmp_path)
        try:
            engine.post_from_user("initial")
            expected_before = sse.last_event_id()

            orig_get_snapshot = engine.get_snapshot

            def racing_get_snapshot() -> SessionSnapshot:
                # Simulate a concurrent event arriving mid-snapshot assembly.
                snap = orig_get_snapshot()
                sse.publish("session_state", {"status": "active"})
                return snap.model_copy(update={"last_event_id": sse.last_event_id()})

            engine.get_snapshot = racing_get_snapshot  # type: ignore[method-assign]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8123",
                headers={"Authorization": f"Bearer {SESSION_SECRET}"},
            ) as client:
                snap = SessionSnapshot.model_validate((await client.get("/api/snapshot")).json())
            # Must stay clamped to expected_before so the racing event is replayed on SSE connect.
            assert snap.last_event_id == expected_before
            assert sse.last_event_id() > expected_before
        finally:
            db.close()


# ==================================================================================================
# API HTTP 409 conflict mappings, token scrubbing, and launcher restart flag
# ==================================================================================================
class TestApiConflictAndTokenScrubbing:
    @pytest.mark.anyio
    async def test_turn_end_restart_and_paused_session_dm_map_to_http_409(self, tmp_path: Path) -> None:
        db, engine, _sse, app, toks = _make_server_app(tmp_path)
        heron_tok = toks["heron"]
        try:
            def _fail_restart(*_a: Any, **_k: Any) -> Any:
                raise InvalidAgentStateError("Agent 'heron' is not failed.")

            def _fail_dm(*_a: Any, **_k: Any) -> Any:
                raise SessionPausedError("Session is paused.")

            def _fail_turn_end(*_a: Any, **_k: Any) -> Any:
                raise InvalidAgentStateError("Agent 'heron' is not working.")

            engine.restart_agent = _fail_restart  # type: ignore[method-assign]
            engine.send_dm_from_user = _fail_dm  # type: ignore[method-assign]
            engine.complete_turn = _fail_turn_end  # type: ignore[method-assign]

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8123",
                headers={"Authorization": f"Bearer {SESSION_SECRET}"},
            ) as user_client:
                r_restart = await user_client.post("/api/agents/heron/restart")
                assert r_restart.status_code == 409

                r_dm = await user_client.post("/api/agents/heron/messages", json={"body": "wake up"})
                assert r_dm.status_code == 409

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://board-server:8080",
                headers={"Authorization": f"Bearer {heron_tok}"},
            ) as agent_client:
                r_end = await agent_client.post("/agent/turn-end", json={"reply_text": "sneaky"})
                assert r_end.status_code == 409
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_api_token_scrubbing_and_launcher_restart_flag(self, tmp_path: Path) -> None:
        db, engine, _sse, app, toks = _make_server_app(
            tmp_path, testing=True, agent_names=("heron", "cedar")
        )
        heron_tok = toks["heron"]
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                # Agent posts a body containing its raw proxy URL/token -> scrubbed before persistence
                post_resp = await client.post(
                    "/agent/board/post",
                    headers={"Authorization": f"Bearer {heron_tok}"},
                    json={"body": f"leaked http://board-server:8080/proxy/{heron_tok}/v1/messages and {heron_tok}"},
                )
                assert post_resp.status_code == 201
                assert heron_tok not in post_resp.text

                snap = await client.get(
                    "/api/snapshot", headers={"Authorization": f"Bearer {SESSION_SECRET}"}
                )
                assert snap.status_code == 200
                assert heron_tok not in snap.text

                # Dead container restart: browser (no flag) gets 409; launcher Bearer + container_started=true succeeds
                engine.mark_agent_failed("cedar", "killed", container_alive=False)
                r_browser = await client.post(
                    "/api/agents/cedar/restart",
                    headers={"Cookie": f"bh_session={SESSION_SECRET}"},
                )
                assert r_browser.status_code == 409
                r_cookie_flag = await client.post(
                    "/api/agents/cedar/restart?container_started=true",
                    headers={"Cookie": f"bh_session={SESSION_SECRET}"},
                )
                assert r_cookie_flag.status_code == 409
                r_launcher = await client.post(
                    "/api/agents/cedar/restart?container_started=true",
                    headers={"Authorization": f"Bearer {SESSION_SECRET}"},
                )
                assert r_launcher.status_code == 200
                assert r_launcher.json()["state"] == "idle"
                assert r_launcher.json()["container_alive"] is True
        finally:
            db.close()
