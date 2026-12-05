"""Two-entrance authentication, single-use bootstrap nonces, and strict Host/Origin enforcement."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from board_harness.core.db import Database
from board_harness.core.models import utc_now_iso
from board_harness.core.scrubber import TokenScrubber

SESSION_COOKIE_NAME = "bh_session"

_LOCALHOST_HOST_RE = re.compile(r"^localhost(?::(\d+))?$", re.IGNORECASE)
_TESTSERVER_HOST_RE = re.compile(r"^testserver(?::(\d+))?$", re.IGNORECASE)
_LOCALHOST_ORIGIN_RE = re.compile(r"^https?://localhost(?::(\d+))?$", re.IGNORECASE)
_TESTSERVER_ORIGIN_RE = re.compile(r"^https?://testserver(?::(\d+))?$", re.IGNORECASE)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _valid_port(raw_port: str | None) -> tuple[bool, int | None]:
    if raw_port is None:
        return True, None
    port = int(raw_port)
    if 1 <= port <= 65535:
        return True, port
    return False, None


def _parse_host(host: str | None, *, testing: bool = False) -> tuple[str, int | None] | None:
    if not host:
        return None
    candidate = host.strip()
    m = _LOCALHOST_HOST_RE.fullmatch(candidate)
    if m:
        ok, port = _valid_port(m.group(1))
        return ("localhost", port) if ok else None
    if testing:
        m_test = _TESTSERVER_HOST_RE.fullmatch(candidate)
        if m_test:
            ok, port = _valid_port(m_test.group(1))
            return ("testserver", port) if ok else None
    return None


def _parse_origin(origin: str, *, testing: bool = False) -> tuple[str, int | None] | None:
    candidate = origin.strip()
    if not candidate:
        return None
    m = _LOCALHOST_ORIGIN_RE.fullmatch(candidate)
    if m:
        ok, port = _valid_port(m.group(1))
        return ("localhost", port) if ok else None
    if testing:
        m_test = _TESTSERVER_ORIGIN_RE.fullmatch(candidate)
        if m_test:
            ok, port = _valid_port(m_test.group(1))
            return ("testserver", port) if ok else None
    return None


def _parse_public_port_env() -> tuple[int | None, bool]:
    """Read `BOARD_PUBLIC_PORT`: returns `(fixed_port, allow_ephemeral)`."""
    raw = os.environ.get("BOARD_PUBLIC_PORT", "").strip().lower()
    if not raw:
        return None, False
    if raw in ("0", "ephemeral"):
        return None, True
    if raw.isdigit():
        val = int(raw)
        if 1 <= val <= 65535:
            return val, False
    return None, False


def is_allowed_host(
    host: str | None,
    *,
    testing: bool = False,
    allowed_ports: Collection[int] | None = None,
) -> bool:
    parsed = _parse_host(host, testing=testing)
    if parsed is None:
        return False
    hostname, port = parsed
    if hostname == "testserver":
        return True
    if port is None:
        return True
    if allowed_ports is not None:
        return port in allowed_ports
    return True


def is_allowed_origin(
    origin: str | None,
    *,
    host: str | None = None,
    testing: bool = False,
    allowed_ports: Collection[int] | None = None,
) -> bool:
    if origin is None:
        return True
    parsed_origin = _parse_origin(origin, testing=testing)
    if parsed_origin is None:
        return False
    origin_host, origin_port = parsed_origin
    if host is not None:
        parsed_host = _parse_host(host, testing=testing)
        if parsed_host is None:
            return False
        host_name, host_port = parsed_host
        if origin_host != host_name or origin_port != host_port:
            return False
    if origin_host == "localhost" and origin_port is not None and allowed_ports is not None:
        return origin_port in allowed_ports
    return True


class HostOriginMiddleware:
    """Pure ASGI middleware enforcing localhost-only Host/Origin on browser/user routes.

    Agent (`/agent/*`) and model-proxy (`/proxy/*`) routes bypass this check because containers
    reach the server via internal Docker network hostnames.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        testing: bool = False,
        allowed_ports: Collection[int] | None = None,
    ) -> None:
        self.app = app
        self.testing = testing
        self._explicit_allowed_ports: frozenset[int] | None = (
            frozenset(allowed_ports) if allowed_ports is not None else None
        )

    def _resolve_allowed_ports(self, scope: Scope) -> frozenset[int] | None:
        if self._explicit_allowed_ports is not None:
            return self._explicit_allowed_ports
        fastapi_app = scope.get("app")
        if fastapi_app is not None:
            state = getattr(fastapi_app, "state", None)
            auth = getattr(state, "auth", None) if state is not None else None
            if isinstance(auth, AuthContext):
                return auth.allowed_host_ports()
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if (
            path == "/agent"
            or path.startswith("/agent/")
            or path == "/proxy"
            or path.startswith("/proxy/")
        ):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = headers.get("host")
        origin = headers.get("origin")
        allowed_ports = self._resolve_allowed_ports(scope)

        if not is_allowed_host(
            host, testing=self.testing, allowed_ports=allowed_ports
        ) or not is_allowed_origin(
            origin, host=host, testing=self.testing, allowed_ports=allowed_ports
        ):
            response = JSONResponse(
                status_code=403,
                content={"detail": "Forbidden Host or Origin."},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


@dataclass
class AuthContext:
    db: Database
    session_secret: str
    scrubber: TokenScrubber
    port: int = 8080
    public_port: int | None = None
    allow_ephemeral_port: bool = False
    _pinned_host_port: int | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.public_port is None and not self.allow_ephemeral_port:
            env_port, env_ephemeral = _parse_public_port_env()
            if env_port is not None:
                self.public_port = env_port
            elif env_ephemeral:
                self.allow_ephemeral_port = True

    def allowed_host_ports(self) -> frozenset[int] | None:
        """Return permitted localhost ports, or None while a Docker ephemeral port is unpinned."""
        if self.allow_ephemeral_port and self._pinned_host_port is None:
            return None
        ports: set[int] = set()
        if self.port and self.port > 0:
            ports.add(self.port)
        if self.public_port and self.public_port > 0:
            ports.add(self.public_port)
        if self._pinned_host_port and self._pinned_host_port > 0:
            ports.add(self._pinned_host_port)
        return frozenset(ports) if ports else None

    def pin_host_from_header(self, host: str | None) -> None:
        """Pin the Docker ephemeral host port on first valid authenticated nonce exchange."""
        if not self.allow_ephemeral_port or self._pinned_host_port is not None:
            return
        parsed = _parse_host(host, testing=False)
        if parsed is not None:
            hostname, port = parsed
            if hostname == "localhost" and port is not None:
                self._pinned_host_port = port

    def extract_bearer(self, request: Request) -> str | None:
        raw = request.headers.get("authorization")
        if not raw:
            return None
        parts = raw.split(" ", 1)
        if len(parts) != 2 or parts[0] != "Bearer" or not parts[1]:
            return None
        return parts[1]

    def verify_session_secret(self, candidate: str | None) -> bool:
        if not candidate or not self.session_secret:
            return False
        return hmac.compare_digest(candidate, self.session_secret)

    def require_user(self, request: Request) -> None:
        cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if self.verify_session_secret(cookie):
            return
        bearer = self.extract_bearer(request)
        if self.verify_session_secret(bearer):
            return
        raise HTTPException(status_code=401, detail="Authentication required.")

    def require_bearer_session_secret(self, request: Request) -> None:
        bearer = self.extract_bearer(request)
        if self.verify_session_secret(bearer):
            return
        raise HTTPException(status_code=401, detail="Session secret bearer token required.")

    def require_agent(self, request: Request) -> str:
        token = self.extract_bearer(request)
        if not token:
            raise HTTPException(status_code=401, detail="Agent bearer token required.")
        if self.verify_session_secret(token):
            raise HTTPException(status_code=401, detail="Invalid agent token.")

        digest = sha256_hex(token)
        row = self.db.query_one(
            "SELECT name, token_hash FROM agents WHERE token_hash = ?",
            (digest,),
        )
        if row is None or not hmac.compare_digest(str(row["token_hash"]), digest):
            raise HTTPException(status_code=401, detail="Invalid agent token.")

        # Register verified agent token in scrubber so resumed sessions still redact it everywhere.
        self.scrubber.add(token)
        return str(row["name"])

    def mint_nonce(self) -> dict[str, Any]:
        nonce = secrets.token_urlsafe(32)
        nonce_hash = sha256_hex(nonce)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO auth_nonces (nonce_hash, created_at, used_at) VALUES (?, ?, NULL)",
                (nonce_hash, now),
            )
        url_port = self.public_port or self.port
        url = f"http://localhost:{url_port}/#{nonce}" if url_port else f"http://localhost/#{nonce}"
        return {"nonce": nonce, "url": url}

    def exchange_nonce(self, nonce: str) -> bool:
        if not nonce:
            return False
        nonce_hash = sha256_hex(nonce)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE auth_nonces SET used_at = ? WHERE nonce_hash = ? AND used_at IS NULL",
                (now, nonce_hash),
            )
            return cur.rowcount == 1
