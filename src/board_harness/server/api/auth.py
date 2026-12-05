"""Two-entrance authentication, single-use bootstrap nonces, and strict Host/Origin enforcement."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from board_harness.core.db import Database
from board_harness.core.models import utc_now_iso
from board_harness.core.scrubber import TokenScrubber

SESSION_COOKIE_NAME = "bh_session"

_LOCALHOST_HOST_RE = re.compile(r"^localhost(?::\d+)?$", re.IGNORECASE)
_TESTSERVER_HOST_RE = re.compile(r"^testserver(?::\d+)?$", re.IGNORECASE)
_LOCALHOST_ORIGIN_RE = re.compile(r"^https?://localhost(?::\d+)?$", re.IGNORECASE)
_TESTSERVER_ORIGIN_RE = re.compile(r"^https?://testserver(?::\d+)?$", re.IGNORECASE)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def is_allowed_host(host: str | None, *, testing: bool = False) -> bool:
    if not host:
        return False
    candidate = host.strip()
    if _LOCALHOST_HOST_RE.fullmatch(candidate):
        return True
    return bool(testing and _TESTSERVER_HOST_RE.fullmatch(candidate))


def is_allowed_origin(origin: str | None, *, testing: bool = False) -> bool:
    if origin is None:
        return True
    candidate = origin.strip()
    if not candidate:
        return False
    if _LOCALHOST_ORIGIN_RE.fullmatch(candidate):
        return True
    return bool(testing and _TESTSERVER_ORIGIN_RE.fullmatch(candidate))


class HostOriginMiddleware:
    """Pure ASGI middleware enforcing localhost-only Host/Origin on browser/user routes.

    Agent (`/agent/*`) and model-proxy (`/proxy/*`) routes bypass this check because containers
    reach the server via internal Docker network hostnames.
    """

    def __init__(self, app: ASGIApp, *, testing: bool = False) -> None:
        self.app = app
        self.testing = testing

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

        if not is_allowed_host(host, testing=self.testing) or not is_allowed_origin(
            origin, testing=self.testing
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
        url = f"http://localhost:{self.port}/#{nonce}" if self.port else f"http://localhost/#{nonce}"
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
