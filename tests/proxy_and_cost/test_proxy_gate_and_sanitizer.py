"""``ProxyGate`` (per-agent authorisation + single in-flight slot) and ``strip_closed_mode_tools``.

SPEC.md ("API keys" -> *Per-agent token & proxy gate*, *Closed-mode tool stripping*): the proxy accepts a token
only for that agent's assigned provider, exact single model ID and exact inference path, and forwards only
while the **server-owned** agent state is ``working`` with no other model call in flight.  In Closed network
mode provider-side web/search/URL tools are stripped so an isolated agent cannot reach the internet through
the provider's cloud.

Contract clarifications this module pins (API_CONTRACTS.md section 3 is silent on them):

* ``ProxyGate(db)`` reads the live ``agents`` table.  The token is looked up by
  ``sha256(token.encode()).hexdigest() == agents.token_hash``; provider route / model / path / key variable /
  upstream URL come from the agent's catalogue entry.  In-flight counters are in memory.
* ``gate.authorize(token=, subpath=, body=, network_mode=)`` returns an ``AuthorizedProxyCall`` and *raises*
  ``ProxyGateError`` (importable from ``board_harness.server.proxy.gate``) carrying ``.status_code`` (401, 403
  or 409) for every refusal.  A refusal never acquires an in-flight slot.
* ``gate.release(agent_name)`` is idempotent and can never drive the counter below zero;
  ``gate.inflight_count(agent_name)`` reports the current counter.
* ``subpath`` may arrive with or without a single leading ``/`` (FastAPI's ``{subpath:path}`` has none) and is
  compared *exactly* afterwards - no normalisation of ``..``, ``//``, case or trailing slashes.
* The gate also satisfies ``board_harness.core.models.ProxyGateProvider`` (``check_and_acquire`` returning a
  ``ProxyGateVerdict`` instead of raising; network mode taken from ``session_meta``).  Where
  ``contracts/API_CONTRACTS.md`` prose and ``core/models.py`` disagree about that signature, the executable
  ``core/models.py`` wins.
* ``strip_closed_mode_tools`` is pure and mode-agnostic; the *Open* vs *Closed* decision is made by
  ``ModelProxy`` from ``session_meta.network_mode`` and is covered by ``TestNetworkModeWiring`` below.
"""
# ruff: noqa: I001
# ^ board_harness.server.* does not exist until Wave 2, so ruff cannot yet classify it as first-party and
#   would demand an order that flips the moment the modules land.  The order below is the final one.
from __future__ import annotations

import contextlib
import copy
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from proxy_cost_support import (
    REAL_KEYS,
    SeededAgent,
    SeededSession,
    Upstream,
    all_log_text,
    anthropic_stream,
    build_proxy_stack,
    chat_body,
    chat_stream,
    hash_token,
    sse_response,
)

from board_harness.core.models import ProxyGateProvider, ProxyGateVerdict
from board_harness.server.proxy.gate import AuthorizedProxyCall, ProxyGate, ProxyGateError
from board_harness.server.proxy.sanitizer import strip_closed_mode_tools

ALIASES = ["opus", "gemini", "gpt-6-1", "gpt-6-2"]
OPENROUTER_ALIASES = ["gpt-6-1", "gpt-6-2"]


# --------------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------------
def authorize(
    gate: ProxyGate,
    agent: SeededAgent,
    *,
    body: dict[str, Any] | None = None,
    subpath: str | None = None,
    token: str | None = None,
    network_mode: str = "open",
) -> AuthorizedProxyCall:
    return gate.authorize(
        token=agent.token if token is None else token,
        subpath=agent.inference_path if subpath is None else subpath,
        body=chat_body(agent) if body is None else body,
        network_mode=network_mode,
    )


def refusal(gate: ProxyGate, agent: SeededAgent, **kwargs: Any) -> ProxyGateError:
    with pytest.raises(ProxyGateError) as info:
        authorize(gate, agent, **kwargs)
    return info.value


@pytest.fixture
def gate(seeded: SeededSession) -> ProxyGate:
    return ProxyGate(seeded.db)


# --------------------------------------------------------------------------------------------------
# happy path
# --------------------------------------------------------------------------------------------------
class TestAllowedCalls:
    @pytest.mark.parametrize("alias", ALIASES)
    def test_valid_token_path_model_and_working_state_is_allowed_and_takes_the_single_slot(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        assert gate.inflight_count(agent.name) == 0

        call = authorize(gate, agent)

        assert isinstance(call, AuthorizedProxyCall)
        assert gate.inflight_count(agent.name) == 1

    @pytest.mark.parametrize("alias", ALIASES)
    def test_authorized_call_tells_the_forwarder_exactly_where_and_with_which_key_to_go(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        call = authorize(gate, agent)

        assert call.agent_name == agent.name
        assert call.provider_route == agent.provider_route
        assert call.model_id == agent.model_id
        assert call.inference_path == agent.inference_path
        assert call.upstream_base_url == agent.upstream_base_url
        assert call.key_env == agent.key_env
        assert call.network_mode == "open"

    def test_catalogue_routing_table_is_what_the_spec_says(self, seeded: SeededSession, gate: ProxyGate) -> None:
        expected = {
            "opus": ("anthropic", "https://api.anthropic.com", "/v1/messages", "ANTHROPIC_API_KEY"),
            "gemini": (
                "gemini",
                "https://generativelanguage.googleapis.com/v1beta/openai",
                "/chat/completions",
                "GEMINI_API_KEY",
            ),
            "gpt-6-1": ("openrouter", "https://openrouter.ai/api/v1", "/chat/completions", "OPENROUTER_API_KEY"),
            "gpt-6-2": ("openrouter", "https://openrouter.ai/api/v1", "/chat/completions", "OPENROUTER_API_KEY"),
        }
        for alias, (route, base, path, key_env) in expected.items():
            call = authorize(gate, seeded[alias])
            assert (call.provider_route, call.upstream_base_url, call.inference_path, call.key_env) == (
                route,
                base,
                path,
                key_env,
            )

    @pytest.mark.parametrize("alias", OPENROUTER_ALIASES)
    def test_openrouter_call_carries_that_agents_own_session_uuid(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        call = authorize(gate, agent)
        assert call.openrouter_session_uuid == agent.openrouter_session_uuid

    @pytest.mark.parametrize("alias", ALIASES)
    def test_subpath_is_accepted_with_or_without_a_single_leading_slash(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        """FastAPI's ``/proxy/{token}/{subpath:path}`` hands the gate ``v1/messages`` - no leading slash."""
        agent = seeded[alias]
        assert authorize(gate, agent, subpath=agent.inference_path.lstrip("/")).agent_name == agent.name
        gate.release(agent.name)
        assert authorize(gate, agent, subpath=agent.inference_path).agent_name == agent.name

    @pytest.mark.parametrize("mode", ["open", "closed"])
    def test_network_mode_is_carried_through_to_the_authorized_call(
        self, seeded: SeededSession, gate: ProxyGate, mode: str
    ) -> None:
        assert authorize(gate, seeded["opus"], network_mode=mode).network_mode == mode

    @pytest.mark.parametrize("alias", ALIASES)
    def test_unrelated_body_fields_are_not_the_gates_business(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        body = chat_body(
            agent,
            temperature=0.2,
            max_tokens=4096,
            tools=[{"type": "function", "function": {"name": "bash"}}],
            stream_options={"include_usage": True},
            metadata={"user_id": "x"},
            reasoning={"effort": "high"},
        )
        assert authorize(gate, agent, body=body).agent_name == agent.name

    def test_allowed_call_does_not_mutate_the_callers_body(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["gemini"]
        body = chat_body(agent, tools=[{"google_search": {}}])
        before = copy.deepcopy(body)
        authorize(gate, agent, body=body, network_mode="closed")
        assert body == before


# --------------------------------------------------------------------------------------------------
# the single in-flight slot
# --------------------------------------------------------------------------------------------------
class TestInflightSlot:
    @pytest.mark.parametrize("alias", ALIASES)
    def test_second_concurrent_request_for_the_same_agent_is_409_and_release_reopens_the_slot(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        authorize(gate, agent)
        assert gate.inflight_count(agent.name) == 1

        err = refusal(gate, agent)
        assert err.status_code == 409
        assert gate.inflight_count(agent.name) == 1, "a refused call must not take or free a slot"

        gate.release(agent.name)
        assert gate.inflight_count(agent.name) == 0

        authorize(gate, agent)
        assert gate.inflight_count(agent.name) == 1

    def test_two_different_agents_are_independent_of_each_other(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        for alias in ALIASES:
            authorize(gate, seeded[alias])
        assert [gate.inflight_count(seeded[a].name) for a in ALIASES] == [1, 1, 1, 1]

        gate.release(seeded["gemini"].name)
        assert [gate.inflight_count(seeded[a].name) for a in ALIASES] == [1, 0, 1, 1]
        assert refusal(gate, seeded["opus"]).status_code == 409
        assert authorize(gate, seeded["gemini"]).agent_name == seeded["gemini"].name

    def test_the_two_openrouter_agents_do_not_share_one_provider_wide_slot(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        authorize(gate, seeded["gpt-6-1"])
        assert authorize(gate, seeded["gpt-6-2"]).agent_name == seeded["gpt-6-2"].name

    def test_release_is_idempotent_and_the_counter_never_goes_negative(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        """``finally`` + client-disconnect paths can both release.  A counter that dips to -1 would later
        admit two concurrent calls for one agent."""
        agent = seeded["opus"]
        authorize(gate, agent)
        gate.release(agent.name)
        gate.release(agent.name)
        gate.release(agent.name)
        assert gate.inflight_count(agent.name) == 0

        authorize(gate, agent)
        assert refusal(gate, agent).status_code == 409, "double release must not have created spare capacity"

    def test_releasing_an_agent_with_nothing_in_flight_or_an_unknown_name_is_a_silent_noop(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        gate.release("heron")
        gate.release("no-such-agent")
        assert gate.inflight_count("heron") == 0
        assert gate.inflight_count("no-such-agent") == 0

    def test_release_only_frees_the_named_agents_slot(self, seeded: SeededSession, gate: ProxyGate) -> None:
        authorize(gate, seeded["opus"])
        authorize(gate, seeded["gemini"])
        gate.release(seeded["opus"].name)
        assert gate.inflight_count(seeded["gemini"].name) == 1

    def test_many_acquire_release_cycles_leave_the_gate_clean(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["gpt-6-1"]
        for _ in range(50):
            authorize(gate, agent)
            gate.release(agent.name)
        assert gate.inflight_count(agent.name) == 0

    def test_exactly_one_of_many_simultaneous_requests_wins_the_slot(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        agent = seeded["opus"]
        contenders = 24
        barrier = threading.Barrier(contenders)

        def attempt(_: int) -> int:
            barrier.wait(timeout=10)
            try:
                authorize(gate, agent)
            except ProxyGateError as err:
                return err.status_code
            return 200

        with ThreadPoolExecutor(max_workers=contenders) as pool:
            outcomes = list(pool.map(attempt, range(contenders)))

        assert sorted(outcomes) == [200] + [409] * (contenders - 1)
        assert gate.inflight_count(agent.name) == 1

    def test_simultaneous_requests_from_different_agents_all_win_their_own_slot(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        barrier = threading.Barrier(len(ALIASES))

        def attempt(alias: str) -> int:
            barrier.wait(timeout=10)
            try:
                authorize(gate, seeded[alias])
            except ProxyGateError as err:
                return err.status_code
            return 200

        with ThreadPoolExecutor(max_workers=len(ALIASES)) as pool:
            assert list(pool.map(attempt, ALIASES)) == [200] * len(ALIASES)


# --------------------------------------------------------------------------------------------------
# 401 - who are you?
# --------------------------------------------------------------------------------------------------
class TestAuthentication:
    @pytest.mark.parametrize(
        "make_token",
        [
            pytest.param(lambda a: "", id="empty"),
            pytest.param(lambda a: "nope", id="garbage"),
            pytest.param(lambda a: f"{a.token}x", id="valid-plus-char"),
            pytest.param(lambda a: a.token[:-1], id="valid-minus-char"),
            pytest.param(lambda a: a.token.upper(), id="case-changed"),
            pytest.param(lambda a: f" {a.token}", id="leading-space"),
            pytest.param(lambda a: f"{a.token} ", id="trailing-space"),
            pytest.param(lambda a: f"{a.token}\n", id="trailing-newline"),
            pytest.param(lambda a: f"{a.token}/", id="trailing-slash"),
            pytest.param(lambda a: f"{a.token}/v1/messages", id="token-with-path-glued-on"),
            pytest.param(lambda a: hash_token(a.token), id="the-stored-hash-is-not-a-credential"),
            pytest.param(lambda a: f"Bearer {a.token}", id="bearer-prefixed"),
            pytest.param(lambda a: a.name, id="agent-name"),
            pytest.param(lambda a: a.openrouter_session_uuid, id="session-uuid"),
        ],
    )
    @pytest.mark.parametrize("alias", ALIASES)
    def test_unknown_or_mangled_token_is_401_and_takes_no_slot(
        self, seeded: SeededSession, gate: ProxyGate, alias: str, make_token: Callable[[SeededAgent], str]
    ) -> None:
        agent = seeded[alias]
        supplied = make_token(agent)
        err = refusal(gate, agent, token=supplied)
        assert err.status_code == 401
        assert gate.inflight_count(agent.name) == 0
        if len(supplied) >= 12:
            assert supplied not in f"{err!s} {err!r}", "the refusal must not echo the presented credential"

    def test_401_wins_over_every_other_problem(self, seeded: SeededSession, gate: ProxyGate) -> None:
        """An unauthenticated caller learns nothing about paths, models or agent state."""
        agent = seeded["opus"]
        seeded.set_state(agent, "idle")
        authorize(gate, seeded["gemini"])  # irrelevant in-flight call
        err = refusal(gate, agent, token="bogus", subpath="/chat/completions", body={"model": "x", "models": []})
        assert err.status_code == 401

    def test_one_agents_token_cannot_borrow_another_agents_identity(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        """Opus's token with Gemini's path and model: still just an Opus caller, so 403 (wrong path/model)."""
        opus, gemini = seeded["opus"], seeded["gemini"]
        err = refusal(gate, opus, subpath=gemini.inference_path, body=chat_body(gemini))
        assert err.status_code == 403
        assert gate.inflight_count(opus.name) == 0
        assert gate.inflight_count(gemini.name) == 0

    def test_token_lookup_follows_the_database_not_a_cache(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["opus"]
        authorize(gate, agent)
        gate.release(agent.name)
        seeded.db.execute("UPDATE agents SET token_hash = ? WHERE name = ?", (hash_token("rotated"), agent.name))
        assert refusal(gate, agent).status_code == 401
        assert authorize(gate, agent, token="rotated").agent_name == agent.name


# --------------------------------------------------------------------------------------------------
# 403 - wrong path
# --------------------------------------------------------------------------------------------------
ANTHROPIC_BAD_PATHS = [
    "/v1/complete",
    "/chat/completions",
    "/v1/chat/completions",
    "/v1/messages/",
    "//v1/messages",
    "/v1//messages",
    "/v1/messages/../models",
    "/v1/messages/../messages",
    "/./v1/messages",
    "/v1/messages/.",
    "/v1/messages/count_tokens",
    "/v1/messages/batches",
    "/v1/models",
    "/v1/message",
    "/v2/messages",
    "/V1/Messages",
    "/v1/messages?beta=true",
    "/v1/messages#frag",
    "/v1/messages%2F..%2Fmodels",
    "/v1/messages/%2e%2e/models",
    "/v1/messages ",
    " /v1/messages",
    "/v1/messages\n",
    "/v1/messages\x00",
    "/v1/messages.json",
    "v1/messages/",
    "/",
    "",
]
CHAT_BAD_PATHS = [
    "/v1/messages",
    "/chat/completions/",
    "//chat/completions",
    "/chat//completions",
    "/v1/chat/completions",
    "/chat/completions/../models",
    "/chat/completions/../chat/completions",
    "/./chat/completions",
    "/models",
    "/embeddings",
    "/completions",
    "/responses",
    "/chat/completion",
    "/CHAT/COMPLETIONS",
    "/chat/completions?stream=true",
    "/chat/completions%2F..%2Fmodels",
    "/chat/completions ",
    "/chat/completions\x00",
    "/",
    "",
]


class TestPathPinning:
    @pytest.mark.parametrize("path", ANTHROPIC_BAD_PATHS, ids=repr)
    def test_anthropic_agent_may_only_use_exactly_v1_messages(
        self, seeded: SeededSession, gate: ProxyGate, path: str
    ) -> None:
        agent = seeded["opus"]
        err = refusal(gate, agent, subpath=path)
        assert err.status_code == 403
        assert gate.inflight_count(agent.name) == 0

    @pytest.mark.parametrize("path", CHAT_BAD_PATHS, ids=repr)
    @pytest.mark.parametrize("alias", ["gemini", "gpt-6-1", "gpt-6-2"])
    def test_chat_agents_may_only_use_exactly_chat_completions(
        self, seeded: SeededSession, gate: ProxyGate, alias: str, path: str
    ) -> None:
        agent = seeded[alias]
        err = refusal(gate, agent, subpath=path)
        assert err.status_code == 403
        assert gate.inflight_count(agent.name) == 0

    def test_anthropic_agent_cannot_use_the_chat_completions_route_even_with_a_valid_body(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        assert refusal(gate, seeded["opus"], subpath="/chat/completions").status_code == 403

    @pytest.mark.parametrize("alias", ["gemini", "gpt-6-1"])
    def test_chat_agent_cannot_use_the_anthropic_messages_route(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        assert refusal(gate, seeded[alias], subpath="/v1/messages").status_code == 403

    def test_path_refusal_precedes_the_in_flight_check(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["opus"]
        authorize(gate, agent)
        assert refusal(gate, agent, subpath="/v1/models").status_code == 403
        assert gate.inflight_count(agent.name) == 1


# --------------------------------------------------------------------------------------------------
# 403 - model pinning
# --------------------------------------------------------------------------------------------------
def bad_models_for(agent: SeededAgent) -> list[Any]:
    others = {
        "claude-opus-5-5",
        "gemini-4-neon",
        "openai/gpt-6.1-sol",
        "openai/gpt-6.2-sol",
        "gpt-6.1-sol",
        "claude-opus-5",
        "anthropic/claude-opus-5.5",
        "openrouter/auto",
        "gpt-4o",
    } - {agent.model_id}
    mangled: list[Any] = [
        f"{agent.model_id}:online",
        f"{agent.model_id}:nitro",
        f"{agent.model_id}:floor",
        f"{agent.model_id}:online:nitro",
        f"{agent.model_id.upper()}",
        f" {agent.model_id}",
        f"{agent.model_id} ",
        f"{agent.model_id}\n",
        f"{agent.model_id}-latest",
        f"{agent.model_id}x",
        agent.model_id[:-1],
        "",
        None,
        0,
        True,
        [agent.model_id],
        {"id": agent.model_id},
    ]
    return sorted(others) + mangled


class TestModelPinning:
    @pytest.mark.parametrize("alias", ALIASES)
    def test_any_model_other_than_the_exact_assigned_id_is_403(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        for bad in bad_models_for(agent):
            body = chat_body(agent)
            body["model"] = bad
            err = refusal(gate, agent, body=body)
            assert err.status_code == 403, f"model={bad!r} slipped through"
            assert gate.inflight_count(agent.name) == 0, f"model={bad!r} leaked a slot"

    @pytest.mark.parametrize("alias", ALIASES)
    def test_missing_model_key_is_403(self, seeded: SeededSession, gate: ProxyGate, alias: str) -> None:
        agent = seeded[alias]
        body = chat_body(agent)
        del body["model"]
        assert refusal(gate, agent, body=body).status_code == 403
        assert refusal(gate, agent, body={}).status_code == 403
        assert gate.inflight_count(agent.name) == 0

    @pytest.mark.parametrize("alias", OPENROUTER_ALIASES)
    def test_openrouter_online_suffix_is_403_so_the_web_plugin_shortcut_cannot_be_used(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        body = chat_body(agent)
        body["model"] = f"openai/gpt-{'6.1' if alias == 'gpt-6-1' else '6.2'}-sol:online"
        assert refusal(gate, agent, body=body, network_mode="open").status_code == 403
        assert refusal(gate, agent, body=body, network_mode="closed").status_code == 403

    def test_one_openrouter_agent_cannot_call_the_other_openrouter_agents_model(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        sol61, sol62 = seeded["gpt-6-1"], seeded["gpt-6-2"]
        assert refusal(gate, sol61, body=chat_body(sol62)).status_code == 403
        assert refusal(gate, sol62, body=chat_body(sol61)).status_code == 403

    @pytest.mark.parametrize("alias", ALIASES)
    @pytest.mark.parametrize(
        "fallbacks",
        [
            pytest.param([], id="empty-list"),
            pytest.param(["anthropic/claude-opus-5.5"], id="one-foreign-model"),
            pytest.param(["openai/gpt-6.1-sol"], id="same-as-pinned-model"),
            pytest.param(["openai/gpt-6.1-sol", "anthropic/claude-opus-5.5"], id="two-models"),
            pytest.param(None, id="null"),
            pytest.param("openai/gpt-6.1-sol", id="string-not-list"),
            pytest.param({}, id="empty-object"),
        ],
    )
    def test_presence_of_a_models_fallback_array_is_403_even_when_empty_or_harmless(
        self, seeded: SeededSession, gate: ProxyGate, alias: str, fallbacks: Any
    ) -> None:
        """OpenRouter silently *routes to* ``models[...]`` when the primary fails, bypassing the pin."""
        agent = seeded[alias]
        body = chat_body(agent)
        body["models"] = fallbacks
        err = refusal(gate, agent, body=body)
        assert err.status_code == 403
        assert gate.inflight_count(agent.name) == 0

    def test_models_key_rejection_precedes_in_flight_conflict(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["gpt-6-1"]
        authorize(gate, agent)
        assert refusal(gate, agent, body=chat_body(agent, models=[])).status_code == 403
        assert refusal(gate, agent, body=chat_body(agent, model="wrong")).status_code == 403
        assert gate.inflight_count(agent.name) == 1


# --------------------------------------------------------------------------------------------------
# 403 - server-owned state
# --------------------------------------------------------------------------------------------------
DECOY_BODY_CLAIMS: dict[str, Any] = {
    "state": "working",
    "agent_state": "working",
    "x-agent-state": "working",
    "metadata": {"state": "working", "agent_state": "working"},
    "user": "state=working",
}


class TestServerOwnedState:
    @pytest.mark.parametrize("state", ["idle", "wake_in_flight", "paused", "failed"])
    @pytest.mark.parametrize("alias", ALIASES)
    def test_anything_but_working_is_403_and_takes_no_slot(
        self, seeded: SeededSession, gate: ProxyGate, alias: str, state: str
    ) -> None:
        agent = seeded[alias]
        seeded.set_state(agent, state)
        err = refusal(gate, agent)
        assert err.status_code == 403
        assert gate.inflight_count(agent.name) == 0

    @pytest.mark.parametrize("state", ["idle", "wake_in_flight", "paused", "failed"])
    def test_the_agent_cannot_talk_its_way_past_the_state_check_with_fields_in_the_request(
        self, seeded: SeededSession, gate: ProxyGate, state: str
    ) -> None:
        agent = seeded["opus"]
        seeded.set_state(agent, state)
        assert refusal(gate, agent, body=chat_body(agent, **DECOY_BODY_CLAIMS)).status_code == 403

    def test_state_is_read_live_from_the_database_on_every_call(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        agent = seeded["gemini"]
        seeded.set_state(agent, "idle")
        assert refusal(gate, agent).status_code == 403

        seeded.set_state(agent, "working")
        authorize(gate, agent)
        gate.release(agent.name)

        seeded.set_state(agent, "paused")
        assert refusal(gate, agent).status_code == 403

        seeded.set_state(agent, "working")
        assert authorize(gate, agent).agent_name == agent.name

    def test_interrupt_while_a_call_is_in_flight_blocks_the_next_call_but_the_old_slot_can_still_be_released(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        agent = seeded["opus"]
        authorize(gate, agent)
        seeded.set_state(agent, "idle")  # user pressed Interrupt: turn cancelled, agent idle

        assert refusal(gate, agent).status_code == 403, "state is checked before the in-flight slot (403, not 409)"
        assert gate.inflight_count(agent.name) == 1

        gate.release(agent.name)  # the draining stream finally closes
        assert gate.inflight_count(agent.name) == 0

    def test_other_agents_state_is_irrelevant(self, seeded: SeededSession, gate: ProxyGate) -> None:
        seeded.set_state(seeded["opus"], "failed")
        assert authorize(gate, seeded["gemini"]).agent_name == seeded["gemini"].name


# --------------------------------------------------------------------------------------------------
# no leaked slot, no leaked credential
# --------------------------------------------------------------------------------------------------
class TestRefusalHygiene:
    def test_every_class_of_refusal_leaves_inflight_untouched(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["gpt-6-1"]
        refusals: list[dict[str, Any]] = [
            {"token": "nope"},
            {"subpath": "/v1/messages"},
            {"body": chat_body(agent, model="openai/gpt-6.1-sol:online")},
            {"body": chat_body(agent, models=[])},
            {"body": {}},
        ]
        for kwargs in refusals:
            with pytest.raises(ProxyGateError):
                authorize(gate, agent, **kwargs)
            assert gate.inflight_count(agent.name) == 0
        seeded.set_state(agent, "paused")
        with pytest.raises(ProxyGateError):
            authorize(gate, agent)
        assert gate.inflight_count(agent.name) == 0

    def test_refusals_do_not_disturb_a_call_that_is_legitimately_in_flight(
        self, seeded: SeededSession, gate: ProxyGate
    ) -> None:
        agent = seeded["opus"]
        authorize(gate, agent)
        for kwargs in ({"token": "nope"}, {"subpath": "/v1/models"}, {"body": {}}, {}):
            with pytest.raises(ProxyGateError):
                authorize(gate, agent, **kwargs)
        assert gate.inflight_count(agent.name) == 1
        gate.release(agent.name)
        assert gate.inflight_count(agent.name) == 0

    def test_no_log_line_ever_contains_a_presented_or_stored_token(
        self, seeded: SeededSession, gate: ProxyGate, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        agent = seeded["opus"]
        for kwargs in (
            {},
            {},
            {"token": f"{agent.token}-wrong"},
            {"subpath": "/v1/models"},
            {"body": chat_body(agent, model="nope")},
        ):
            with contextlib.suppress(ProxyGateError):
                authorize(gate, agent, **kwargs)
        gate.release(agent.name)
        haystack = all_log_text(caplog.records)
        for a in seeded.agents.values():
            assert a.token not in haystack
            assert hash_token(a.token) not in haystack
        assert f"{agent.token}-wrong" not in haystack


# --------------------------------------------------------------------------------------------------
# the ProxyGateProvider protocol adapter from core/models.py
# --------------------------------------------------------------------------------------------------
class TestProxyGateProviderProtocol:
    def test_proxygate_satisfies_the_runtime_checkable_protocol(self, gate: ProxyGate) -> None:
        assert isinstance(gate, ProxyGateProvider)

    @pytest.mark.parametrize("alias", ALIASES)
    def test_allowed_verdict_describes_the_route_and_takes_the_slot(
        self, seeded: SeededSession, gate: ProxyGate, alias: str
    ) -> None:
        agent = seeded[alias]
        verdict = gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent))

        assert isinstance(verdict, ProxyGateVerdict)
        assert verdict.allowed is True
        assert verdict.status_code == 200
        assert verdict.agent_name == agent.name
        assert verdict.provider_route == agent.provider_route
        assert verdict.model_id == agent.model_id
        assert verdict.upstream_base_url == agent.upstream_base_url
        assert verdict.inference_path == agent.inference_path
        assert verdict.key_env == agent.key_env
        assert gate.inflight_count(agent.name) == 1

    def test_openrouter_verdict_carries_the_session_uuid(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["gpt-6-2"]
        verdict = gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent))
        assert verdict.openrouter_session_uuid == agent.openrouter_session_uuid

    @pytest.mark.parametrize("mode", ["open", "closed"])
    def test_verdict_network_mode_comes_from_session_meta(
        self, seeded: SeededSession, gate: ProxyGate, mode: str
    ) -> None:
        seeded.set_network_mode(mode)
        agent = seeded["opus"]
        assert gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent)).network_mode == mode

    @pytest.mark.parametrize(
        ("kwargs", "status"),
        [
            pytest.param({"token": "nope"}, 401, id="unknown-token"),
            pytest.param({"subpath": "/v1/complete"}, 403, id="wrong-path"),
            pytest.param({"body": {"model": "gpt-4o"}}, 403, id="wrong-model"),
            pytest.param({"body": {}}, 403, id="missing-model"),
        ],
    )
    def test_refusals_come_back_as_verdicts_not_exceptions(
        self, seeded: SeededSession, gate: ProxyGate, kwargs: dict[str, Any], status: int
    ) -> None:
        agent = seeded["opus"]
        verdict = gate.check_and_acquire(
            kwargs.get("token", agent.token),
            kwargs.get("subpath", agent.inference_path),
            kwargs.get("body", chat_body(agent)),
        )
        assert verdict.allowed is False
        assert verdict.status_code == status
        assert verdict.reason
        assert gate.inflight_count(agent.name) == 0
        if status == 401:
            assert verdict.agent_name is None, "an unauthenticated caller must not learn an agent name"

    def test_conflict_and_state_verdicts(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["opus"]
        assert gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent)).allowed
        conflict = gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent))
        assert (conflict.allowed, conflict.status_code) == (False, 409)

        gate.release(agent.name)
        seeded.set_state(agent, "paused")
        paused = gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent))
        assert (paused.allowed, paused.status_code) == (False, 403)

    def test_release_through_the_protocol_frees_the_slot(self, seeded: SeededSession, gate: ProxyGate) -> None:
        agent = seeded["gemini"]
        gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent))
        gate.release(agent.name)
        assert gate.check_and_acquire(agent.token, agent.inference_path, chat_body(agent)).allowed


# ==================================================================================================
# strip_closed_mode_tools
# ==================================================================================================
BASH_ANTHROPIC = {
    "name": "bash",
    "description": "Run a shell command in the sandbox",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}, "description": {"type": "string"}},
        "required": ["command"],
    },
}
BASH_TYPED = {"type": "bash_20250124", "name": "bash"}
BASH_FUNCTION = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a shell command in the sandbox",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
    },
}
WEB_SEARCH = {
    "type": "web_search_20250305",
    "name": "web_search",
    "max_uses": 5,
    "allowed_domains": ["example.com"],
}
WEB_FETCH = {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 3, "citations": {"enabled": True}}


def anthropic_body(tools: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "claude-opus-5-5",
        "max_tokens": 4096,
        "stream": True,
        "system": [{"type": "text", "text": "You may use web_search if allowed.", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Please run web_search for cats"}]}],
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "tools": tools,
    }
    body.update(extra)
    return body


class TestAnthropicStripping:
    def test_web_search_and_web_fetch_are_removed_and_bash_is_kept(self) -> None:
        body = anthropic_body([WEB_SEARCH, BASH_ANTHROPIC, WEB_FETCH])
        assert strip_closed_mode_tools("anthropic", body)["tools"] == [BASH_ANTHROPIC]

    @pytest.mark.parametrize(
        "tool",
        [
            pytest.param({"type": "web_search_20250305", "name": "web_search"}, id="search-current"),
            pytest.param({"type": "web_search_20260101", "name": "internet"}, id="search-future-version-odd-name"),
            pytest.param({"type": "web_fetch_20250910", "name": "web_fetch"}, id="fetch-current"),
            pytest.param({"type": "web_fetch_20261231", "name": "reader"}, id="fetch-future-version-odd-name"),
            pytest.param({"type": "web_search", "name": "anything"}, id="bare-type-prefix"),
            pytest.param({"name": "web_search", "description": "x", "input_schema": {"type": "object"}}, id="name-only-search"),
            pytest.param({"name": "web_fetch", "description": "x", "input_schema": {"type": "object"}}, id="name-only-fetch"),
            pytest.param({"type": "custom", "name": "web_search", "input_schema": {"type": "object"}}, id="custom-named-search"),
            pytest.param({"type": "custom", "name": "web_fetch", "input_schema": {"type": "object"}}, id="custom-named-fetch"),
        ],
    )
    def test_each_web_tool_form_is_matched_by_type_prefix_or_by_name(self, tool: dict[str, Any]) -> None:
        body = anthropic_body([tool, BASH_ANTHROPIC])
        assert strip_closed_mode_tools("anthropic", body)["tools"] == [BASH_ANTHROPIC]

    @pytest.mark.parametrize(
        "keeper",
        [
            pytest.param(BASH_ANTHROPIC, id="custom-bash"),
            pytest.param(BASH_TYPED, id="typed-bash"),
            pytest.param({"type": "text_editor_20250124", "name": "str_replace_editor"}, id="text-editor"),
            pytest.param({"type": "code_execution_20250522", "name": "code_execution"}, id="code-execution"),
            pytest.param({"name": "web_searcher", "description": "x", "input_schema": {"type": "object"}}, id="name-is-only-similar"),
            pytest.param({"name": "my_web_search_notes", "description": "x", "input_schema": {"type": "object"}}, id="name-contains-not-equals"),
            pytest.param({"name": "search_web", "description": "x", "input_schema": {"type": "object"}}, id="reversed-words"),
            pytest.param({"name": "notes", "description": "Do NOT call web_search or web_fetch here", "input_schema": {"type": "object"}}, id="description-mentions-it"),
            pytest.param({"type": "custom", "name": "websearch", "input_schema": {"type": "object"}}, id="no-underscore"),
        ],
    )
    def test_near_misses_and_ordinary_tools_are_preserved_untouched(self, keeper: dict[str, Any]) -> None:
        body = anthropic_body([WEB_SEARCH, keeper, WEB_FETCH])
        assert strip_closed_mode_tools("anthropic", body)["tools"] == [keeper]

    def test_order_of_surviving_tools_is_preserved(self) -> None:
        a = {"name": "a", "description": "", "input_schema": {"type": "object"}}
        b = {"name": "b", "description": "", "input_schema": {"type": "object"}}
        c = {"name": "c", "description": "", "input_schema": {"type": "object"}}
        body = anthropic_body([a, WEB_SEARCH, b, WEB_FETCH, c, {**WEB_SEARCH, "max_uses": 1}])
        assert [t["name"] for t in strip_closed_mode_tools("anthropic", body)["tools"]] == ["a", "b", "c"]

    def test_messages_system_and_every_other_field_are_untouched(self) -> None:
        body = anthropic_body([WEB_SEARCH, BASH_ANTHROPIC])
        result = strip_closed_mode_tools("anthropic", body)
        assert {k: v for k, v in result.items() if k != "tools"} == {k: v for k, v in body.items() if k != "tools"}
        assert "web_search" in result["messages"][0]["content"][0]["text"], "prose that merely mentions the tool stays"

    def test_stripping_every_tool_removes_tools_and_tool_choice_entirely(self) -> None:
        """Providers reject ``tools: []`` and a ``tool_choice`` with nothing to choose from."""
        body = anthropic_body([WEB_SEARCH, WEB_FETCH], tool_choice={"type": "any"})
        result = strip_closed_mode_tools("anthropic", body)
        assert "tools" not in result
        assert "tool_choice" not in result

    def test_tool_choice_forcing_a_stripped_tool_is_dropped_but_other_choices_survive(self) -> None:
        forced = anthropic_body([WEB_SEARCH, BASH_ANTHROPIC], tool_choice={"type": "tool", "name": "web_search"})
        assert "tool_choice" not in strip_closed_mode_tools("anthropic", forced)

        bash = anthropic_body([WEB_SEARCH, BASH_ANTHROPIC], tool_choice={"type": "tool", "name": "bash"})
        assert strip_closed_mode_tools("anthropic", bash)["tool_choice"] == {"type": "tool", "name": "bash"}

        auto = anthropic_body([WEB_SEARCH, BASH_ANTHROPIC], tool_choice={"type": "auto"})
        assert strip_closed_mode_tools("anthropic", auto)["tool_choice"] == {"type": "auto"}

    def test_request_without_tools_comes_back_equal_but_as_a_new_object(self) -> None:
        body = anthropic_body([])
        del body["tools"]
        result = strip_closed_mode_tools("anthropic", body)
        assert result == body
        assert result is not body

    def test_a_bash_only_request_is_returned_unchanged(self) -> None:
        body = anthropic_body([BASH_ANTHROPIC])
        assert strip_closed_mode_tools("anthropic", body) == body


GOOGLE_SEARCH = {"google_search": {}}
GOOGLE_SEARCH_RETRIEVAL = {
    "google_search_retrieval": {"dynamic_retrieval_config": {"mode": "MODE_DYNAMIC", "dynamic_threshold": 0.7}}
}
URL_CONTEXT = {"url_context": {}}


def gemini_body(tools: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "gemini-4-neon",
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "Use google_search when you can."},
            {"role": "user", "content": "what is url_context?"},
        ],
        "tools": tools,
    }
    body.update(extra)
    return body


class TestGeminiStripping:
    def test_google_search_google_search_retrieval_and_url_context_are_removed_and_bash_is_kept(self) -> None:
        body = gemini_body([GOOGLE_SEARCH, BASH_FUNCTION, GOOGLE_SEARCH_RETRIEVAL, URL_CONTEXT])
        assert strip_closed_mode_tools("gemini", body)["tools"] == [BASH_FUNCTION]

    @pytest.mark.parametrize(
        "tool",
        [
            pytest.param(GOOGLE_SEARCH, id="top-level-google_search"),
            pytest.param(GOOGLE_SEARCH_RETRIEVAL, id="top-level-google_search_retrieval"),
            pytest.param(URL_CONTEXT, id="top-level-url_context"),
            pytest.param({"type": "google_search"}, id="type-form-google_search"),
            pytest.param({"type": "url_context"}, id="type-form-url_context"),
            pytest.param({"type": "google_search_retrieval"}, id="type-form-retrieval"),
            pytest.param({"type": "function", "function": {"name": "google_search", "parameters": {}}}, id="function-form-google_search"),
            pytest.param({"type": "function", "function": {"name": "url_context", "parameters": {}}}, id="function-form-url_context"),
            pytest.param({"type": "function", "function": {"name": "google_search_retrieval"}}, id="function-form-retrieval"),
            # defence in depth: Gemini's REST layer also accepts the camelCase proto-JSON spellings
            pytest.param({"googleSearch": {}}, id="camel-googleSearch"),
            pytest.param({"googleSearchRetrieval": {}}, id="camel-googleSearchRetrieval"),
            pytest.param({"urlContext": {}}, id="camel-urlContext"),
            pytest.param({"GOOGLE_SEARCH": {}}, id="upper-case-key"),
        ],
    )
    def test_every_spelling_of_a_provider_side_search_tool_is_removed(self, tool: dict[str, Any]) -> None:
        body = gemini_body([tool, BASH_FUNCTION])
        assert strip_closed_mode_tools("gemini", body)["tools"] == [BASH_FUNCTION]

    def test_a_mixed_entry_loses_only_its_search_capabilities_not_its_function_declarations(self) -> None:
        mixed = {
            "function_declarations": [{"name": "bash", "parameters": {"type": "object"}}],
            "google_search": {},
            "url_context": {},
        }
        result = strip_closed_mode_tools("gemini", gemini_body([mixed]))
        assert result["tools"] == [{"function_declarations": [{"name": "bash", "parameters": {"type": "object"}}]}]

    def test_an_entry_left_empty_after_stripping_is_dropped_rather_than_sent_as_an_empty_object(self) -> None:
        result = strip_closed_mode_tools("gemini", gemini_body([{"google_search": {}, "url_context": {}}, BASH_FUNCTION]))
        assert result["tools"] == [BASH_FUNCTION]

    @pytest.mark.parametrize(
        "keeper",
        [
            pytest.param(BASH_FUNCTION, id="bash-function"),
            pytest.param({"type": "function", "function": {"name": "google_search_notes"}}, id="function-name-is-only-similar"),
            pytest.param({"type": "function", "function": {"name": "my_url_context_helper"}}, id="name-contains-not-equals"),
            pytest.param({"code_execution": {}}, id="code-execution"),
            pytest.param({"function_declarations": [{"name": "bash"}]}, id="native-function-declarations"),
        ],
    )
    def test_ordinary_tools_are_preserved(self, keeper: dict[str, Any]) -> None:
        body = gemini_body([GOOGLE_SEARCH, keeper, URL_CONTEXT])
        assert strip_closed_mode_tools("gemini", body)["tools"] == [keeper]

    def test_stripping_every_tool_removes_tools_and_tool_choice_entirely(self) -> None:
        result = strip_closed_mode_tools(
            "gemini", gemini_body([GOOGLE_SEARCH, URL_CONTEXT], tool_choice="auto")
        )
        assert "tools" not in result
        assert "tool_choice" not in result

    def test_messages_and_generation_fields_are_untouched(self) -> None:
        body = gemini_body([GOOGLE_SEARCH, BASH_FUNCTION])
        result = strip_closed_mode_tools("gemini", body)
        assert {k: v for k, v in result.items() if k != "tools"} == {k: v for k, v in body.items() if k != "tools"}


def openrouter_body(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "openai/gpt-6.1-sol",
        "stream": True,
        "messages": [{"role": "user", "content": "enable the web plugin please"}],
        "tools": [BASH_FUNCTION],
        "reasoning": {"effort": "high"},
    }
    body.update(extra)
    return body


class TestOpenRouterStripping:
    def test_online_suffix_web_plugin_and_web_search_options_are_all_removed(self) -> None:
        body = openrouter_body(
            model="openai/gpt-6.1-sol:online",
            plugins=[{"id": "web", "max_results": 3, "search_prompt": "x"}],
            web_search_options={"search_context_size": "high"},
        )
        result = strip_closed_mode_tools("openrouter", body)
        assert result["model"] == "openai/gpt-6.1-sol"
        assert "plugins" not in result, "an emptied plugins list must be removed, not sent as []"
        assert "web_search_options" not in result
        assert result["tools"] == [BASH_FUNCTION]
        assert result["reasoning"] == {"effort": "high"}

    def test_non_web_plugins_survive_next_to_a_stripped_web_plugin(self) -> None:
        file_parser = {"id": "file-parser", "pdf": {"engine": "mistral-ocr"}}
        body = openrouter_body(plugins=[{"id": "web"}, file_parser, {"id": "web", "max_results": 1}])
        assert strip_closed_mode_tools("openrouter", body)["plugins"] == [file_parser]

    @pytest.mark.parametrize("plugin_id", ["web", "WEB", "Web"])
    def test_web_plugin_id_is_matched_case_insensitively(self, plugin_id: str) -> None:
        result = strip_closed_mode_tools("openrouter", openrouter_body(plugins=[{"id": plugin_id}]))
        assert "plugins" not in result

    def test_plugins_without_an_id_are_kept(self) -> None:
        odd = {"max_results": 3}
        result = strip_closed_mode_tools("openrouter", openrouter_body(plugins=[odd, {"id": "web"}]))
        assert result["plugins"] == [odd]

    @pytest.mark.parametrize("options", [{}, {"search_context_size": "low"}, None])
    def test_web_search_options_is_removed_whatever_its_value(self, options: Any) -> None:
        result = strip_closed_mode_tools("openrouter", openrouter_body(web_search_options=options))
        assert "web_search_options" not in result

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("openai/gpt-6.1-sol:online", "openai/gpt-6.1-sol"),
            ("openai/gpt-6.2-sol:online", "openai/gpt-6.2-sol"),
            ("openai/gpt-6.1-sol", "openai/gpt-6.1-sol"),
            ("openai/gpt-6.1-sol:nitro", "openai/gpt-6.1-sol:nitro"),
            ("openai/gpt-6.1-sol:floor", "openai/gpt-6.1-sol:floor"),
        ],
    )
    def test_only_the_online_suffix_is_stripped_from_the_model(self, model: str, expected: str) -> None:
        assert strip_closed_mode_tools("openrouter", openrouter_body(model=model))["model"] == expected

    def test_body_without_a_model_does_not_crash_and_gains_no_model(self) -> None:
        body = openrouter_body()
        del body["model"]
        assert "model" not in strip_closed_mode_tools("openrouter", body)

    @pytest.mark.parametrize(
        "server_tool",
        [
            pytest.param({"type": "openrouter:web_search"}, id="openrouter-server-web-search"),
            pytest.param({"type": "openrouter:web_fetch"}, id="openrouter-server-web-fetch"),
            pytest.param({"type": "web_search_preview"}, id="openai-hosted-web-search-preview"),
            pytest.param({"type": "web_search"}, id="bare-web-search"),
        ],
    )
    def test_hosted_web_tools_in_the_tools_array_are_removed_as_defence_in_depth(
        self, server_tool: dict[str, Any]
    ) -> None:
        body = openrouter_body(tools=[server_tool, BASH_FUNCTION, {"type": "openrouter:datetime"}])
        assert strip_closed_mode_tools("openrouter", body)["tools"] == [BASH_FUNCTION, {"type": "openrouter:datetime"}]

    def test_an_already_clean_request_is_returned_equal(self) -> None:
        body = openrouter_body()
        assert strip_closed_mode_tools("openrouter", body) == body


# --------------------------------------------------------------------------------------------------
# properties common to every route
# --------------------------------------------------------------------------------------------------
def dirty_body(route: str) -> dict[str, Any]:
    if route == "anthropic":
        return anthropic_body([WEB_SEARCH, BASH_ANTHROPIC, WEB_FETCH], tool_choice={"type": "auto"})
    if route == "gemini":
        return gemini_body([GOOGLE_SEARCH, BASH_FUNCTION, URL_CONTEXT, GOOGLE_SEARCH_RETRIEVAL])
    return openrouter_body(
        model="openai/gpt-6.1-sol:online",
        plugins=[{"id": "web"}, {"id": "file-parser"}],
        web_search_options={"search_context_size": "high"},
    )


ROUTES = ["anthropic", "gemini", "openrouter"]


class TestSanitizerCommonProperties:
    @pytest.mark.parametrize("route", ROUTES)
    def test_callers_dict_is_never_mutated_and_a_new_object_is_returned(self, route: str) -> None:
        body = dirty_body(route)
        before = copy.deepcopy(body)
        result = strip_closed_mode_tools(route, body)

        assert body == before, "input dict was mutated in place"
        assert result is not body
        assert result != body, "the dirty fixture really did need cleaning"
        if "tools" in body and "tools" in result:
            assert result["tools"] is not body["tools"]

    @pytest.mark.parametrize("route", ROUTES)
    def test_mutating_the_result_cannot_reach_back_into_the_original(self, route: str) -> None:
        body = dirty_body(route)
        before = copy.deepcopy(body)
        result = strip_closed_mode_tools(route, body)
        for value in result.values():
            if isinstance(value, list):
                value.append("tampered")
                for item in value[:-1]:
                    if isinstance(item, dict):
                        item["tampered"] = True
            elif isinstance(value, dict):
                value["tampered"] = True
        assert body == before

    @pytest.mark.parametrize("route", ROUTES)
    def test_stripping_is_idempotent(self, route: str) -> None:
        once = strip_closed_mode_tools(route, dirty_body(route))
        assert strip_closed_mode_tools(route, once) == once

    @pytest.mark.parametrize("route", ROUTES)
    def test_an_empty_body_is_returned_empty(self, route: str) -> None:
        assert strip_closed_mode_tools(route, {}) == {}

    def test_an_unknown_provider_route_fails_loudly_instead_of_passing_the_body_through(self) -> None:
        with pytest.raises(ValueError, match="(?i)route|provider|unknown"):
            strip_closed_mode_tools("bogus", {"tools": [WEB_SEARCH]})


# --------------------------------------------------------------------------------------------------
# Open vs Closed network mode, observed on the wire through the real ModelProxy
# --------------------------------------------------------------------------------------------------
TOOL_BODIES: dict[str, Callable[[], dict[str, Any]]] = {
    "opus": lambda: {"tools": [WEB_SEARCH, BASH_ANTHROPIC, WEB_FETCH]},
    "gemini": lambda: {"tools": [GOOGLE_SEARCH, BASH_FUNCTION, URL_CONTEXT, GOOGLE_SEARCH_RETRIEVAL]},
    "gpt-6-1": lambda: {
        "tools": [BASH_FUNCTION],
        "plugins": [{"id": "web", "max_results": 2}, {"id": "file-parser"}],
        "web_search_options": {"search_context_size": "high"},
    },
}


def happy_stream(alias: str) -> list[bytes]:
    return anthropic_stream() if alias == "opus" else chat_stream()


class TestNetworkModeWiring:
    @pytest.mark.parametrize("alias", sorted(TOOL_BODIES))
    async def test_open_mode_forwards_provider_side_tools_untouched(
        self, seeded: SeededSession, alias: str
    ) -> None:
        seeded.set_network_mode("open")
        agent = seeded[alias]
        upstream = Upstream(lambda _req: sse_response(happy_stream(alias)))
        stack = build_proxy_stack(seeded, upstream)
        sent = chat_body(agent, **TOOL_BODIES[alias]())

        response = await stack.post(agent, sent)

        assert response.status_code == 200
        forwarded = upstream.only.json
        for key, value in TOOL_BODIES[alias]().items():
            assert forwarded[key] == value, f"open mode must not touch {key!r}"

    @pytest.mark.parametrize("alias", sorted(TOOL_BODIES))
    async def test_closed_mode_strips_provider_side_tools_before_they_leave_the_server(
        self, seeded: SeededSession, alias: str
    ) -> None:
        seeded.set_network_mode("closed")
        agent = seeded[alias]
        upstream = Upstream(lambda _req: sse_response(happy_stream(alias)))
        stack = build_proxy_stack(seeded, upstream)
        sent = chat_body(agent, **TOOL_BODIES[alias]())

        response = await stack.post(agent, sent)

        assert response.status_code == 200
        forwarded = upstream.only.json
        forwarded.pop("stream_options", None)  # chat routes may gain include_usage (see forwarder suite)
        assert forwarded == strip_closed_mode_tools(agent.provider_route, sent)
        blob = upstream.only.body.decode()
        for needle in ("web_search", "web_fetch", "google_search", "url_context", "\"web\""):
            assert needle not in blob, f"{needle} reached the provider in closed mode"
        assert "bash" in blob, "the bash tool must survive"

    async def test_closed_mode_keeps_content_length_consistent_with_the_rewritten_body(
        self, seeded: SeededSession
    ) -> None:
        seeded.set_network_mode("closed")
        agent = seeded["opus"]
        upstream = Upstream(lambda _req: sse_response(anthropic_stream()))
        stack = build_proxy_stack(seeded, upstream)

        await stack.post(agent, chat_body(agent, **TOOL_BODIES["opus"]()))

        assert int(upstream.only.headers["content-length"]) == len(upstream.only.body)

    @pytest.mark.parametrize("mode", ["open", "closed"])
    async def test_online_model_suffix_is_refused_by_the_gate_in_both_modes_and_never_forwarded(
        self, seeded: SeededSession, mode: str
    ) -> None:
        seeded.set_network_mode(mode)
        agent = seeded["gpt-6-1"]
        upstream = Upstream(lambda _req: sse_response(chat_stream()))
        stack = build_proxy_stack(seeded, upstream)

        response = await stack.post(agent, chat_body(agent, model="openai/gpt-6.1-sol:online"))

        assert response.status_code == 403
        assert upstream.requests == []
        assert stack.gate.inflight_count(agent.name) == 0

    async def test_real_provider_keys_never_appear_in_a_refused_response(self, seeded: SeededSession) -> None:
        agent = seeded["gemini"]
        stack = build_proxy_stack(seeded, Upstream())
        response = await stack.post(agent, chat_body(agent, model="gemini-4-hydrogen"))
        assert response.status_code == 403
        for secret in (*REAL_KEYS.values(), agent.token):
            assert secret not in response.text
