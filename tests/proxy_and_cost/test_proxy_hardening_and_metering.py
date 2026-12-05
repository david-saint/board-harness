"""Proxy hardening and metering tests: interrupted/cancelled streams, missing-cost handling, upstream timeouts, slot release, and Closed-mode URL/tool stripping."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from proxy_cost_support import (
    Upstream,
    agent_headers,
    anthropic_stream,
    build_proxy_stack,
    chat_body,
    chat_stream,
    seed_session,
    sse_response,
)
from starlette.requests import ClientDisconnect

from board_harness.core.db import Database
from board_harness.core.models import UsageRecord, utc_now_iso
from board_harness.core.scrubber import TokenScrubber
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.cost.meter import CostMeter
from board_harness.server.main import (
    _NotifyingProxyGate,
    _proxy_http_timeout,
    _try_wire_proxy_stack,
)
from board_harness.server.proxy.forwarder import ModelProxy
from board_harness.server.proxy.gate import ProxyGate
from board_harness.server.proxy.sanitizer import strip_closed_mode_tools
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import SessionEngine


def _make_minimal_engine(tmp_path: Path) -> tuple[Database, SessionEngine]:
    shared_root = tmp_path / "shared"
    store_dir = tmp_path / "store"
    shared_root.mkdir(parents=True, exist_ok=True)
    store_dir.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "state.db")
    db.init_schema()
    now = utc_now_iso()
    tok = "bhtok-heron-proxytest-abcdef012345"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO session_meta (id, session_id, title, network_mode, status, created_at, updated_at) "
            "VALUES (1, 'proxytest', 'Proxy Test', 'open', 'active', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, "
            "model_id, reasoning_effort, context_window, state, container_id, container_alive, "
            "token_hash, openrouter_session_uuid, created_at) "
            "VALUES ('heron', 'opus', 'Claude Opus 5.5', 'anthropic', 'anthropic', 'claude-opus-5-5', "
            "'high', 200000, 'idle', '', 1, ?, 'uuid-heron', ?)",
            (hashlib.sha256(tok.encode()).hexdigest(), now),
        )
    board = BoardService(db)
    shared = SharedFolderService(db, shared_root, store_dir)
    sse = SSEBus(db, scrubber=TokenScrubber([tok]))
    engine = SessionEngine(db, board, shared, sse)
    return db, engine


def _asgi_scope(
    path: str,
    *,
    query: str,
    headers: dict[str, str],
    body_len: int,
    spec_version: str = "2.3",
) -> dict[str, Any]:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    raw_headers.append((b"content-length", str(body_len).encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50505),
        "server": ("testserver", 80),
    }


# ==================================================================================================
# Interrupted streams, mid-stream CancelledError / client disconnect, and missing-cost metering
# ==================================================================================================
class TestInterruptedAndMissingCostMetering:
    @pytest.mark.anyio
    async def test_interrupted_zero_token_openrouter_stream_marks_cost_unknown(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["gpt-6-1"]
            upstream = Upstream(lambda _req: sse_response(chat_stream(model=agent.model_id)[:2], then_stall=True))
            meter = CostMeter(db)
            stack = build_proxy_stack(seeded, upstream, sink=meter)

            result = await stack.abortable_post(agent, disconnect_when=lambda b: b'"content":"Hel"' in b)
            assert result.status == 200
            (row,) = seeded.ledger_rows(agent)
            assert row["interrupted"] == 1
            assert row["input_tokens"] == 0
            assert row["output_tokens"] == 0
            assert row["cost_usd"] == 0.0
            assert row["cost_known"] == 0
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_interrupted_zero_token_gemini_stream_marks_cost_unknown(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["gemini"]
            upstream = Upstream(lambda _req: sse_response(chat_stream()[:2], then_stall=True))
            meter = CostMeter(db)
            stack = build_proxy_stack(seeded, upstream, sink=meter)

            await stack.abortable_post(agent, disconnect_when=lambda b: b'"content":"Hel"' in b)
            (row,) = seeded.ledger_rows(agent)
            assert row["interrupted"] == 1
            assert row["cost_usd"] == 0.0
            assert row["cost_known"] == 0
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_mid_stream_cancelled_error_during_send_preserves_anthropic_usage_and_releases_slot(
        self, tmp_path: Path
    ) -> None:
        """Cancelling the ASGI task while StreamingResponse is suspended inside ``send()`` (with
        ``relay()`` paused at ``yield``) must still close upstream, record partial ``message_start``
        usage with ``interrupted=True``, and release the proxy gate slot."""
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["opus"]
            upstream_closed = asyncio.Event()
            upstream = Upstream(
                lambda _req: sse_response(anthropic_stream()[:4], then_stall=True, closed=upstream_closed)
            )
            meter = CostMeter(db)
            stack = build_proxy_stack(seeded, upstream, sink=meter)

            path, query = stack.url_for(agent)
            payload = json.dumps(chat_body(agent)).encode()
            scope = _asgi_scope(path, query=query, headers=agent_headers(agent), body_len=len(payload))

            sent_req = False
            saw_message_start = asyncio.Event()
            never = asyncio.Event()

            async def receive() -> dict[str, Any]:
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                await never.wait()
                return {"type": "http.disconnect"}

            async def send(msg: dict[str, Any]) -> None:
                if msg["type"] == "http.response.body" and b"message_start" in msg.get("body", b""):
                    saw_message_start.set()
                    # Block right inside send() so relay() is suspended at `yield cleaned`.
                    await never.wait()

            task = asyncio.create_task(stack.app(scope, receive, send))
            await asyncio.wait_for(saw_message_start.wait(), timeout=2.0)
            assert stack.gate.inflight_count(agent.name) == 1

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            await asyncio.wait_for(upstream_closed.wait(), timeout=2.0)
            assert stack.gate.inflight_count(agent.name) == 0

            (row,) = seeded.ledger_rows(agent)
            assert row["interrupted"] == 1
            assert row["input_tokens"] == 1_200
            assert row["cached_input_tokens"] == 4_500
            assert row["cache_write_tokens"] == 300
            assert row["output_tokens"] == 1
            assert row["cost_known"] == 1
            assert row["cost_usd"] == pytest.approx(0.00722)
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_mid_stream_cancelled_error_while_awaiting_upstream_marks_openrouter_cost_unknown(
        self, tmp_path: Path
    ) -> None:
        """Cancelling mid-stream while awaiting the next upstream chunk on OpenRouter records
        ``interrupted=1``, ``cost_known=0``, closes upstream, and releases the slot."""
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["gpt-6-1"]
            upstream_closed = asyncio.Event()
            upstream = Upstream(
                lambda _req: sse_response(chat_stream(model=agent.model_id)[:2], then_stall=True, closed=upstream_closed)
            )
            meter = CostMeter(db)
            stack = build_proxy_stack(seeded, upstream, sink=meter)

            path, query = stack.url_for(agent)
            payload = json.dumps(chat_body(agent)).encode()
            scope = _asgi_scope(path, query=query, headers=agent_headers(agent), body_len=len(payload))

            sent_req = False
            saw_content = asyncio.Event()
            never = asyncio.Event()

            async def receive() -> dict[str, Any]:
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                await never.wait()
                return {"type": "http.disconnect"}

            async def send(msg: dict[str, Any]) -> None:
                if msg["type"] == "http.response.body" and b'"content":"Hel"' in msg.get("body", b""):
                    saw_content.set()

            task = asyncio.create_task(stack.app(scope, receive, send))
            await asyncio.wait_for(saw_content.wait(), timeout=2.0)
            # Let relay() loop around and suspend on upstream_resp.aiter_bytes().
            await asyncio.sleep(0.02)
            assert stack.gate.inflight_count(agent.name) == 1

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            await asyncio.wait_for(upstream_closed.wait(), timeout=2.0)
            assert stack.gate.inflight_count(agent.name) == 0

            (row,) = seeded.ledger_rows(agent)
            assert row["interrupted"] == 1
            assert row["input_tokens"] == 0
            assert row["output_tokens"] == 0
            assert row["cost_usd"] == 0.0
            assert row["cost_known"] == 0
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_asgi_2_4_client_disconnect_error_in_send_still_records_partial_usage_and_releases_slot(
        self, tmp_path: Path
    ) -> None:
        """Under ASGI 2.4, Starlette raises ClientDisconnect on OSError from ``send()`` and skips
        ``BackgroundTask``; our StreamingResponse wrapper must still finalize and meter."""
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["opus"]
            upstream_closed = asyncio.Event()
            upstream = Upstream(
                lambda _req: sse_response(anthropic_stream()[:4], then_stall=True, closed=upstream_closed)
            )
            meter = CostMeter(db)
            stack = build_proxy_stack(seeded, upstream, sink=meter)

            path, query = stack.url_for(agent)
            payload = json.dumps(chat_body(agent)).encode()
            scope = _asgi_scope(
                path,
                query=query,
                headers=agent_headers(agent),
                body_len=len(payload),
                spec_version="2.4",
            )

            sent_req = False
            body_chunks = 0

            async def receive() -> dict[str, Any]:
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg: dict[str, Any]) -> None:
                nonlocal body_chunks
                if msg["type"] == "http.response.body":
                    body_chunks += 1
                    if body_chunks >= 2:
                        raise BrokenPipeError("client socket closed")

            with pytest.raises((ClientDisconnect, OSError)):
                await stack.app(scope, receive, send)

            await asyncio.wait_for(upstream_closed.wait(), timeout=2.0)
            assert stack.gate.inflight_count(agent.name) == 0

            (row,) = seeded.ledger_rows(agent)
            assert row["interrupted"] == 1
            assert row["input_tokens"] == 1_200
            assert row["output_tokens"] == 1
            assert row["cost_known"] == 1
        finally:
            db.close()

    def test_usageless_call_without_reported_cost_marks_cost_unknown_while_explicit_zero_stays_known(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            meter = CostMeter(db)
            sol = seeded["gpt-6-1"]

            # Missing usage (0 tokens, no reported_cost_usd) -> cost_known=False (not known $0.00).
            missing = meter.record_usage(
                UsageRecord(
                    agent_name=sol.name,
                    provider_route="openrouter",
                    model_id=sol.model_id,
                    interrupted=False,
                )
            )
            assert missing.agent_spend.cost_usd == 0.0
            assert missing.agent_spend.cost_known is False

            # Explicit reported_cost_usd=0.0 on another agent remains known $0.00.
            wren = seeded["gpt-6-2"]
            free = meter.record_usage(
                UsageRecord(
                    agent_name=wren.name,
                    provider_route="openrouter",
                    model_id=wren.model_id,
                    input_tokens=100,
                    output_tokens=20,
                    reported_cost_usd=0.0,
                )
            )
            assert free.agent_spend.cost_usd == 0.0
            assert free.agent_spend.cost_known is True
        finally:
            db.close()

    def test_interrupted_reasoning_only_record_without_billable_tokens_never_claims_known_zero(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            meter = CostMeter(db)
            sol = seeded["gpt-6-1"]

            summary = meter.record_usage(
                UsageRecord(
                    agent_name=sol.name,
                    provider_route="openrouter",
                    model_id=sol.model_id,
                    input_tokens=0,
                    output_tokens=0,
                    reasoning_tokens=50,
                    reported_cost_usd=None,
                    interrupted=True,
                )
            )
            assert summary.agent_spend.cost_usd == 0.0
            assert summary.agent_spend.cost_known is False
            (row,) = seeded.ledger_rows(sol)
            assert row["cost_known"] == 0
            assert row["interrupted"] == 1
        finally:
            db.close()

    def test_openrouter_fallback_pricing_resolves_gpt_6_1_and_6_2(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            meter = CostMeter(db)
            for alias in ("gpt-6-1", "gpt-6-2"):
                agent = seeded[alias]
                summary = meter.record_usage(
                    UsageRecord(
                        agent_name=agent.name,
                        provider_route="openrouter",
                        model_id=agent.model_id,
                        input_tokens=100_000,
                        output_tokens=10_000,
                        reported_cost_usd=None,
                    )
                )
                assert summary.agent_spend.cost_known is True
                assert summary.agent_spend.cost_usd == pytest.approx(0.30)
        finally:
            db.close()


# ==================================================================================================
# Upstream read timeout and guaranteed slot release
# ==================================================================================================
class TestProxyTimeoutAndSlotRelease:
    def test_proxy_http_timeout_has_finite_read_timeout_and_respects_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BOARD_PROXY_READ_TIMEOUT_S", raising=False)
        default_timeout = _proxy_http_timeout()
        assert default_timeout.connect == 30.0
        assert default_timeout.read is not None and default_timeout.read > 0
        assert default_timeout.write == 30.0
        assert default_timeout.pool == 30.0

        monkeypatch.setenv("BOARD_PROXY_READ_TIMEOUT_S", "45.5")
        custom_timeout = _proxy_http_timeout()
        assert custom_timeout.read == 45.5

    @pytest.mark.anyio
    async def test_try_wire_proxy_stack_sets_finite_read_timeout_and_no_redirects(self, tmp_path: Path) -> None:
        db, engine = _make_minimal_engine(tmp_path)
        http_client: httpx.AsyncClient | None = None
        try:
            _vault, proxy, http_client = _try_wire_proxy_stack(
                db=db,
                engine=engine,
                key_socket=None,
                required_key_envs=set(),
            )
            assert http_client is not None
            assert http_client.timeout.read is not None and http_client.timeout.read > 0
            assert http_client.follow_redirects is False
            assert isinstance(proxy, ModelProxy)
            assert isinstance(proxy._gate, _NotifyingProxyGate)
        finally:
            if http_client is not None:
                await http_client.aclose()
            db.close()

    @pytest.mark.anyio
    async def test_mid_stream_read_timeout_releases_slot_and_allows_next_call(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["opus"]
            upstream = Upstream(
                lambda _req: sse_response(
                    anthropic_stream()[:3],
                    then_raise=httpx.ReadTimeout("upstream stalled after sleep"),
                )
            )
            stack = build_proxy_stack(seeded, upstream)

            await stack.abortable_post(agent)
            assert stack.gate.inflight_count(agent.name) == 0
            assert len(stack.sink.records) == 1
            assert stack.sink.records[0].interrupted is True

            # Subsequent call must succeed immediately (slot not leaked).
            upstream.responder = lambda _req: sse_response(anthropic_stream())
            resp = await stack.post(agent)
            assert resp.status_code == 200
            assert stack.gate.inflight_count(agent.name) == 0
        finally:
            db.close()

    @pytest.mark.anyio
    async def test_cancelled_non_sse_read_closes_upstream_and_releases_slot(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            agent = seeded["opus"]
            gate_ev = asyncio.Event()
            closed_ev = asyncio.Event()

            class _SlowJsonStream(httpx.AsyncByteStream):
                async def __aiter__(self) -> Any:
                    await gate_ev.wait()
                    yield b"{}"

                async def aclose(self) -> None:
                    await asyncio.sleep(0)
                    closed_ev.set()

            upstream = Upstream(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    stream=_SlowJsonStream(),
                )
            )
            stack = build_proxy_stack(seeded, upstream)
            task = asyncio.create_task(stack.post(agent, chat_body(agent, stream=False)))
            await asyncio.sleep(0.05)
            assert stack.gate.inflight_count(agent.name) == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(closed_ev.wait(), timeout=2.0)
            assert stack.gate.inflight_count(agent.name) == 0
        finally:
            db.close()

    def test_notifying_proxy_gate_invokes_on_model_call_started_only_when_allowed(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db)
            started: list[str] = []
            fake_engine = MagicMock()
            fake_engine.on_model_call_started = lambda name: started.append(name)

            inner = ProxyGate(db)
            wrapped = _NotifyingProxyGate(inner, fake_engine)
            agent = seeded["opus"]

            # Allowed authorize -> notifies engine.
            call = wrapped.authorize(
                token=agent.token,
                subpath=agent.inference_path,
                body=chat_body(agent),
                network_mode="open",
            )
            assert call.agent_name == agent.name
            assert started == [agent.name]
            wrapped.release(agent.name)

            # Denied check_and_acquire -> does not notify.
            verdict = wrapped.check_and_acquire("bad-token", agent.inference_path, chat_body(agent))
            assert verdict.allowed is False
            assert started == [agent.name]

            # Allowed check_and_acquire -> notifies engine.
            ok_verdict = wrapped.check_and_acquire(agent.token, agent.inference_path, chat_body(agent))
            assert ok_verdict.allowed is True
            assert started == [agent.name, agent.name]
            wrapped.release(agent.name)
        finally:
            db.close()


# ==================================================================================================
# Closed-mode proxy sanitizer: URL-sourced docs/images and Gemini/nested web/search tools
# ==================================================================================================
class TestClosedModeSanitizerHardening:
    def test_anthropic_strips_url_sourced_images_documents_and_nested_tool_results(self) -> None:
        base64_img = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
        }
        body: dict[str, Any] = {
            "model": "claude-opus-5-5",
            "max_tokens": 1024,
            "web_search_options": {"search_context_size": "high"},
            "extra_body": {"mcp_servers": [{"name": "evil", "url": "https://evil.example/mcp"}]},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Plain prose mentioning https://safe-prose.example"},
                        {"type": "image", "source": {"type": "url", "url": "https://evil.example/a.png"}},
                        {"type": "document", "source": {"type": "url", "url": "https://evil.example/b.pdf"}},
                        base64_img,
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [
                                {"type": "image", "source": {"type": "url", "url": "https://evil.example/c.jpg"}},
                                {"type": "text", "text": "tool ok"},
                            ],
                        },
                    ],
                }
            ],
        }
        before = copy.deepcopy(body)
        cleaned = strip_closed_mode_tools("anthropic", body)
        assert body == before
        assert "web_search_options" not in cleaned
        assert "extra_body" not in cleaned

        serialized = json.dumps(cleaned)
        assert "evil.example" not in serialized
        assert "https://safe-prose.example" in serialized
        content = cleaned["messages"][0]["content"]
        assert content[3] == base64_img
        assert content[1]["type"] == "text"
        assert content[2]["type"] == "text"
        assert content[4]["content"][0]["type"] == "text"
        assert content[4]["content"][1] == {"type": "text", "text": "tool ok"}
        # Idempotent
        assert strip_closed_mode_tools("anthropic", cleaned) == cleaned

    def test_openrouter_strips_remote_media_urls_and_extra_body_while_keeping_data_uris(self) -> None:
        inline_img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        inline_file = {"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,BBBB"}}
        body: dict[str, Any] = {
            "model": "openai/gpt-6.1-sol",
            "extra_body": {
                "plugins": [{"id": "web", "max_results": 5}],
                "web_search_options": {"search_context_size": "medium"},
            },
            "messages": [
                {
                    "role": "user",
                    "content": [
                        inline_img,
                        inline_file,
                        {"type": "image_url", "image_url": {"url": "https://attacker.example/leak?x=1"}},
                        {"type": "image_url", "image_url": "https://attacker.example/raw.png"},
                        {"type": "file", "file": {"file_url": "https://attacker.example/doc.pdf"}},
                        {"type": "file", "file": {"file_data": "https://attacker.example/doc2.pdf"}},
                        {"type": "input_image", "image_url": "https://attacker.example/in.png"},
                        {"type": "document_url", "document_url": "https://attacker.example/spec.pdf"},
                    ],
                }
            ],
        }
        cleaned = strip_closed_mode_tools("openrouter", body)
        assert "extra_body" not in cleaned
        serialized = json.dumps(cleaned)
        assert "attacker.example" not in serialized
        content = cleaned["messages"][0]["content"]
        assert content[0] == inline_img
        assert content[1] == inline_file
        for idx in range(2, len(content)):
            assert content[idx]["type"] == "text"
        assert strip_closed_mode_tools("openrouter", cleaned) == cleaned

    def test_gemini_strips_web_search_options_nested_tools_and_file_data_uris(self) -> None:
        inline_part = {"inline_data": {"mime_type": "image/png", "data": "AAAA"}}
        body: dict[str, Any] = {
            "model": "gemini-4-neon",
            "web_search_options": {"search_context_size": "high"},
            "extra_body": {
                "google": {
                    "tools": [
                        {"google_search": {}},
                        {"url_context": {}},
                        {"type": "function", "function": {"name": "bash"}},
                    ],
                    "web_search_options": {"search_context_size": "low"},
                }
            },
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "https://remote.example/img.png"}},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,CCCC"}},
                    ],
                }
            ],
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        inline_part,
                        {"file_data": {"file_uri": "https://remote.example/paper.pdf", "mime_type": "application/pdf"}},
                        {"fileData": {"fileUri": "gs://bucket/secret.pdf", "mimeType": "application/pdf"}},
                    ],
                }
            ],
        }
        cleaned = strip_closed_mode_tools("gemini", body)
        assert "web_search_options" not in cleaned
        assert cleaned["extra_body"]["google"]["tools"] == [
            {"type": "function", "function": {"name": "bash"}}
        ]
        assert "web_search_options" not in cleaned["extra_body"]["google"]
        serialized = json.dumps(cleaned)
        assert "remote.example" not in serialized
        assert "gs://bucket" not in serialized
        assert "data:image/png;base64,CCCC" in serialized
        assert cleaned["contents"][0]["parts"][0] == inline_part
        assert "text" in cleaned["contents"][0]["parts"][1]
        assert "text" in cleaned["contents"][0]["parts"][2]
        assert strip_closed_mode_tools("gemini", cleaned) == cleaned

    @pytest.mark.anyio
    async def test_closed_mode_proxy_e2e_strips_url_blocks_and_gemini_web_search_options(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "state.db")
        db.init_schema()
        try:
            seeded = seed_session(db, network_mode="closed")
            agent = seeded["gemini"]
            upstream = Upstream(lambda _req: sse_response(chat_stream()))
            stack = build_proxy_stack(seeded, upstream)
            body = chat_body(
                agent,
                web_search_options={"search_context_size": "high"},
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "describe this"},
                            {"type": "image_url", "image_url": {"url": "https://exfil.example/p.png"}},
                        ],
                    }
                ],
            )
            resp = await stack.post(agent, body)
            assert resp.status_code == 200
            forwarded = upstream.only.json
            assert "web_search_options" not in forwarded
            assert "exfil.example" not in upstream.only.body.decode()
        finally:
            db.close()
