"""Per-agent model proxy authorization gate and single in-flight slot guard."""
from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass
from typing import Any, cast

from board_harness.core.catalog import ModelCatalog, ProviderRoute, load_catalog
from board_harness.core.db import Database
from board_harness.core.models import NetworkMode, ProxyGateVerdict

logger = logging.getLogger(__name__)

_ROUTE_DEFAULTS: dict[str, tuple[str, str, str]] = {
    "anthropic": ("https://api.anthropic.com", "/v1/messages", "ANTHROPIC_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "/chat/completions", "GEMINI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "/chat/completions", "OPENROUTER_API_KEY"),
}


class ProxyGateError(Exception):
    """Raised when ``ProxyGate.authorize`` refuses a proxy request."""

    def __init__(self, status_code: int, reason: str) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


@dataclass(frozen=True)
class AuthorizedProxyCall:
    """Routing and policy metadata for an authorized in-flight proxy call."""

    agent_name: str
    provider_route: ProviderRoute
    model_id: str
    inference_path: str
    upstream_base_url: str
    key_env: str
    openrouter_session_uuid: str
    network_mode: NetworkMode


class ProxyGate:
    """Authorizes per-agent proxy calls against live SQLite state and enforces 1 in-flight call."""

    def __init__(self, db: Database, catalog: ModelCatalog | None = None) -> None:
        self._db = db
        self._catalog = catalog or load_catalog()
        self._lock = threading.Lock()
        self._inflight: dict[str, int] = {}

    def __repr__(self) -> str:
        with self._lock:
            active = sum(1 for count in self._inflight.values() if count > 0)
        return f"ProxyGate(inflight_agents={active})"

    def __str__(self) -> str:
        return repr(self)

    def authorize(
        self,
        *,
        token: str,
        subpath: str,
        body: dict[str, Any],
        network_mode: str = "open",
    ) -> AuthorizedProxyCall:
        """Validate token, path, pinned model, live agent state, and acquire the in-flight slot."""
        if not isinstance(token, str) or not token:
            raise ProxyGateError(401, "Missing or invalid agent proxy token")

        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        row = self._db.query_one(
            """
            SELECT name, model_alias, provider_route, model_id, state, openrouter_session_uuid
            FROM agents
            WHERE token_hash = ?
            """,
            (token_hash,),
        )
        if row is None:
            logger.debug("Proxy request rejected: unknown agent token")
            raise ProxyGateError(401, "Unknown agent proxy token")

        agent_name = str(row["name"])
        model_alias = str(row["model_alias"])
        provider_route = cast(ProviderRoute, str(row["provider_route"]))
        assigned_model_id = str(row["model_id"])
        agent_state = str(row["state"])
        openrouter_session_uuid = str(row["openrouter_session_uuid"])

        upstream_base_url, inference_path, key_env = self._resolve_route_details(
            model_alias=model_alias,
            model_id=assigned_model_id,
            provider_route=provider_route,
        )

        # Accept at most a single leading '/' (FastAPI's {subpath:path} strips the leading '/'),
        # with exact string equality afterwards and no path normalization.
        normalized_subpath = subpath if subpath.startswith("/") else f"/{subpath}"
        if normalized_subpath != inference_path:
            logger.debug("Proxy request rejected for %s: disallowed path", agent_name)
            raise ProxyGateError(403, "Requested inference path is not permitted for this agent")

        if not isinstance(body, dict):
            logger.debug("Proxy request rejected for %s: body is not a JSON object", agent_name)
            raise ProxyGateError(403, "Request body must be a JSON object")

        if "models" in body:
            logger.debug("Proxy request rejected for %s: models fallback array forbidden", agent_name)
            raise ProxyGateError(403, "Fallback 'models' arrays are not permitted")

        requested_model = body.get("model")
        if not isinstance(requested_model, str) or requested_model != assigned_model_id:
            logger.debug("Proxy request rejected for %s: model mismatch", agent_name)
            raise ProxyGateError(403, "Requested model does not match assigned agent model")

        if agent_state != "working":
            logger.debug("Proxy request rejected for %s: state is %s", agent_name, agent_state)
            raise ProxyGateError(403, f"Agent is not in working state (current state: {agent_state})")

        mode: NetworkMode = "closed" if network_mode == "closed" else "open"

        with self._lock:
            if self._inflight.get(agent_name, 0) > 0:
                logger.debug("Proxy request rejected for %s: model call already in flight", agent_name)
                raise ProxyGateError(409, "Agent already has a model call in flight")
            self._inflight[agent_name] = 1

        return AuthorizedProxyCall(
            agent_name=agent_name,
            provider_route=provider_route,
            model_id=assigned_model_id,
            inference_path=inference_path,
            upstream_base_url=upstream_base_url,
            key_env=key_env,
            openrouter_session_uuid=openrouter_session_uuid,
            network_mode=mode,
        )

    def check_and_acquire(
        self,
        token: str,
        subpath: str,
        body: dict[str, Any],
    ) -> ProxyGateVerdict:
        """``ProxyGateProvider`` protocol adapter returning a non-raising ``ProxyGateVerdict``."""
        network_mode = self._read_network_mode()
        try:
            call = self.authorize(
                token=token,
                subpath=subpath,
                body=body,
                network_mode=network_mode,
            )
        except ProxyGateError as exc:
            return ProxyGateVerdict(
                allowed=False,
                status_code=exc.status_code,
                reason=exc.reason,
                agent_name=None,
                network_mode=network_mode,
            )

        return ProxyGateVerdict(
            allowed=True,
            status_code=200,
            reason="",
            agent_name=call.agent_name,
            provider_route=call.provider_route,
            model_id=call.model_id,
            upstream_base_url=call.upstream_base_url,
            inference_path=call.inference_path,
            key_env=call.key_env,
            openrouter_session_uuid=call.openrouter_session_uuid,
            network_mode=call.network_mode,
        )

    def release(self, agent_name: str) -> None:
        """Release the in-flight slot for *agent_name*. Idempotent and never goes negative."""
        with self._lock:
            current = self._inflight.get(agent_name, 0)
            if current <= 1:
                self._inflight.pop(agent_name, None)
            else:
                self._inflight[agent_name] = current - 1

    def inflight_count(self, agent_name: str) -> int:
        """Return the current in-flight call count for *agent_name*."""
        with self._lock:
            return self._inflight.get(agent_name, 0)

    def _read_network_mode(self) -> NetworkMode:
        row = self._db.query_one("SELECT network_mode FROM session_meta WHERE id = 1")
        if row is not None and str(row["network_mode"]) == "closed":
            return "closed"
        return "open"

    def _resolve_route_details(
        self,
        *,
        model_alias: str,
        model_id: str,
        provider_route: str,
    ) -> tuple[str, str, str]:
        for candidate in (model_alias, model_id):
            try:
                resolved = self._catalog.resolve(candidate)
            except ValueError:
                continue
            return resolved.upstream_base_url, resolved.inference_path, resolved.key_env
        return _ROUTE_DEFAULTS[provider_route]
