"""Streaming model proxy forwarder with key injection, usage tapping, and secret scrubbing."""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable
from typing import Any

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from board_harness.core.catalog import ProviderRoute
from board_harness.core.db import Database
from board_harness.core.models import NetworkMode, UsageRecord, UsageSink
from board_harness.core.scrubber import scrub_tokens
from board_harness.server.proxy.gate import AuthorizedProxyCall, ProxyGate, ProxyGateError
from board_harness.server.proxy.sanitizer import strip_closed_mode_tools

logger = logging.getLogger(__name__)

_STANDARD_KEY_ENVS = ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY")

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

_STRIPPED_REQUEST_HEADERS = _HOP_BY_HOP_HEADERS | frozenset(
    {
        "host",
        "content-length",
        "content-encoding",
        "accept-encoding",
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "cookie",
        "x-session-id",
    }
)

_STRIPPED_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset(
    {
        "content-encoding",
        "content-length",
    }
)


class _StreamingByteScrubber:
    """Exact prefix-aware cross-chunk byte scrubber that never corrupts split UTF-8 sequences.

    Ordinary bytes that cannot start any secret needle are released immediately without buffering;
    only a suffix that is a proper prefix of a secret is held back until the next chunk or EOF.
    """

    _REDACTED = b"[REDACTED]"

    def __init__(self, secrets: Iterable[str]) -> None:
        unique = sorted(
            {s.encode("utf-8") for s in secrets if s},
            key=len,
            reverse=True,
        )
        self._pattern: re.Pattern[bytes] | None = (
            re.compile(b"|".join(re.escape(n) for n in unique)) if unique else None
        )
        self._prefixes: frozenset[bytes] = frozenset(
            needle[:length] for needle in unique for length in range(1, len(needle))
        )
        self._max_prefix_len = max((len(n) - 1 for n in unique), default=0)
        self._pending = b""

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if self._pattern is None:
            return chunk

        data = self._pending + chunk
        data = self._pattern.sub(self._REDACTED, data)

        hold = 0
        limit = min(len(data), self._max_prefix_len)
        for length in range(limit, 0, -1):
            if data[-length:] in self._prefixes:
                hold = length
                break

        if hold > 0:
            self._pending = data[-hold:]
            return data[:-hold]
        self._pending = b""
        return data

    def flush(self) -> bytes:
        tail = self._pending
        self._pending = b""
        return tail


class _UsageTracker:
    """Incremental SSE and JSON usage extractor for Anthropic, Gemini, and OpenRouter."""

    def __init__(self, *, agent_name: str, provider_route: ProviderRoute, model_id: str) -> None:
        self._agent_name = agent_name
        self._provider_route = provider_route
        self._model_id = model_id

        self.input_tokens = 0
        self.cached_input_tokens = 0
        self.cache_write_tokens = 0
        self.output_tokens = 0
        self.reasoning_tokens = 0
        self.reported_cost_usd: float | None = None

        self._line_buf = bytearray()
        self._event_type: str | None = None
        self._data_lines: list[str] = []

    def feed_sse_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._line_buf.extend(chunk)
        while True:
            newline_idx = self._line_buf.find(b"\n")
            if newline_idx < 0:
                break
            raw_line = bytes(self._line_buf[:newline_idx])
            del self._line_buf[: newline_idx + 1]
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            self._process_sse_line(raw_line.decode("utf-8", errors="replace"))

    def finish_sse(self) -> None:
        if self._line_buf:
            raw_line = bytes(self._line_buf)
            self._line_buf.clear()
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            self._process_sse_line(raw_line.decode("utf-8", errors="replace"))
        if self._data_lines:
            self._dispatch_sse_event()

    def _process_sse_line(self, line: str) -> None:
        if line == "":
            self._dispatch_sse_event()
            return
        if line.startswith(":"):
            return
        field, sep, value = line.partition(":")
        if not sep:
            return
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event_type = value
        elif field == "data":
            self._data_lines.append(value)

    def _dispatch_sse_event(self) -> None:
        event_type = self._event_type
        data_lines = self._data_lines
        self._event_type = None
        self._data_lines = []
        if not data_lines:
            return
        payload_text = "\n".join(data_lines).strip()
        if not payload_text or payload_text == "[DONE]":
            return
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            return
        if isinstance(payload, dict):
            self._consume_event_dict(payload, event_type=event_type)

    def consume_json_response(self, raw_body: bytes) -> None:
        try:
            payload = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        usage = payload.get("usage")
        if isinstance(usage, dict):
            if self._provider_route == "anthropic":
                self._apply_anthropic_usage(usage)
            else:
                self._apply_chat_usage(usage)

    def _consume_event_dict(self, payload: dict[str, Any], *, event_type: str | None) -> None:
        if self._provider_route == "anthropic":
            kind = payload.get("type") or event_type
            if kind == "message_start":
                message = payload.get("message")
                if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                    self._apply_anthropic_usage(message["usage"])
            elif kind == "message_delta":
                usage = payload.get("usage")
                if isinstance(usage, dict):
                    self._apply_anthropic_usage(usage)
            return

        usage = payload.get("usage")
        if isinstance(usage, dict):
            self._apply_chat_usage(usage)

    def _apply_anthropic_usage(self, usage: dict[str, Any]) -> None:
        if isinstance(usage.get("input_tokens"), int):
            self.input_tokens = int(usage["input_tokens"])
        if isinstance(usage.get("cache_read_input_tokens"), int):
            self.cached_input_tokens = int(usage["cache_read_input_tokens"])
        if isinstance(usage.get("cache_creation_input_tokens"), int):
            self.cache_write_tokens = int(usage["cache_creation_input_tokens"])
        if isinstance(usage.get("output_tokens"), int):
            self.output_tokens = int(usage["output_tokens"])

    def _apply_chat_usage(self, usage: dict[str, Any]) -> None:
        prompt_tokens = _safe_int(usage.get("prompt_tokens"))
        prompt_details = usage.get("prompt_tokens_details")
        cached = _safe_int(prompt_details.get("cached_tokens")) if isinstance(prompt_details, dict) else 0
        cache_write = (
            _safe_int(prompt_details.get("cache_write_tokens")) if isinstance(prompt_details, dict) else 0
        )

        completion_tokens = _safe_int(usage.get("completion_tokens"))
        completion_details = usage.get("completion_tokens_details")
        reasoning = (
            _safe_int(completion_details.get("reasoning_tokens"))
            if isinstance(completion_details, dict)
            else 0
        )

        self.input_tokens = max(prompt_tokens - cached - cache_write, 0)
        self.cached_input_tokens = cached
        self.cache_write_tokens = cache_write
        self.output_tokens = completion_tokens
        self.reasoning_tokens = reasoning

        if self._provider_route == "openrouter":
            raw_cost = usage.get("cost")
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                self.reported_cost_usd = float(raw_cost)

    def build_record(self, *, interrupted: bool) -> UsageRecord:
        return UsageRecord(
            agent_name=self._agent_name,
            provider_route=self._provider_route,
            model_id=self._model_id,
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_tokens=self.cache_write_tokens,
            output_tokens=self.output_tokens,
            reasoning_tokens=self.reasoning_tokens,
            reported_cost_usd=self.reported_cost_usd,
            interrupted=interrupted,
        )


def _safe_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _connection_header_tokens(headers: Iterable[tuple[str, str]]) -> set[str]:
    extra: set[str] = set()
    for name, value in headers:
        if name.lower() == "connection":
            for part in value.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    extra.add(cleaned)
    return extra


def _error_type_for_status(status_code: int) -> str:
    if status_code == 401:
        return "authentication_error"
    if status_code == 403:
        return "permission_error"
    if status_code == 409:
        return "conflict_error"
    if status_code == 504:
        return "gateway_timeout"
    if status_code == 502:
        return "bad_gateway"
    if 400 <= status_code < 500:
        return "invalid_request_error"
    return "proxy_error"


class _FinalizingStreamingResponse(StreamingResponse):
    """StreamingResponse that guarantees shielded finalization on disconnect or cancellation."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        on_finalize: Callable[[], Awaitable[None]],
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers)
        self._on_finalize = on_finalize

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                if isinstance(self.body_iterator, AsyncGenerator):
                    with contextlib.suppress(BaseException):
                        await self.body_iterator.aclose()
                await self._on_finalize()


class ModelProxy:
    """FastAPI model proxy performing auth gating, Closed-mode scrubbing, key injection, and metering."""

    def __init__(
        self,
        *,
        gate: ProxyGate,
        vault: Any,
        usage_sink: UsageSink,
        http_client: httpx.AsyncClient,
        db: Database,
    ) -> None:
        self._gate = gate
        self._vault = vault
        self._usage_sink = usage_sink
        self._http_client = http_client
        self._db = db

        self.router = APIRouter()
        self.router.add_api_route(
            "/proxy/{token}/{subpath:path}",
            self._handle_proxy_request,
            methods=["POST"],
        )

    def __repr__(self) -> str:
        return "ModelProxy()"

    def __str__(self) -> str:
        return repr(self)

    async def _handle_proxy_request(self, token: str, subpath: str, request: Request) -> Response:
        raw_body = await request.body()
        try:
            parsed_body = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json_error(400, "Request body must be valid JSON")
        if not isinstance(parsed_body, dict):
            return self._json_error(400, "Request body must be a JSON object")

        effective_subpath = self._extract_effective_subpath(request, token, subpath)
        network_mode = self._read_network_mode()

        try:
            auth = self._gate.authorize(
                token=token,
                subpath=effective_subpath,
                body=parsed_body,
                network_mode=network_mode,
            )
        except ProxyGateError as exc:
            secrets = self._collect_secrets(token)
            return self._json_error(exc.status_code, scrub_tokens(exc.reason, secrets))

        slot_transferred = False
        secrets = self._collect_secrets(token, auth.key_env)
        try:
            api_key = self._vault.get(auth.key_env)
            if not api_key:
                logger.error("Missing configured API key %s for agent %s", auth.key_env, auth.agent_name)
                return self._json_error(503, "Upstream provider API key is not configured")

            # Include the fetched key explicitly in case key_env is outside the standard set.
            if api_key not in secrets:
                secrets = sorted([*secrets, api_key], key=len, reverse=True)

            forward_body = self._prepare_forward_body(auth, parsed_body)
            forward_bytes = json.dumps(
                forward_body,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")

            target_url = self._build_upstream_url(auth, request)
            upstream_headers = self._build_upstream_headers(auth, request, api_key)

            upstream_req = self._http_client.build_request(
                method="POST",
                url=target_url,
                headers=upstream_headers,
                content=forward_bytes,
            )

            try:
                upstream_resp = await self._http_client.send(upstream_req, stream=True)
            except httpx.TimeoutException as exc:
                safe_msg = scrub_tokens(str(exc), secrets)
                logger.warning("Upstream timeout for %s: %s", auth.agent_name, safe_msg)
                return self._json_error(504, f"Upstream provider timed out: {safe_msg}")
            except httpx.TransportError as exc:
                safe_msg = scrub_tokens(str(exc), secrets)
                logger.warning("Upstream transport error for %s: %s", auth.agent_name, safe_msg)
                return self._json_error(502, f"Upstream provider connection error: {safe_msg}")
            except Exception as exc:
                safe_msg = scrub_tokens(str(exc), secrets)
                logger.error("Unexpected proxy error for %s: %s", auth.agent_name, safe_msg)
                return self._json_error(500, "Internal proxy error")

            resp_headers = self._filter_response_headers(upstream_resp.headers, secrets)

            # Non-2xx upstream errors: relay status/headers/body scrubbed, never meter.
            if upstream_resp.status_code < 200 or upstream_resp.status_code >= 300:
                try:
                    raw_err = await upstream_resp.aread()
                except httpx.TimeoutException as exc:
                    safe_msg = scrub_tokens(str(exc), secrets)
                    logger.warning("Upstream error-body timeout for %s: %s", auth.agent_name, safe_msg)
                    return self._json_error(504, f"Upstream provider timed out: {safe_msg}")
                except httpx.TransportError as exc:
                    safe_msg = scrub_tokens(str(exc), secrets)
                    logger.warning("Upstream error-body read error for %s: %s", auth.agent_name, safe_msg)
                    return self._json_error(502, f"Upstream provider read error: {safe_msg}")
                finally:
                    with anyio.CancelScope(shield=True):
                        await upstream_resp.aclose()

                scrubbed_err = self._scrub_bytes(raw_err, secrets)
                return Response(
                    content=scrubbed_err,
                    status_code=upstream_resp.status_code,
                    headers=resp_headers,
                )

            content_type = upstream_resp.headers.get("content-type", "").lower()
            is_sse = "text/event-stream" in content_type

            if not is_sse:
                try:
                    raw_resp = await upstream_resp.aread()
                except httpx.TimeoutException as exc:
                    safe_msg = scrub_tokens(str(exc), secrets)
                    logger.warning("Upstream response timeout for %s: %s", auth.agent_name, safe_msg)
                    return self._json_error(504, f"Upstream provider timed out: {safe_msg}")
                except httpx.TransportError as exc:
                    safe_msg = scrub_tokens(str(exc), secrets)
                    logger.warning("Upstream response read error for %s: %s", auth.agent_name, safe_msg)
                    return self._json_error(502, f"Upstream provider read error: {safe_msg}")
                finally:
                    with anyio.CancelScope(shield=True):
                        await upstream_resp.aclose()

                tracker = _UsageTracker(
                    agent_name=auth.agent_name,
                    provider_route=auth.provider_route,
                    model_id=auth.model_id,
                )
                tracker.consume_json_response(raw_resp)
                self._usage_sink.record_usage(tracker.build_record(interrupted=False))

                scrubbed_resp = self._scrub_bytes(raw_resp, secrets)
                return Response(
                    content=scrubbed_resp,
                    status_code=upstream_resp.status_code,
                    headers=resp_headers,
                )

            # Streaming SSE response: transfer slot ownership to the stream lifecycle.
            stream_response = self._build_streaming_response(
                auth=auth,
                upstream_resp=upstream_resp,
                resp_headers=resp_headers,
                secrets=secrets,
            )
            slot_transferred = True
            return stream_response
        except Exception as exc:
            safe_msg = scrub_tokens(str(exc), secrets)
            logger.error("Unexpected proxy failure for %s: %s", auth.agent_name, safe_msg)
            return self._json_error(500, "Internal proxy error")
        finally:
            if not slot_transferred:
                self._gate.release(auth.agent_name)

    def _build_streaming_response(
        self,
        *,
        auth: AuthorizedProxyCall,
        upstream_resp: httpx.Response,
        resp_headers: dict[str, str],
        secrets: list[str],
    ) -> StreamingResponse:
        tracker = _UsageTracker(
            agent_name=auth.agent_name,
            provider_route=auth.provider_route,
            model_id=auth.model_id,
        )
        scrubber = _StreamingByteScrubber(secrets)
        completed_cleanly = False
        finalized = False

        async def finalize() -> None:
            nonlocal finalized
            if finalized:
                return
            finalized = True
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(BaseException):
                    await upstream_resp.aclose()
                try:
                    tracker.finish_sse()
                    record = tracker.build_record(interrupted=not completed_cleanly)
                    self._usage_sink.record_usage(record)
                finally:
                    self._gate.release(auth.agent_name)

        async def relay() -> AsyncIterator[bytes]:
            nonlocal completed_cleanly
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    if not chunk:
                        continue
                    tracker.feed_sse_bytes(chunk)
                    cleaned = scrubber.feed(chunk)
                    if cleaned:
                        yield cleaned
                tail = scrubber.flush()
                if tail:
                    yield tail
                completed_cleanly = True
            except Exception as exc:
                safe_msg = scrub_tokens(str(exc), secrets)
                logger.warning("Upstream stream interrupted for %s: %s", auth.agent_name, safe_msg)
            finally:
                if not finalized:
                    with anyio.CancelScope(shield=True):
                        await finalize()

        return _FinalizingStreamingResponse(
            relay(),
            on_finalize=finalize,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
        )

    def _read_network_mode(self) -> NetworkMode:
        row = self._db.query_one("SELECT network_mode FROM session_meta WHERE id = 1")
        if row is not None and str(row["network_mode"]) == "closed":
            return "closed"
        return "open"

    @staticmethod
    def _extract_effective_subpath(request: Request, token: str, subpath: str) -> str:
        raw_path = request.scope.get("raw_path")
        if isinstance(raw_path, (bytes, bytearray)):
            raw_str = bytes(raw_path).decode("latin-1")
            prefix = f"/proxy/{token}/"
            if raw_str.startswith(prefix):
                return raw_str[len(prefix) - 1 :]
        return f"/{subpath}"

    @staticmethod
    def _prepare_forward_body(auth: AuthorizedProxyCall, parsed_body: dict[str, Any]) -> dict[str, Any]:
        if auth.network_mode == "closed":
            body = strip_closed_mode_tools(auth.provider_route, parsed_body)
        else:
            body = copy.deepcopy(parsed_body)

        if auth.provider_route in ("gemini", "openrouter") and body.get("stream") is True:
            existing = body.get("stream_options")
            if isinstance(existing, dict):
                body["stream_options"] = {**existing, "include_usage": True}
            else:
                body["stream_options"] = {"include_usage": True}

        return body

    @staticmethod
    def _build_upstream_url(auth: AuthorizedProxyCall, request: Request) -> str:
        base = auth.upstream_base_url.rstrip("/")
        url = f"{base}{auth.inference_path}"
        raw_query = request.scope.get("query_string", b"")
        if isinstance(raw_query, (bytes, bytearray)) and raw_query:
            query_str = bytes(raw_query).decode("latin-1")
            return f"{url}?{query_str}"
        return url

    @staticmethod
    def _build_upstream_headers(
        auth: AuthorizedProxyCall,
        request: Request,
        api_key: str,
    ) -> dict[str, str]:
        extra_hop = _connection_header_tokens(request.headers.items())
        blocked = _STRIPPED_REQUEST_HEADERS | extra_hop

        headers: dict[str, str] = {}
        for name, value in request.headers.items():
            lower = name.lower()
            if lower in blocked:
                continue
            headers[lower] = value

        headers["content-type"] = "application/json"
        headers["accept-encoding"] = "gzip, deflate"

        if auth.provider_route == "anthropic":
            headers["x-api-key"] = api_key
        elif auth.provider_route == "gemini":
            headers["authorization"] = f"Bearer {api_key}"
        elif auth.provider_route == "openrouter":
            headers["authorization"] = f"Bearer {api_key}"
            headers["x-session-id"] = auth.openrouter_session_uuid

        return headers

    @staticmethod
    def _filter_response_headers(
        upstream_headers: httpx.Headers,
        secrets: list[str],
    ) -> dict[str, str]:
        extra_hop = _connection_header_tokens(upstream_headers.items())
        blocked = _STRIPPED_RESPONSE_HEADERS | extra_hop

        filtered: dict[str, str] = {}
        for name, value in upstream_headers.items():
            lower = name.lower()
            if lower in blocked:
                continue
            filtered[lower] = scrub_tokens(value, secrets)
        return filtered

    def _collect_secrets(self, token: str, key_env: str | None = None) -> list[str]:
        secrets: set[str] = set()
        if token:
            secrets.add(token)
        env_names = set(_STANDARD_KEY_ENVS)
        if key_env:
            env_names.add(key_env)
        for env_name in env_names:
            val = self._vault.get(env_name)
            if val:
                secrets.add(val)
        return sorted(secrets, key=len, reverse=True)

    @staticmethod
    def _scrub_bytes(raw: bytes, secrets: list[str]) -> bytes:
        if not raw:
            return raw
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            scrubber = _StreamingByteScrubber(secrets)
            return scrubber.feed(raw) + scrubber.flush()
        return scrub_tokens(text, secrets).encode("utf-8")

    @staticmethod
    def _json_error(status_code: int, message: str) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={"error": {"type": _error_type_for_status(status_code), "message": message}},
        )
