"""``CostMeter`` (the authoritative spend meter) and ``ModelProxy`` (the streaming key-injecting forwarder).

SPEC.md ("API keys" -> *Proxy*, *Token scrubbing*; "Cost"): each agent sends its model calls to
``/proxy/<token>/...`` with no real key; the server attaches the right key, forwards to the provider, streams the
response back, meters it, and never lets a key or a token reach a log, an error body or the page.

Contract clarifications this module pins (API_CONTRACTS.md section 3 is silent on them):

**CostMeter**

* ``CostMeter(db)`` implements ``UsageSink``; it reads ``session_meta.spend_alert_step_usd`` /
  ``last_alerted_milestone`` and appends to ``spend_ledger``.  ``check_spend_milestone`` exists both as a
  module-level function and as ``CostMeter.check_spend_milestone`` (static).
* ``UsageRecord`` token buckets are **disjoint**: ``input_tokens`` = *uncached* prompt tokens,
  ``cached_input_tokens`` = cache reads, ``cache_write_tokens`` = cache writes.  The prompt size used for
  Freehand's long-context tier is their **sum**; the tier applies to the *whole* request.
  ``output_tokens`` already contains ``reasoning_tokens`` (OpenAI semantics) - reasoning is never billed twice.
* A record with ``reported_cost_usd is not None`` is priced at exactly that (``0.0`` is a legitimate value).
  Otherwise Freehand's ``PRICING`` (via ``base_model``) prices it; an unpriced model stores tokens,
  ``cost_usd = 0.0``, ``cost_known = False`` and the agent's ``cost_known`` flag stays ``False``.

**ModelProxy**

* ``ModelProxy(gate=, vault=, usage_sink=, http_client=, db=)`` exposes ``.router`` serving
  ``/proxy/{token}/{subpath:path}``.  Network mode is read from ``session_meta`` per request.
* Usage normalisation from the wire: Anthropic ``input_tokens`` (already uncached) / ``cache_read_input_tokens`` /
  ``cache_creation_input_tokens`` / ``output_tokens``; OpenAI-chat ``prompt_tokens`` **minus** cached and
  cache-write tokens -> ``input_tokens``, ``completion_tokens`` -> ``output_tokens`` (reasoning included),
  OpenRouter ``usage.cost`` -> ``reported_cost_usd`` (only on the openrouter route).  Streaming usage is the
  *latest cumulative* value, never a sum of snapshots.
* Exactly one ``record_usage`` per metered upstream response (normal or interrupted); none for upstream
  non-2xx / transport failures that produced no stream.
* Upstream non-2xx responses pass through with their status, ``retry-after`` and JSON body (scrubbed);
  transport failures become ``504`` (timeouts) or ``502`` (everything else) with a JSON ``{"error": ...}`` body.
* Chat streaming requests get ``stream_options.include_usage = true`` forced on (the meter must always see
  usage); non-streaming and Anthropic requests never gain ``stream_options``.
* Real keys and agent tokens are scrubbed from every byte the proxy emits (error bodies *and* relayed SSE,
  including secrets split across chunk boundaries) and from every log record / traceback.
"""
# ruff: noqa: I001
# ^ board_harness.server.* does not exist until Wave 2, so ruff cannot yet classify it as first-party and
#   would demand an order that flips the moment the modules land.  The order below is the final one.
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from freehand.runtime.agent import LONG_CONTEXT_ABOVE, PRICING, base_model
from proxy_cost_support import (
    REAL_ANTHROPIC_KEY,
    REAL_GEMINI_KEY,
    REAL_KEYS,
    REAL_OPENROUTER_KEY,
    FileAccessSpy,
    CapturedRequest,
    ProxyStack,
    RecordingSink,
    SeededAgent,
    SeededSession,
    StaticVault,
    Upstream,
    all_log_text,
    anthropic_stream,
    build_proxy_stack,
    chat_body,
    chat_stream,
    handoff_keys,
    resplit,
    seed_session,
    sse_event,
    sse_response,
)

from board_harness.core.db import Database
from board_harness.core.models import SpendSummary, UsageRecord, UsageSink
from board_harness.server.cost import meter as meter_module
from board_harness.server.cost.meter import CostMeter, check_spend_milestone


# ==================================================================================================
# CostMeter
# ==================================================================================================
def usage(agent: SeededAgent, *, model_id: str | None = None, **fields: Any) -> UsageRecord:
    return UsageRecord(
        agent_name=agent.name,
        provider_route=agent.provider_route,
        model_id=model_id or agent.model_id,
        **fields,
    )


@pytest.fixture
def meter(seeded: SeededSession) -> CostMeter:
    return CostMeter(seeded.db)


PRICE_CASES = [
    # --- claude-opus-5-5: $4 in / $0.20 cached / $5 write / $20 out per million, no long tier ---------------
    ("opus", {"input_tokens": 1_000_000}, 4.00),
    ("opus", {"cached_input_tokens": 1_000_000}, 0.20),
    ("opus", {"cache_write_tokens": 1_000_000}, 5.00),
    ("opus", {"output_tokens": 1_000_000}, 20.00),
    ("opus", {"input_tokens": 100_000, "cached_input_tokens": 200_000, "cache_write_tokens": 50_000, "output_tokens": 10_000}, 0.89),
    ("opus", {"input_tokens": 900_000, "cached_input_tokens": 900_000}, 3.78),  # 1.8M prompt: opus has no long tier
    # --- gemini-4-neon: $3 / $0.15 / $3 / $15, no long tier ---------------------------------------------------
    ("gemini", {"input_tokens": 1_000_000}, 3.00),
    ("gemini", {"cached_input_tokens": 1_000_000}, 0.15),
    ("gemini", {"cache_write_tokens": 1_000_000}, 3.00),
    ("gemini", {"output_tokens": 1_000_000}, 15.00),
    ("gemini", {"input_tokens": 500_000, "cached_input_tokens": 400_000, "cache_write_tokens": 100_000, "output_tokens": 20_000}, 2.16),
    # --- gpt-6.1-sol and gpt-6.2-sol: $2 / $0.10 / $2.50 / $10 (long: $4 / $0.20 / $5 / $15 above 272k) -----
    # (a 1M-token *prompt* would already be in the long tier, so the per-bucket base rates use 200k; only output
    #  - which never counts toward the tier - can safely use a full million)
    ("gpt-6-1", {"input_tokens": 200_000}, 0.40),
    ("gpt-6-1", {"cached_input_tokens": 200_000}, 0.02),
    ("gpt-6-1", {"cache_write_tokens": 200_000}, 0.50),
    ("gpt-6-1", {"output_tokens": 1_000_000}, 10.00),
    ("gpt-6-1", {"input_tokens": 100_000, "cached_input_tokens": 100_000, "cache_write_tokens": 10_000, "output_tokens": 5_000}, 0.285),
    ("gpt-6-2", {"input_tokens": 200_000}, 0.40),
    ("gpt-6-2", {"cached_input_tokens": 200_000}, 0.02),
    ("gpt-6-2", {"cache_write_tokens": 200_000}, 0.50),
    ("gpt-6-2", {"output_tokens": 1_000_000}, 10.00),
    ("gpt-6-2", {"input_tokens": 100_000, "cached_input_tokens": 100_000, "cache_write_tokens": 10_000, "output_tokens": 5_000}, 0.285),
    # --- the long-context threshold is strictly "greater than 272,000" and counts the whole prompt -------------
    ("gpt-6-1", {"input_tokens": 272_000}, 0.544),  # exactly at the line: base rate
    ("gpt-6-1", {"input_tokens": 272_001}, 1.088004),  # one over: *all* tokens at the long rate
    ("gpt-6-2", {"input_tokens": 272_000}, 0.544),
    ("gpt-6-2", {"input_tokens": 272_001}, 1.088004),
    ("gpt-6-1", {"input_tokens": 1_000_000}, 4.00),  # a 1M prompt is entirely long-tier: $4/M, not $2/M
    ("gpt-6-2", {"cached_input_tokens": 1_000_000}, 0.20),
    ("gpt-6-2", {"cache_write_tokens": 1_000_000}, 5.00),
    ("gpt-6-1", {"input_tokens": 300_000, "output_tokens": 10_000}, 1.35),  # 1.2 + 0.15
    ("gpt-6-1", {"input_tokens": 200_000, "cached_input_tokens": 100_000, "cache_write_tokens": 10_000, "output_tokens": 10_000}, 1.02),
    ("gpt-6-1", {"input_tokens": 100_000, "cached_input_tokens": 172_000}, 0.2172),  # 272,000 total via cache reads: base
    ("gpt-6-1", {"input_tokens": 100_000, "cached_input_tokens": 172_001}, 0.4344002),  # 272,001 total: long
    ("gpt-6-1", {"cache_write_tokens": 272_000}, 0.68),
    ("gpt-6-1", {"cache_write_tokens": 272_001}, 1.360005),
    ("gpt-6-1", {"input_tokens": 1_000, "output_tokens": 500_000}, 5.002),  # output size never triggers the tier
    ("gpt-6-1", {"input_tokens": 272_000, "output_tokens": 100}, 0.545),
    ("gpt-6-2", {"input_tokens": 100_000, "cached_input_tokens": 172_001}, 0.4344002),
]


def price_id(case: tuple[str, dict[str, int], float]) -> str:
    alias, fields, _ = case
    return alias + ":" + ",".join(f"{k.split('_')[0]}={v}" for k, v in fields.items())


class TestPricingMath:
    def test_the_pinned_freehand_price_table_matches_the_literals_this_suite_relies_on(self) -> None:
        """If a Freehand bump changes a price, this fails loudly *here* instead of as 30 confusing USD diffs."""
        assert LONG_CONTEXT_ABOVE == 272_000
        expected = {
            "claude-opus-5-5": (4, 0.20, 5, 20),
            "gemini-4-neon": (3, 0.15, 3, 15),
            "gpt-6.1-sol": (2, 0.10, 2.5, 10),
            "gpt-6.2-sol": (2, 0.10, 2.5, 10),
        }
        for model, (inp, cached, write, out) in expected.items():
            rate = PRICING[model]
            assert (rate["input"], rate["cached_input"], rate["cache_write"], rate["output"]) == pytest.approx(
                (inp / 1e6, cached / 1e6, write / 1e6, out / 1e6)
            )
        assert "long" not in PRICING["claude-opus-5-5"]
        assert "long" not in PRICING["gemini-4-neon"]
        assert PRICING["gpt-6.1-sol"]["long"]["input"] == pytest.approx(4 / 1e6)
        assert PRICING["gpt-6.2-sol"]["long"]["output"] == pytest.approx(15 / 1e6)

    def test_cost_meter_is_a_usage_sink(self, meter: CostMeter) -> None:
        assert isinstance(meter, UsageSink)

    @pytest.mark.parametrize("case", PRICE_CASES, ids=price_id)
    def test_exact_usd_for_uncached_cached_cache_write_output_and_the_long_context_tier(
        self, seeded: SeededSession, meter: CostMeter, case: tuple[str, dict[str, int], float]
    ) -> None:
        alias, fields, expected = case
        agent = seeded[alias]

        summary = meter.record_usage(usage(agent, **fields))

        assert isinstance(summary, SpendSummary)
        assert summary.agent_name == agent.name
        assert summary.agent_spend.cost_usd == pytest.approx(expected, rel=1e-9, abs=1e-12)
        assert summary.session_total_usd == pytest.approx(expected, rel=1e-9, abs=1e-12)
        assert summary.agent_spend.cost_known is True
        (row,) = seeded.ledger_rows(agent)
        assert row["cost_usd"] == pytest.approx(expected, rel=1e-9, abs=1e-12)
        assert row["cost_known"] == 1

    def test_openrouter_prefixed_model_id_is_priced_from_the_same_table_as_the_bare_name(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        assert agent.model_id == "openai/gpt-6.1-sol"
        summary = meter.record_usage(usage(agent, input_tokens=200_000))
        assert summary.agent_spend.cost_usd == pytest.approx(0.40)
        assert summary.agent_spend.cost_known is True

    def test_reasoning_tokens_are_tracked_but_never_billed_on_top_of_output(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        summary = meter.record_usage(usage(agent, input_tokens=1_000, output_tokens=10_000, reasoning_tokens=8_000))
        assert summary.agent_spend.output_tokens == 10_000
        assert summary.agent_spend.reasoning_tokens == 8_000
        assert summary.agent_spend.cost_usd == pytest.approx(1_000 * 2 / 1e6 + 10_000 * 10 / 1e6)

    def test_a_models_own_long_above_threshold_overrides_the_global_272k_one(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        """``claude-haiku-5-5`` switches to its long tier above 100,000 prompt tokens, not 272,000."""
        agent = seeded["opus"]
        at_line = meter.record_usage(usage(agent, model_id="claude-haiku-5-5", input_tokens=100_000))
        assert at_line.agent_spend.cost_usd == pytest.approx(100_000 * 0.10 / 1e6)
        over = meter.record_usage(usage(agent, model_id="claude-haiku-5-5", input_tokens=100_001))
        assert over.agent_spend.cost_usd - at_line.agent_spend.cost_usd == pytest.approx(100_001 * 0.50 / 1e6)

    @pytest.mark.parametrize("mix", [
        pytest.param({"input_tokens": 50_000, "cached_input_tokens": 10_000, "cache_write_tokens": 5_000, "output_tokens": 2_000}, id="small-prompt-65k"),
        pytest.param({"input_tokens": 150_000, "cached_input_tokens": 100_000, "cache_write_tokens": 30_000, "output_tokens": 20_000}, id="large-prompt-280k"),
        pytest.param({"input_tokens": 700_000, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1}, id="huge-prompt-700k"),
    ])
    @pytest.mark.parametrize("model", sorted(PRICING))
    def test_every_model_in_freehands_table_is_priced_exactly_like_freehands_own_meter(
        self, seeded: SeededSession, meter: CostMeter, model: str, mix: dict[str, int]
    ) -> None:
        """Parity sweep against the formula in ``freehand.runtime.agent.Agent.account``."""
        rate_table = PRICING[base_model(model)]
        prompt = mix["input_tokens"] + mix["cached_input_tokens"] + mix["cache_write_tokens"]
        rate = rate_table["long"] if rate_table.get("long") and prompt > int(rate_table.get("long_above") or LONG_CONTEXT_ABOVE) else rate_table
        expected = (
            mix["input_tokens"] * rate["input"]
            + mix["cached_input_tokens"] * rate["cached_input"]
            + mix["cache_write_tokens"] * rate.get("cache_write", rate["input"])
            + mix["output_tokens"] * rate["output"]
        )

        summary = meter.record_usage(usage(seeded["gpt-6-1"], model_id=model, **mix))

        assert summary.agent_spend.cost_known is True
        assert summary.agent_spend.cost_usd == pytest.approx(expected, rel=1e-9, abs=1e-12)


class TestReportedCostAndUnknownModels:
    def test_openrouter_reported_cost_beats_the_price_table_even_for_a_priced_model(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        summary = meter.record_usage(
            usage(agent, input_tokens=1_000_000, output_tokens=1_000_000, reported_cost_usd=0.123456)
        )
        assert summary.agent_spend.cost_usd == pytest.approx(0.123456)  # the table would say $12.00
        assert summary.agent_spend.cost_known is True
        assert seeded.ledger_rows(agent)[0]["cost_usd"] == pytest.approx(0.123456)

    def test_a_reported_cost_of_exactly_zero_is_honoured_not_treated_as_missing(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        """Falsy-zero trap: ``if record.reported_cost_usd:`` would fall back to the table and bill $12."""
        agent = seeded["gpt-6-2"]
        summary = meter.record_usage(usage(agent, input_tokens=1_000_000, output_tokens=1_000_000, reported_cost_usd=0.0))
        assert summary.agent_spend.cost_usd == 0.0
        assert summary.agent_spend.cost_known is True
        assert summary.session_total_usd == 0.0

    def test_reported_cost_is_used_for_a_model_that_is_not_in_the_table_and_marks_cost_known(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        summary = meter.record_usage(
            usage(agent, model_id="acme/unpriced-model-9", input_tokens=5_000, output_tokens=700, reported_cost_usd=0.5)
        )
        assert summary.agent_spend.cost_usd == pytest.approx(0.5)
        assert summary.agent_spend.cost_known is True

    def test_openrouter_without_a_reported_cost_falls_back_to_the_price_table(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        summary = meter.record_usage(usage(agent, input_tokens=200_000, reported_cost_usd=None))
        assert summary.agent_spend.cost_usd == pytest.approx(0.40)

    def test_unknown_model_without_a_reported_cost_records_tokens_but_adds_nothing_to_the_total(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        known = meter.record_usage(usage(seeded["opus"], input_tokens=1_000_000))  # $4.00 for another agent

        summary = meter.record_usage(
            usage(
                agent,
                model_id="acme/unpriced-model-9",
                input_tokens=1_234,
                cached_input_tokens=567,
                cache_write_tokens=89,
                output_tokens=4_321,
                reasoning_tokens=1_000,
            )
        )

        assert summary.agent_spend.cost_usd == 0.0
        assert summary.agent_spend.cost_known is False
        assert (
            summary.agent_spend.input_tokens,
            summary.agent_spend.cached_input_tokens,
            summary.agent_spend.cache_write_tokens,
            summary.agent_spend.output_tokens,
            summary.agent_spend.reasoning_tokens,
        ) == (1_234, 567, 89, 4_321, 1_000)
        assert known.session_total_usd == pytest.approx(4.00)
        assert summary.session_total_usd == pytest.approx(4.00)
        (row,) = seeded.ledger_rows(agent)
        assert row["cost_usd"] == 0.0
        assert row["cost_known"] == 0
        assert (row["input_tokens"], row["output_tokens"], row["model_id"]) == (1_234, 4_321, "acme/unpriced-model-9")

    def test_cost_known_stays_false_for_that_agent_but_other_agents_are_unaffected(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        sol = seeded["gpt-6-1"]
        meter.record_usage(usage(sol, model_id="acme/unpriced-model-9", input_tokens=10))
        later = meter.record_usage(usage(sol, input_tokens=200_000))  # priced call afterwards
        other = meter.record_usage(usage(seeded["opus"], input_tokens=1_000_000))

        assert later.agent_spend.cost_known is False, "an agent with any unpriced call can never claim a complete total"
        assert later.agent_spend.cost_usd == pytest.approx(0.40)
        assert other.agent_spend.cost_known is True

    def test_unknown_model_never_moves_a_spend_milestone(self, seeded: SeededSession, meter: CostMeter) -> None:
        summary = meter.record_usage(
            usage(seeded["gpt-6-1"], model_id="acme/unpriced-model-9", input_tokens=900_000_000)
        )
        assert summary.new_milestone_usd is None
        assert seeded.last_alerted_milestone() == 0


class TestInterruptedCostRecords:
    def test_partial_usage_of_an_interrupted_stream_is_priced_and_flagged(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["opus"]
        summary = meter.record_usage(
            usage(agent, input_tokens=1_200, cached_input_tokens=4_500, cache_write_tokens=300, output_tokens=1, interrupted=True)
        )
        expected = 1_200 * 4 / 1e6 + 4_500 * 0.20 / 1e6 + 300 * 5 / 1e6 + 1 * 20 / 1e6  # 0.00722
        assert expected == pytest.approx(0.00722)
        assert summary.agent_spend.cost_usd == pytest.approx(expected)
        assert summary.agent_spend.input_tokens == 1_200
        (row,) = seeded.ledger_rows(agent)
        assert row["interrupted"] == 1
        assert row["cost_known"] == 1

    def test_interrupted_and_completed_calls_accumulate_together(self, seeded: SeededSession, meter: CostMeter) -> None:
        agent = seeded["gemini"]
        meter.record_usage(usage(agent, input_tokens=100_000, output_tokens=0, interrupted=True))
        summary = meter.record_usage(usage(agent, input_tokens=100_000, output_tokens=10_000))
        assert summary.agent_spend.input_tokens == 200_000
        assert summary.agent_spend.output_tokens == 10_000
        assert summary.agent_spend.cost_usd == pytest.approx(0.3 + 0.3 + 0.15)
        assert [r["interrupted"] for r in seeded.ledger_rows(agent)] == [1, 0]

    def test_a_zero_token_interrupted_call_still_leaves_a_flagged_ledger_row(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        summary = meter.record_usage(usage(agent, interrupted=True))
        assert summary.agent_spend.cost_usd == 0.0
        (row,) = seeded.ledger_rows(agent)
        assert (row["interrupted"], row["input_tokens"], row["output_tokens"]) == (1, 0, 0)

    def test_an_interrupted_call_on_an_unpriced_model_is_both_flagged_and_cost_unknown(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        summary = meter.record_usage(usage(agent, model_id="acme/unpriced-model-9", input_tokens=50, interrupted=True))
        (row,) = seeded.ledger_rows(agent)
        assert (row["interrupted"], row["cost_known"]) == (1, 0)
        assert summary.agent_spend.cost_known is False


class TestLedgerAndAggregation:
    def test_every_record_appends_exactly_one_fully_populated_row(self, seeded: SeededSession, meter: CostMeter) -> None:
        agent = seeded["opus"]
        meter.record_usage(
            usage(agent, input_tokens=11, cached_input_tokens=22, cache_write_tokens=33, output_tokens=44, reasoning_tokens=5)
        )
        (row,) = seeded.ledger_rows()
        assert row["agent_name"] == agent.name
        assert row["provider_route"] == "anthropic"
        assert row["model_id"] == "claude-opus-5-5"
        assert (row["input_tokens"], row["cached_input_tokens"], row["cache_write_tokens"]) == (11, 22, 33)
        assert (row["output_tokens"], row["reasoning_tokens"], row["interrupted"]) == (44, 5, 0)
        assert datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).year >= 2026

    def test_agent_spend_and_session_total_aggregate_across_calls_and_agents(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        opus, gemini = seeded["opus"], seeded["gemini"]
        meter.record_usage(usage(opus, input_tokens=1_000_000))  # $4
        meter.record_usage(usage(gemini, input_tokens=1_000_000))  # $3
        summary = meter.record_usage(usage(opus, output_tokens=100_000, input_tokens=500_000))  # $2 + $2

        assert summary.agent_name == opus.name
        assert summary.agent_spend.cost_usd == pytest.approx(8.0)
        assert summary.agent_spend.input_tokens == 1_500_000
        assert summary.agent_spend.output_tokens == 100_000
        assert summary.session_total_usd == pytest.approx(11.0)
        assert len(seeded.ledger_rows()) == 3

    def test_totals_survive_a_restart_because_they_come_from_the_ledger_not_memory(
        self, seeded: SeededSession
    ) -> None:
        first = CostMeter(seeded.db)
        first.record_usage(usage(seeded["opus"], input_tokens=1_000_000))
        reborn = CostMeter(seeded.db)  # server restart / resume
        summary = reborn.record_usage(usage(seeded["opus"], input_tokens=1_000_000))
        assert summary.agent_spend.cost_usd == pytest.approx(8.0)
        assert summary.session_total_usd == pytest.approx(8.0)

    def test_concurrent_recording_loses_no_updates(self, seeded: SeededSession, meter: CostMeter) -> None:
        agent = seeded["gpt-6-1"]
        threads, per_thread = 8, 25

        def hammer(_worker: int) -> None:
            for _ in range(per_thread):
                meter.record_usage(usage(agent, input_tokens=1_000, reported_cost_usd=0.25))

        with ThreadPoolExecutor(max_workers=threads) as pool:
            list(pool.map(hammer, range(threads)))

        assert len(seeded.ledger_rows(agent)) == threads * per_thread
        final = meter.record_usage(usage(agent, input_tokens=1, reported_cost_usd=0.0))
        assert final.agent_spend.input_tokens == threads * per_thread * 1_000 + 1
        assert final.session_total_usd == pytest.approx(threads * per_thread * 0.25)


# --------------------------------------------------------------------------------------------------
# spend milestones
# --------------------------------------------------------------------------------------------------
MILESTONE_CASES = [
    (0.0, 5.0, 0, None),
    (4.99, 5.0, 0, None),
    (4.99999, 5.0, 0, None),
    (5.0, 5.0, 0, 1),  # exactly on the line counts as crossed
    (5.01, 5.0, 0, 1),  # $4.99 -> $5.01
    (9.99, 5.0, 1, None),  # $5.01 -> $9.99: nothing new
    (10.0, 5.0, 1, 2),
    (15.20, 5.0, 1, 3),  # $9.99 -> $15.20: jumps cleanly to milestone 3 ($15.00)
    (15.20, 5.0, 3, None),
    (19.99, 5.0, 3, None),  # no double fire below $20
    (20.0, 5.0, 3, 4),
    (100.0, 5.0, 0, 20),  # first call after a long outage: one jump, not twenty events
    (7.0, 5.0, 3, None),  # last_milestone ahead of the total (step changed / totals reset): never regress
    (4.999999999999, 5.0, 0, 1),  # float drift from summing many small costs still reads as $5.00
    (1.3, 0.5, 0, 2),
    (1.3, 0.5, 2, None),
    (1.5, 0.5, 2, 3),
    (0.01, 0.01, 0, 1),
]


class TestSpendMilestones:
    @pytest.mark.parametrize(("total", "step", "last", "expected"), MILESTONE_CASES)
    def test_module_function(self, total: float, step: float, last: int, expected: int | None) -> None:
        assert check_spend_milestone(total, step, last) == expected

    @pytest.mark.parametrize(("total", "step", "last", "expected"), MILESTONE_CASES)
    def test_cost_meter_exposes_the_same_function_as_a_static_method(
        self, total: float, step: float, last: int, expected: int | None
    ) -> None:
        assert CostMeter.check_spend_milestone(total, step, last) == expected

    def test_the_static_method_is_the_module_level_function(self) -> None:
        assert meter_module.check_spend_milestone is check_spend_milestone

    @pytest.mark.parametrize("bad_step", [0.0, -5.0])
    def test_a_non_positive_step_is_a_configuration_error(self, bad_step: float) -> None:
        with pytest.raises(ValueError):
            check_spend_milestone(10.0, bad_step, 0)

    def test_the_documented_sequence_emits_each_milestone_exactly_once(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        steps = [
            (4.99, None, 0),  # $4.99
            (0.02, 5.0, 1),  # $5.01  -> milestone 1 ($5.00)
            (4.98, None, 1),  # $9.99
            (5.21, 15.0, 3),  # $15.20 -> jumps to milestone 3 ($15.00); $10 is never announced separately
            (3.00, None, 3),  # $18.20
            (1.90, 20.0, 4),  # $20.10 -> milestone 4 ($20.00)
        ]
        for cost, announced, persisted in steps:
            summary = meter.record_usage(usage(agent, input_tokens=1, reported_cost_usd=cost))
            assert summary.new_milestone_usd == announced, f"after adding ${cost}"
            assert seeded.last_alerted_milestone() == persisted

    def test_a_restarted_server_does_not_re_announce_a_milestone_it_already_sent(self, seeded: SeededSession) -> None:
        agent = seeded["gpt-6-1"]
        CostMeter(seeded.db).record_usage(usage(agent, input_tokens=1, reported_cost_usd=15.2))
        assert seeded.last_alerted_milestone() == 3

        reborn = CostMeter(seeded.db)
        assert reborn.record_usage(usage(agent, input_tokens=1, reported_cost_usd=0.1)).new_milestone_usd is None
        assert reborn.record_usage(usage(agent, input_tokens=1, reported_cost_usd=4.8)).new_milestone_usd == 20.0

    def test_the_step_comes_from_session_meta_and_the_announced_amount_is_milestone_times_step(
        self, tmp_db: Database
    ) -> None:
        seeded = seed_session(tmp_db, spend_alert_step_usd=2.0)
        meter = CostMeter(seeded.db)
        summary = meter.record_usage(usage(seeded["gpt-6-1"], input_tokens=1, reported_cost_usd=4.5))
        assert summary.new_milestone_usd == 4.0  # milestone 2 x $2.00 step
        assert seeded.last_alerted_milestone() == 2

    def test_milestones_are_session_wide_not_per_agent(self, seeded: SeededSession, meter: CostMeter) -> None:
        a = meter.record_usage(usage(seeded["gpt-6-1"], input_tokens=1, reported_cost_usd=3.0))
        b = meter.record_usage(usage(seeded["gpt-6-2"], input_tokens=1, reported_cost_usd=3.0))
        assert a.new_milestone_usd is None
        assert b.new_milestone_usd == 5.0  # $3 + $3 = $6 crosses $5 even though neither agent did alone

    def test_concurrent_recording_announces_every_milestone_exactly_once(
        self, seeded: SeededSession, meter: CostMeter
    ) -> None:
        agent = seeded["gpt-6-1"]
        records = 40  # 40 x $0.50 = $20.00 -> milestones $5, $10, $15, $20
        barrier = threading.Barrier(8)

        def worker(_: int) -> list[float | None]:
            barrier.wait(timeout=10)
            return [
                meter.record_usage(usage(agent, input_tokens=1, reported_cost_usd=0.5)).new_milestone_usd
                for _ in range(records // 8)
            ]

        with ThreadPoolExecutor(max_workers=8) as pool:
            announced = [m for chunk in pool.map(worker, range(8)) for m in chunk if m is not None]

        assert sorted(announced) == [5.0, 10.0, 15.0, 20.0]
        assert seeded.last_alerted_milestone() == 4


# ==================================================================================================
# ModelProxy
# ==================================================================================================
def anthropic_record(agent: SeededAgent, **over: Any) -> UsageRecord:
    fields: dict[str, Any] = {
        "agent_name": agent.name,
        "provider_route": "anthropic",
        "model_id": agent.model_id,
        "input_tokens": 1_200,
        "cached_input_tokens": 4_500,
        "cache_write_tokens": 300,
        "output_tokens": 42,
        "reasoning_tokens": 0,
        "reported_cost_usd": None,
        "interrupted": False,
    }
    fields.update(over)
    return UsageRecord(**fields)


def chat_record(agent: SeededAgent, **over: Any) -> UsageRecord:
    fields: dict[str, Any] = {
        "agent_name": agent.name,
        "provider_route": agent.provider_route,
        "model_id": agent.model_id,
        "input_tokens": 500,  # prompt 2000 - cached 1500
        "cached_input_tokens": 1_500,
        "cache_write_tokens": 0,
        "output_tokens": 300,
        "reasoning_tokens": 120,
        "reported_cost_usd": None,
        "interrupted": False,
    }
    fields.update(over)
    return UsageRecord(**fields)


def leaked(blob: str | bytes, seeded: SeededSession) -> list[str]:
    """Every secret (real key, agent token, ``/proxy/<token>/`` segment) present in ``blob``."""
    text = blob.decode("utf-8", "replace") if isinstance(blob, bytes) else blob
    needles = [*REAL_KEYS.values()]
    for agent in seeded.agents.values():
        needles += [agent.token, f"/proxy/{agent.token}/"]
    return [n for n in needles if n in text]


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def stack(seeded: SeededSession, upstream: Upstream) -> ProxyStack:
    return build_proxy_stack(seeded, upstream)


def anthropic_ok(_req: Any) -> httpx.Response:
    return sse_response(anthropic_stream())


def chat_ok(_req: Any) -> httpx.Response:
    return sse_response(chat_stream())


# --------------------------------------------------------------------------------------------------
# Anthropic route
# --------------------------------------------------------------------------------------------------
class TestAnthropicRoute:
    async def test_post_is_forwarded_to_the_exact_upstream_url_keeping_the_beta_query(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        upstream.responder = anthropic_ok
        response = await stack.post(seeded["opus"])

        assert response.status_code == 200
        sent = upstream.only
        assert sent.method == "POST"
        assert str(sent.url) == "https://api.anthropic.com/v1/messages?beta=true"
        assert sent.url.host == "api.anthropic.com"
        assert sent.headers["host"] == "api.anthropic.com", "the agent's Host header must not be forwarded"

    @pytest.mark.parametrize("query", ["", "beta=true", "beta=true&foo=bar%20baz&x=1", "x=%E2%9C%93"])
    async def test_the_query_string_is_forwarded_byte_for_byte(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, query: str
    ) -> None:
        upstream.responder = anthropic_ok
        await stack.post(seeded["opus"], query=query)
        assert upstream.only.url.query.decode() == query

    async def test_the_placeholder_x_api_key_is_replaced_by_the_real_key_and_version_headers_survive(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        beta = "interleaved-thinking-2025-05-14,fine-grained-tool-streaming-2025-05-14,context-1m-2025-08-07"
        upstream.responder = anthropic_ok
        await stack.post(agent, headers={"anthropic-beta": beta, "anthropic-version": "2023-06-01"})

        sent = upstream.only
        assert sent.headers.get_list("x-api-key") == [REAL_ANTHROPIC_KEY]
        assert sent.headers["anthropic-version"] == "2023-06-01"
        assert sent.headers["anthropic-beta"] == beta
        assert sent.headers["content-type"].startswith("application/json")

    async def test_absent_optional_headers_are_not_invented(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        upstream.responder = anthropic_ok
        async with stack.http() as client:
            await client.post(
                f"/proxy/{agent.token}/v1/messages",
                content=json.dumps(chat_body(agent)).encode(),
                headers={"content-type": "application/json", "x-api-key": agent.token, "anthropic-version": "2023-06-01"},
            )
        assert "anthropic-beta" not in upstream.only.headers
        assert upstream.only.url.query == b""

    async def test_the_agent_token_and_any_authorization_header_never_leave_the_server(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        upstream.responder = anthropic_ok
        await stack.post(agent, headers={"authorization": f"Bearer {agent.token}", "cookie": f"t={agent.token}"})

        sent = upstream.only
        for other in seeded.agents.values():
            assert other.token.encode() not in sent.everything()
        assert "authorization" not in sent.headers

    async def test_x_api_key_header_is_not_the_credential_the_path_token_is(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        """An agent presenting another agent's token in the header still runs as the *path* agent."""
        opus, gemini = seeded["opus"], seeded["gemini"]
        upstream.responder = anthropic_ok
        response = await stack.post(opus, headers={"x-api-key": gemini.token})
        assert response.status_code == 200
        assert upstream.only.headers.get_list("x-api-key") == [REAL_ANTHROPIC_KEY]
        assert gemini.token.encode() not in upstream.only.everything()

    async def test_the_json_body_is_forwarded_unchanged_in_open_mode_and_content_length_matches(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        body = chat_body(
            agent,
            system=[{"type": "text", "text": "Ünïcode ✓ 🌍", "cache_control": {"type": "ephemeral"}}],
            tools=[{"name": "bash", "description": "d", "input_schema": {"type": "object"}}],
            thinking={"type": "enabled", "budget_tokens": 2048},
            metadata={"user_id": "u-1"},
        )
        upstream.responder = anthropic_ok
        await stack.post(agent, body)

        assert upstream.only.json == body
        assert int(upstream.only.headers["content-length"]) == len(upstream.only.body)

    async def test_anthropic_never_gains_stream_options(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        upstream.responder = anthropic_ok
        await stack.post(seeded["opus"])
        assert "stream_options" not in upstream.only.json

    async def test_no_x_session_id_and_no_bearer_auth_is_added_on_the_anthropic_route(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        upstream.responder = anthropic_ok
        await stack.post(seeded["opus"])
        assert "x-session-id" not in upstream.only.headers
        assert "authorization" not in upstream.only.headers

    async def test_full_sse_stream_is_relayed_verbatim_and_usage_is_extracted(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        events = anthropic_stream()
        upstream.responder = lambda _req: sse_response(events)

        response = await stack.post(agent)

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.content == b"".join(events)
        for name in (b"message_start", b"content_block_delta", b"message_delta", b"message_stop"):
            assert b"event: " + name in response.content
        assert stack.sink.records == [anthropic_record(agent)]

    @pytest.mark.parametrize("size", [1, 2, 3, 7, 64, 10_000], ids=lambda n: f"{n}-byte-chunks")
    async def test_relay_is_byte_exact_however_the_upstream_cuts_the_stream(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, size: int
    ) -> None:
        """Chunks split inside JSON, inside ``\\n\\n`` separators and inside the 4-byte emoji."""
        agent = seeded["opus"]
        events = anthropic_stream(text="naïve 🌍🌍 café")
        upstream.responder = lambda _req: sse_response(resplit(events, size))

        response = await stack.post(agent)

        assert response.content == b"".join(events)
        assert stack.sink.records == [anthropic_record(agent)]

    async def test_output_tokens_come_from_the_final_message_delta_not_the_sum_of_snapshots(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        """``message_start`` says output_tokens=1, ``message_delta`` says 42 *cumulative*: the answer is 42."""
        agent = seeded["opus"]
        upstream.responder = lambda _req: sse_response(anthropic_stream(output_tokens=42))
        await stack.post(agent)
        assert stack.sink.records[0].output_tokens == 42

    async def test_message_delta_repeating_the_input_counts_does_not_double_them(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        upstream.responder = lambda _req: sse_response(anthropic_stream(cumulative_delta_usage=True))
        await stack.post(agent)
        assert stack.sink.records == [anthropic_record(agent)]

    async def test_a_stream_with_no_cache_activity_reports_zero_cache_tokens(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        upstream.responder = lambda _req: sse_response(anthropic_stream(cache_read=0, cache_write=0, input_tokens=77))
        await stack.post(agent)
        assert stack.sink.records == [anthropic_record(agent, input_tokens=77, cached_input_tokens=0, cache_write_tokens=0)]

    async def test_a_non_streaming_json_response_is_metered_once_and_returned_untouched(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        payload = {
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 12,
                "cache_creation_input_tokens": 3,
                "cache_read_input_tokens": 45,
                "output_tokens": 6,
            },
        }
        upstream.responder = lambda _req: httpx.Response(200, json=payload, headers={"request-id": "req_abc"})

        response = await stack.post(agent, chat_body(agent, stream=False))

        assert response.status_code == 200
        assert response.json() == payload
        assert response.headers["request-id"] == "req_abc"
        assert stack.sink.records == [
            anthropic_record(agent, input_tokens=12, cached_input_tokens=45, cache_write_tokens=3, output_tokens=6)
        ]

    async def test_first_events_arrive_before_the_upstream_has_finished(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        """Streaming, not buffering: the upstream stalls forever after ``content_block_delta``; the only way
        the client can see that frame is if it was forwarded as it arrived."""
        agent = seeded["opus"]
        events = anthropic_stream()[:4]
        upstream.responder = lambda _req: sse_response(events, then_stall=True)

        result = await stack.abortable_post(agent, disconnect_when=lambda body: b"content_block_delta" in body)

        assert result.status == 200
        assert b"event: content_block_delta" in result.body
        assert b"message_stop" not in result.body


# --------------------------------------------------------------------------------------------------
# Gemini route
# --------------------------------------------------------------------------------------------------
class TestGeminiRoute:
    async def test_post_is_forwarded_to_the_openai_compatible_endpoint_with_a_bearer_key(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        upstream.responder = chat_ok
        response = await stack.post(agent)

        assert response.status_code == 200
        sent = upstream.only
        assert str(sent.url) == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert sent.headers.get_list("authorization") == [f"Bearer {REAL_GEMINI_KEY}"]
        assert sent.headers["host"] == "generativelanguage.googleapis.com"
        assert "x-api-key" not in sent.headers
        assert "x-session-id" not in sent.headers, "x-session-id is OpenRouter-only"

    async def test_an_authorization_header_sent_by_the_agent_is_replaced_not_forwarded(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        upstream.responder = chat_ok
        await stack.post(agent, headers={"authorization": "Bearer attacker-supplied", "x-goog-api-key": "attacker"})

        sent = upstream.only
        assert sent.headers.get_list("authorization") == [f"Bearer {REAL_GEMINI_KEY}"]
        assert "x-goog-api-key" not in sent.headers
        assert b"attacker" not in sent.everything()
        assert agent.token.encode() not in sent.everything()

    async def test_stream_is_relayed_verbatim_and_usage_with_cached_and_reasoning_tokens_is_parsed(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        events = chat_stream(prompt_tokens=2000, completion_tokens=300, cached_tokens=1500, reasoning_tokens=120)
        upstream.responder = lambda _req: sse_response(events)

        response = await stack.post(agent)

        assert response.content == b"".join(events)
        assert response.content.endswith(b"data: [DONE]\n\n")
        assert stack.sink.records == [chat_record(agent)]

    @pytest.mark.parametrize("size", [1, 5, 13, 10_000], ids=lambda n: f"{n}-byte-chunks")
    async def test_relay_and_usage_survive_arbitrary_chunking(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, size: int
    ) -> None:
        agent = seeded["gemini"]
        events = chat_stream(text_parts=("Grüße ", "🌍 done"))
        upstream.responder = lambda _req: sse_response(resplit(events, size))

        response = await stack.post(agent)

        assert response.content == b"".join(events)
        assert stack.sink.records == [chat_record(agent)]

    async def test_crlf_framed_events_are_relayed_untouched_and_still_metered(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        crlf = [c.replace(b"\n", b"\r\n") for c in chat_stream()]
        upstream.responder = lambda _req: sse_response(crlf)

        response = await stack.post(agent)

        assert response.content == b"".join(crlf)
        assert stack.sink.records == [chat_record(agent)]

    async def test_a_prompt_with_no_cache_details_counts_every_prompt_token_as_uncached(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        upstream.responder = lambda _req: sse_response(
            chat_stream(prompt_tokens=900, completion_tokens=100, cached_tokens=None, reasoning_tokens=None)
        )
        await stack.post(agent)
        assert stack.sink.records == [
            chat_record(agent, input_tokens=900, cached_input_tokens=0, output_tokens=100, reasoning_tokens=0)
        ]

    async def test_cached_tokens_exceeding_the_prompt_never_produce_negative_uncached_input(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        upstream.responder = lambda _req: sse_response(
            chat_stream(prompt_tokens=100, completion_tokens=10, cached_tokens=150, reasoning_tokens=0)
        )
        await stack.post(agent)
        record = stack.sink.records[0]
        assert record.input_tokens == 0
        assert record.cached_input_tokens == 150

    async def test_usage_riding_on_a_content_chunk_instead_of_a_trailing_empty_choices_chunk_is_found(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        events = [
            sse_event(None, {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "hi"}}]}),
            sse_event(
                None,
                {
                    "choices": [{"index": 0, "delta": {"content": "!"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 7, "total_tokens": 47},
                },
            ),
            b"data: [DONE]\n\n",
        ]
        upstream.responder = lambda _req: sse_response(events)
        await stack.post(agent)
        assert stack.sink.records == [
            chat_record(agent, input_tokens=40, cached_input_tokens=0, output_tokens=7, reasoning_tokens=0)
        ]

    async def test_usage_repeated_on_every_chunk_is_not_summed(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        events = [
            sse_event(None, {"choices": [{"delta": {"content": "a"}}], "usage": {"prompt_tokens": 100, "completion_tokens": 5}}),
            sse_event(None, {"choices": [{"delta": {"content": "b"}}], "usage": {"prompt_tokens": 100, "completion_tokens": 9}}),
            sse_event(None, {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 12}}),
            b"data: [DONE]\n\n",
        ]
        upstream.responder = lambda _req: sse_response(events)
        await stack.post(agent)
        record = stack.sink.records[0]
        assert (record.input_tokens, record.output_tokens) == (100, 12)

    async def test_reported_cost_is_not_trusted_on_the_gemini_route(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        upstream.responder = lambda _req: sse_response(chat_stream(cost=0.0001))
        await stack.post(agent)
        assert stack.sink.records[0].reported_cost_usd is None

    async def test_non_streaming_json_response_is_metered_once(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        payload = {
            "id": "c1",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 2000,
                "completion_tokens": 300,
                "prompt_tokens_details": {"cached_tokens": 1500},
                "completion_tokens_details": {"reasoning_tokens": 120},
            },
        }
        upstream.responder = lambda _req: httpx.Response(200, json=payload)
        response = await stack.post(agent, chat_body(agent, stream=False))
        assert response.json() == payload
        assert stack.sink.records == [chat_record(agent)]

    async def test_stream_options_include_usage_is_forced_on_for_streaming_requests(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        upstream.responder = chat_ok

        await stack.post(agent, chat_body(agent, stream=True))  # agent omitted stream_options entirely
        await stack.post(agent, chat_body(agent, stream=True, stream_options={"include_usage": False, "x": 1}))

        first, second = (r.json for r in upstream.requests)
        assert first["stream_options"] == {"include_usage": True}
        assert second["stream_options"] == {"include_usage": True, "x": 1}, "an agent cannot opt out of metering"
        for req in upstream.requests:
            assert int(req.headers["content-length"]) == len(req.body), "rewritten body, fresh Content-Length"

    async def test_non_streaming_requests_do_not_gain_stream_options(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        """OpenAI-format APIs reject ``stream_options`` when ``stream`` is false."""
        agent = seeded["gemini"]
        upstream.responder = lambda _req: httpx.Response(200, json={"usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        await stack.post(agent, chat_body(agent, stream=False))
        await stack.post(agent, {k: v for k, v in chat_body(agent).items() if k != "stream"})
        assert all("stream_options" not in r.json for r in upstream.requests)

    async def test_everything_else_in_the_chat_body_is_forwarded_unchanged(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        body = chat_body(
            agent,
            messages=[{"role": "user", "content": "Ünïcode ✓ 🌍"}],
            tools=[{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}],
            reasoning_effort="high",
            temperature=0.25,
        )
        upstream.responder = chat_ok
        await stack.post(agent, body)
        forwarded = upstream.only.json
        forwarded.pop("stream_options")
        assert forwarded == body


# --------------------------------------------------------------------------------------------------
# OpenRouter route
# --------------------------------------------------------------------------------------------------
def openrouter_usage_stream(**over: Any) -> list[bytes]:
    fields: dict[str, Any] = {
        "model": "openai/gpt-6.1-sol",
        "prompt_tokens": 1_000,
        "completion_tokens": 250,
        "cached_tokens": 800,
        "cache_write_tokens": 100,
        "reasoning_tokens": 50,
        "cost": 0.0123,
        "comment_lines": True,
    }
    fields.update(over)
    return chat_stream(**fields)


class TestOpenRouterRoute:
    async def test_post_is_forwarded_with_bearer_key_and_the_agents_own_session_id(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream())

        response = await stack.post(agent)

        assert response.status_code == 200
        sent = upstream.only
        assert str(sent.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert sent.headers.get_list("authorization") == [f"Bearer {REAL_OPENROUTER_KEY}"]
        assert sent.headers.get_list("x-session-id") == [agent.openrouter_session_uuid]
        assert sent.headers["host"] == "openrouter.ai"
        assert "x-api-key" not in sent.headers

    async def test_each_openrouter_agent_keeps_its_own_session_id_so_routes_stay_cached_per_agent(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        sol61, sol62 = seeded["gpt-6-1"], seeded["gpt-6-2"]
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream())
        await stack.post(sol61)
        await stack.post(sol62)
        await stack.post(sol61)

        ids = [r.headers["x-session-id"] for r in upstream.requests]
        assert ids == [sol61.openrouter_session_uuid, sol62.openrouter_session_uuid, sol61.openrouter_session_uuid]
        assert sol61.openrouter_session_uuid != sol62.openrouter_session_uuid

    async def test_an_agent_cannot_spoof_the_session_id_header(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-2"]
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream(model="openai/gpt-6.2-sol"))
        await stack.post(agent, headers={"x-session-id": seeded["gpt-6-1"].openrouter_session_uuid, "X-Session-Id": "evil"})
        assert upstream.only.headers.get_list("x-session-id") == [agent.openrouter_session_uuid]

    async def test_usage_cost_cached_write_and_reasoning_are_extracted_and_comments_pass_through(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        events = openrouter_usage_stream()
        upstream.responder = lambda _req: sse_response(events)

        response = await stack.post(agent)

        assert response.content == b"".join(events)
        assert b": OPENROUTER PROCESSING\n\n" in response.content, "keep-alive comments are relayed, not eaten"
        assert stack.sink.records == [
            chat_record(
                agent,
                input_tokens=100,  # 1000 prompt - 800 cached - 100 written
                cached_input_tokens=800,
                cache_write_tokens=100,
                output_tokens=250,
                reasoning_tokens=50,
                reported_cost_usd=0.0123,
            )
        ]

    @pytest.mark.parametrize("size", [1, 4, 11], ids=lambda n: f"{n}-byte-chunks")
    async def test_comment_lines_and_usage_survive_arbitrary_chunking(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, size: int
    ) -> None:
        agent = seeded["gpt-6-1"]
        events = openrouter_usage_stream()
        upstream.responder = lambda _req: sse_response(resplit(events, size))
        response = await stack.post(agent)
        assert response.content == b"".join(events)
        assert stack.sink.records[0].reported_cost_usd == 0.0123

    async def test_a_reported_cost_of_zero_is_preserved_as_zero_not_none(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream(cost=0))
        await stack.post(agent)
        assert stack.sink.records[0].reported_cost_usd == 0.0
        assert stack.sink.records[0].reported_cost_usd is not None

    async def test_usage_without_a_cost_field_leaves_reported_cost_unset(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream(cost=None))
        await stack.post(agent)
        assert stack.sink.records[0].reported_cost_usd is None

    async def test_openrouter_body_is_forwarded_unchanged_apart_from_include_usage(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        body = chat_body(agent, reasoning={"effort": "high"}, tools=[{"type": "function", "function": {"name": "bash"}}])
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream())
        await stack.post(agent, body)
        forwarded = upstream.only.json
        assert forwarded.pop("stream_options") == {"include_usage": True}
        assert forwarded == body

    async def test_end_to_end_with_the_real_cost_meter_the_reported_cost_lands_in_the_ledger(
        self, seeded: SeededSession, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        meter = CostMeter(seeded.db)
        stack = build_proxy_stack(seeded, upstream, sink=meter)
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream(cost=0.0123))

        await stack.post(agent)

        (row,) = seeded.ledger_rows(agent)
        assert row["cost_usd"] == pytest.approx(0.0123)
        assert (row["input_tokens"], row["cached_input_tokens"], row["cache_write_tokens"]) == (100, 800, 100)
        assert (row["output_tokens"], row["reasoning_tokens"], row["interrupted"]) == (250, 50, 0)


# --------------------------------------------------------------------------------------------------
# end-to-end metering through the real CostMeter for the other two routes
# --------------------------------------------------------------------------------------------------
class TestEndToEndMetering:
    async def test_an_anthropic_call_is_priced_from_its_four_token_buckets(
        self, seeded: SeededSession, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        stack = build_proxy_stack(seeded, upstream, sink=CostMeter(seeded.db))
        upstream.responder = anthropic_ok
        await stack.post(agent)
        (row,) = seeded.ledger_rows(agent)
        assert row["cost_usd"] == pytest.approx(1_200 * 4e-6 + 4_500 * 0.2e-6 + 300 * 5e-6 + 42 * 20e-6)
        assert row["cost_known"] == 1

    async def test_a_gemini_call_is_priced_with_the_uncached_remainder_not_the_whole_prompt(
        self, seeded: SeededSession, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        stack = build_proxy_stack(seeded, upstream, sink=CostMeter(seeded.db))
        upstream.responder = chat_ok
        await stack.post(agent)
        (row,) = seeded.ledger_rows(agent)
        # prompt 2000 = 500 uncached + 1500 cached; completion 300 (reasoning 120 is inside it)
        assert row["cost_usd"] == pytest.approx(500 * 3e-6 + 1_500 * 0.15e-6 + 300 * 15e-6)

    async def test_an_openrouter_call_priced_from_the_table_when_the_provider_sends_no_cost(
        self, seeded: SeededSession, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        stack = build_proxy_stack(seeded, upstream, sink=CostMeter(seeded.db))
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream(cost=None))
        await stack.post(agent)
        (row,) = seeded.ledger_rows(agent)
        assert row["cost_usd"] == pytest.approx(100 * 2e-6 + 800 * 0.1e-6 + 100 * 2.5e-6 + 250 * 10e-6)


# --------------------------------------------------------------------------------------------------
# compression and framing headers
# --------------------------------------------------------------------------------------------------
class TestTransportHygiene:
    async def test_a_gzip_encoded_upstream_stream_is_decoded_metered_and_no_longer_claims_to_be_gzip(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        events = anthropic_stream()
        compressed = gzip.compress(b"".join(events))
        upstream.responder = lambda _req: httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
            stream=httpx.ByteStream(compressed),
        )

        response = await stack.post(agent)  # raises httpx.DecodingError if gzip is advertised over plain bytes

        assert response.status_code == 200
        assert "content-encoding" not in response.headers
        assert response.content == b"".join(events)
        assert stack.sink.records == [anthropic_record(agent)]

    async def test_only_content_encodings_the_proxy_can_decode_are_requested_upstream(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        upstream.responder = anthropic_ok
        await stack.post(seeded["opus"], headers={"accept-encoding": "gzip, deflate, br, zstd"})
        encodings = upstream.only.headers.get("accept-encoding", "identity")
        assert "br" not in encodings and "zstd" not in encodings

    async def test_hop_by_hop_and_stale_framing_headers_are_not_copied_in_either_direction(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        upstream.responder = lambda _req: httpx.Response(
            200,
            headers={"content-type": "application/json", "connection": "close", "keep-alive": "timeout=5", "transfer-encoding": "chunked"},
            json={"usage": {"input_tokens": 1, "output_tokens": 1}},
        )
        agent = seeded["opus"]
        response = await stack.post(agent, chat_body(agent, stream=False), headers={"connection": "keep-alive", "te": "trailers"})

        sent = upstream.only
        assert "te" not in sent.headers
        assert "proxy-authorization" not in sent.headers
        assert "keep-alive" not in response.headers
        assert response.status_code == 200


# --------------------------------------------------------------------------------------------------
# the gate, seen through HTTP
# --------------------------------------------------------------------------------------------------
class TestGateThroughHttp:
    async def test_unknown_token_is_401_with_a_json_error_and_nothing_reaches_the_provider(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        response = await stack.post(agent, token="bhtok-not-a-real-token")
        assert response.status_code == 401
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"]["message"]
        assert "bhtok-not-a-real-token" not in response.text
        assert upstream.requests == []

    @pytest.mark.parametrize(
        ("alias", "subpath"),
        [
            ("opus", "/v1/complete"),
            ("opus", "/chat/completions"),
            ("opus", "/v1/models"),
            ("gemini", "/v1/messages"),
            ("gemini", "/v1/chat/completions"),
            ("gpt-6-1", "/v1/messages"),
            ("gpt-6-2", "/models"),
        ],
    )
    async def test_wrong_inference_path_is_403(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, alias: str, subpath: str
    ) -> None:
        response = await stack.post(seeded[alias], subpath=subpath)
        assert response.status_code == 403
        assert upstream.requests == []
        assert stack.gate.inflight_count(seeded[alias].name) == 0

    @pytest.mark.parametrize(
        "subpath",
        ["/v1/messages/../models", "/v1/messages/%2e%2e/models", "/v1/messages/..%2fmodels", "/v1/messages/", "/v1/messages/."],
    )
    async def test_path_traversal_and_lookalike_paths_reach_the_gate_unnormalised_and_are_refused(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, subpath: str
    ) -> None:
        """Driven through raw ASGI because ``httpx`` itself would collapse ``..`` before sending."""
        result = await stack.abortable_post(seeded["opus"], subpath=subpath)
        assert result.status == 403
        assert upstream.requests == []

    @pytest.mark.parametrize("alias", ["opus", "gemini", "gpt-6-1", "gpt-6-2"])
    async def test_wrong_missing_or_suffixed_model_is_403(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, alias: str
    ) -> None:
        agent = seeded[alias]
        for bad in (agent.model_id + ":online", "gpt-4o", None):
            body = chat_body(agent)
            if bad is None:
                del body["model"]
            else:
                body["model"] = bad
            response = await stack.post(agent, body)
            assert response.status_code == 403, bad
        assert upstream.requests == []

    @pytest.mark.parametrize("fallbacks", [[], ["anthropic/claude-opus-5.5"]], ids=["empty", "one-element"])
    async def test_openrouter_models_fallback_array_is_403_even_with_the_pinned_model_and_empty_list(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, fallbacks: list[str]
    ) -> None:
        agent = seeded["gpt-6-1"]
        body = chat_body(agent, models=fallbacks)
        assert body["model"] == "openai/gpt-6.1-sol"
        response = await stack.post(agent, body)
        assert response.status_code == 403
        assert upstream.requests == []

    @pytest.mark.parametrize("state", ["idle", "wake_in_flight", "paused", "failed"])
    async def test_a_call_from_an_agent_that_is_not_working_is_403_whatever_it_claims(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, state: str
    ) -> None:
        agent = seeded["gemini"]
        seeded.set_state(agent, state)
        response = await stack.post(
            agent, chat_body(agent, state="working"), headers={"x-agent-state": "working", "x-board-state": "working"}
        )
        assert response.status_code == 403
        assert upstream.requests == []
        assert stack.gate.inflight_count(agent.name) == 0

    async def test_a_second_concurrent_call_is_409_then_the_next_one_succeeds_once_the_first_completes(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        first_arrived = asyncio.Event()
        let_first_finish = asyncio.Event()

        async def responder(_req: Any) -> httpx.Response:
            if len(upstream.requests) == 1:
                first_arrived.set()
                await let_first_finish.wait()
            return sse_response(anthropic_stream())

        upstream.responder = responder
        first = asyncio.create_task(stack.post(agent))
        await asyncio.wait_for(first_arrived.wait(), timeout=5)
        assert stack.gate.inflight_count(agent.name) == 1

        second = await stack.post(agent)

        assert second.status_code == 409
        assert second.json()["error"]["message"]
        assert len(upstream.requests) == 1, "the conflicting call must never reach the provider"
        assert stack.gate.inflight_count(agent.name) == 1

        let_first_finish.set()
        assert (await asyncio.wait_for(first, timeout=5)).status_code == 200
        assert stack.gate.inflight_count(agent.name) == 0
        assert (await stack.post(agent)).status_code == 200
        assert len(stack.sink.records) == 2

    async def test_two_different_agents_are_in_flight_at_the_same_time(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        both_arrived = asyncio.Event()

        async def responder(req: CapturedRequest) -> httpx.Response:
            if len(upstream.requests) == 2:
                both_arrived.set()
            await asyncio.wait_for(both_arrived.wait(), timeout=5)  # deadlocks if the proxy serialises agents
            return sse_response(anthropic_stream() if req.url.host == "api.anthropic.com" else chat_stream())

        upstream.responder = responder
        opus, gemini = seeded["opus"], seeded["gemini"]
        first, second = await asyncio.gather(stack.post(opus), stack.post(gemini))

        assert (first.status_code, second.status_code) == (200, 200)
        assert {r.url.host for r in upstream.requests} == {"api.anthropic.com", "generativelanguage.googleapis.com"}
        assert stack.gate.inflight_count(opus.name) == stack.gate.inflight_count(gemini.name) == 0

    async def test_the_slot_is_released_after_every_normal_completion(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-2"]
        upstream.responder = lambda _req: sse_response(openrouter_usage_stream(model="openai/gpt-6.2-sol"))
        for _ in range(3):
            assert (await stack.post(agent)).status_code == 200
            assert stack.gate.inflight_count(agent.name) == 0
        assert len(stack.sink.records) == 3, "exactly one usage record per call"


# --------------------------------------------------------------------------------------------------
# upstream failures
# --------------------------------------------------------------------------------------------------
def poisoned_text(agent: SeededAgent) -> str:
    return f"leaked key {REAL_KEYS[agent.key_env]} while serving /proxy/{agent.token}/{agent.inference_path.lstrip('/')} for {agent.token}"


class TestUpstreamFailures:
    @pytest.mark.parametrize("alias", ["opus", "gemini", "gpt-6-1"])
    async def test_upstream_500_keeps_status_and_error_type_but_scrubs_secrets_and_releases_the_slot(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, alias: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        agent = seeded[alias]
        error = {"type": "error", "error": {"type": "api_error", "message": poisoned_text(agent)}}
        upstream.responder = lambda _req: httpx.Response(500, json=error)

        response = await stack.post(agent)

        assert response.status_code == 500
        assert response.json()["error"]["type"] == "api_error"
        assert leaked(response.text, seeded) == []
        assert "[REDACTED]" in response.text
        assert stack.gate.inflight_count(agent.name) == 0
        assert stack.sink.records == [], "a call the provider rejected consumed nothing"
        assert leaked(all_log_text(caplog.records), seeded) == []

    async def test_upstream_429_passes_status_retry_after_and_body_through_for_freehands_retry_logic(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        body = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
        upstream.responder = lambda _req: httpx.Response(
            429, json=body, headers={"retry-after": "17", "anthropic-ratelimit-requests-remaining": "0"}
        )

        response = await stack.post(agent)

        assert response.status_code == 429
        assert response.json() == body
        assert response.headers["retry-after"] == "17"
        assert stack.gate.inflight_count(agent.name) == 0
        assert stack.sink.records == []

    async def test_upstream_400_json_error_is_relayed_verbatim_when_it_contains_no_secrets(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        body = {"error": {"code": 400, "message": "Invalid JSON payload", "status": "INVALID_ARGUMENT"}}
        upstream.responder = lambda _req: httpx.Response(400, json=body)
        response = await stack.post(agent)
        assert (response.status_code, response.json()) == (400, body)

    @pytest.mark.parametrize(
        ("exc_type", "status"),
        [
            (httpx.ConnectTimeout, 504),
            (httpx.ReadTimeout, 504),
            (httpx.WriteTimeout, 504),
            (httpx.PoolTimeout, 504),
            (httpx.ConnectError, 502),
            (httpx.RemoteProtocolError, 502),
            (httpx.ReadError, 502),
        ],
    )
    @pytest.mark.parametrize("alias", ["opus", "gemini", "gpt-6-1"])
    async def test_transport_failures_become_502_or_504_json_errors_without_secrets_and_free_the_slot(
        self,
        seeded: SeededSession,
        stack: ProxyStack,
        upstream: Upstream,
        caplog: pytest.LogCaptureFixture,
        alias: str,
        exc_type: type[httpx.TransportError],
        status: int,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        agent = seeded[alias]

        def boom(_req: Any) -> httpx.Response:
            raise exc_type(poisoned_text(agent))

        upstream.responder = boom
        response = await stack.post(agent)

        assert response.status_code == status
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"]["message"]
        assert leaked(response.text, seeded) == []
        assert leaked(repr(dict(response.headers)), seeded) == []
        assert stack.gate.inflight_count(agent.name) == 0
        assert stack.sink.records == []
        assert leaked(all_log_text(caplog.records), seeded) == []

    async def test_after_an_upstream_failure_the_very_next_call_is_allowed_again(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        outcomes = [httpx.Response(500, json={"error": {"message": "x"}}), None]

        def responder(_req: Any) -> httpx.Response:
            outcome = outcomes.pop(0)
            if outcome is None:
                return sse_response(anthropic_stream())
            return outcome

        upstream.responder = responder
        assert (await stack.post(agent)).status_code == 500
        assert (await stack.post(agent)).status_code == 200

    async def test_an_unexpected_exception_inside_the_proxy_still_releases_the_slot_and_hides_secrets(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        agent = seeded["gemini"]

        def boom(_req: Any) -> httpx.Response:
            raise RuntimeError(poisoned_text(agent))

        upstream.responder = boom
        response = await stack.post(agent, raise_app_exceptions=False)

        assert response.status_code >= 500
        assert leaked(response.text, seeded) == []
        assert stack.gate.inflight_count(agent.name) == 0
        assert leaked(all_log_text(caplog.records), seeded) == []

    async def test_a_missing_provider_key_fails_closed_and_does_not_leak_the_slot(
        self, seeded: SeededSession, upstream: Upstream
    ) -> None:
        keys = {k: v for k, v in REAL_KEYS.items() if k != "GEMINI_API_KEY"}
        stack = build_proxy_stack(seeded, upstream, vault=StaticVault(keys))
        agent = seeded["gemini"]

        response = await stack.post(agent)

        assert response.status_code >= 500
        assert upstream.requests == [], "never call a provider without its key (and never with a blank one)"
        assert stack.gate.inflight_count(agent.name) == 0
        assert leaked(response.text, seeded) == []

    async def test_a_malformed_request_body_is_a_client_error_and_takes_no_slot(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        response = await stack.post(agent, content=b'{"model": "claude-opus-5-5", "messages": [')
        assert 400 <= response.status_code < 500
        assert upstream.requests == []
        assert stack.gate.inflight_count(agent.name) == 0


# --------------------------------------------------------------------------------------------------
# interrupted streams
# --------------------------------------------------------------------------------------------------
class TestStreamInterruption:
    async def test_client_hangup_mid_stream_releases_the_slot_records_partial_usage_and_closes_upstream(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        upstream_closed = asyncio.Event()
        upstream.responder = lambda _req: sse_response(anthropic_stream()[:4], then_stall=True, closed=upstream_closed)

        result = await stack.abortable_post(agent, disconnect_when=lambda body: b"content_block_delta" in body)

        assert result.status == 200
        assert b"message_start" in result.body
        assert b"message_stop" not in result.body
        assert stack.gate.inflight_count(agent.name) == 0
        assert stack.sink.records == [
            anthropic_record(agent, output_tokens=1, interrupted=True)  # message_start's initial usage only
        ]
        await asyncio.wait_for(upstream_closed.wait(), timeout=2)  # else the provider keeps generating (and billing)

    async def test_the_next_call_after_a_client_hangup_succeeds_immediately(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["opus"]
        calls = iter([sse_response(anthropic_stream()[:4], then_stall=True), None])

        def responder(_req: Any) -> httpx.Response:
            nxt = next(calls)
            return nxt if nxt is not None else sse_response(anthropic_stream())

        upstream.responder = responder
        await stack.abortable_post(agent, disconnect_when=lambda body: b"content_block_delta" in body)

        again = await stack.post(agent)
        assert again.status_code == 200
        assert [r.interrupted for r in stack.sink.records] == [True, False]

    async def test_chat_stream_cut_before_any_usage_chunk_still_records_one_interrupted_zero_token_row(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gemini"]
        content_only = chat_stream()[:2]
        upstream.responder = lambda _req: sse_response(content_only, then_stall=True)

        result = await stack.abortable_post(agent, disconnect_when=lambda body: b'"content":"Hel"' in body)

        assert result.status == 200
        assert stack.gate.inflight_count(agent.name) == 0
        assert stack.sink.records == [
            chat_record(agent, input_tokens=0, cached_input_tokens=0, output_tokens=0, reasoning_tokens=0, interrupted=True)
        ]

    async def test_openrouter_partial_usage_is_kept_when_the_client_leaves_after_a_usage_snapshot(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        agent = seeded["gpt-6-1"]
        snapshot = sse_event(None, {"choices": [{"delta": {"content": "x"}}], "usage": {"prompt_tokens": 900, "completion_tokens": 20, "cost": 0.004}})
        upstream.responder = lambda _req: sse_response([snapshot], then_stall=True)

        await stack.abortable_post(agent, disconnect_when=lambda body: b"completion_tokens" in body)

        (record,) = stack.sink.records
        assert record.interrupted is True
        assert (record.input_tokens, record.output_tokens, record.reported_cost_usd) == (900, 20, 0.004)
        assert stack.gate.inflight_count(agent.name) == 0

    @pytest.mark.parametrize("alias", ["opus", "gemini", "gpt-6-1"])
    async def test_upstream_dropping_mid_stream_releases_the_slot_and_records_partial_usage(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, alias: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        agent = seeded[alias]
        events = anthropic_stream()[:4] if alias == "opus" else chat_stream()[:2]
        upstream.responder = lambda _req: sse_response(events, then_raise=httpx.ReadError(poisoned_text(agent)))

        result = await stack.abortable_post(agent)

        assert stack.gate.inflight_count(agent.name) == 0
        (record,) = stack.sink.records
        assert record.interrupted is True
        if alias == "opus":
            assert (record.input_tokens, record.cached_input_tokens, record.cache_write_tokens) == (1_200, 4_500, 300)
        blob = result.body + repr(result.exception).encode()
        if result.exception is not None:
            blob += "".join(traceback.format_exception(result.exception)).encode()
        assert leaked(blob, seeded) == []
        assert leaked(all_log_text(caplog.records), seeded) == []

    async def test_a_stream_that_completes_normally_is_never_flagged_interrupted(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        upstream.responder = anthropic_ok
        await stack.post(seeded["opus"])
        assert [r.interrupted for r in stack.sink.records] == [False]


# --------------------------------------------------------------------------------------------------
# secrets never leave through logs, error bodies, relayed SSE - and transcript.json is never touched
# --------------------------------------------------------------------------------------------------
class TestSecretHygiene:
    @pytest.mark.parametrize("size", [None, 1, 3, 8, 21], ids=lambda n: "whole-events" if n is None else f"{n}-byte-chunks")
    async def test_secrets_inside_upstream_sse_frames_are_scrubbed_even_when_split_across_chunks(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream, size: int | None
    ) -> None:
        agent = seeded["opus"]
        error_event = sse_event(
            "error", {"type": "error", "error": {"type": "api_error", "message": poisoned_text(agent)}}
        )
        events = [anthropic_stream()[0], error_event]
        chunks = events if size is None else resplit(events, size)
        upstream.responder = lambda _req: sse_response(chunks)

        response = await stack.post(agent)

        assert leaked(response.content, seeded) == []
        assert b"event: error" in response.content, "the frame itself is relayed, only the secret is redacted"
        assert b"event: message_start" in response.content
        assert b"[REDACTED]" in response.content

    async def test_ordinary_text_that_merely_resembles_a_secret_prefix_is_not_swallowed_at_end_of_stream(
        self, seeded: SeededSession, stack: ProxyStack, upstream: Upstream
    ) -> None:
        """A scrubber that holds back a possible secret prefix must flush it when the stream ends."""
        agent = seeded["opus"]
        tail = b"data: " + REAL_ANTHROPIC_KEY[:11].encode()  # proper prefix of the key, no terminator
        upstream.responder = lambda _req: sse_response([*anthropic_stream()[:2], tail])
        response = await stack.post(agent)
        assert response.content.endswith(tail)

    async def test_nothing_secret_ever_reaches_a_log_stdout_stderr_or_any_downstream_byte(
        self, seeded: SeededSession, upstream: Upstream, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
    ) -> None:
        caplog.set_level(logging.DEBUG)
        for noisy in ("httpx", "httpcore", "asyncio"):  # the *test* client logs its own proxy URLs at INFO
            caplog.set_level(logging.WARNING, logger=noisy)
        stack = build_proxy_stack(seeded, upstream)
        opus, gemini, sol = seeded["opus"], seeded["gemini"], seeded["gpt-6-1"]
        downstream: list[bytes] = []
        plan = {"name": "ok"}

        def responder(_req: Any) -> httpx.Response:
            name = plan["name"]
            if name == "ok":
                return sse_response(anthropic_stream())
            if name == "http500":
                return httpx.Response(500, json={"error": {"type": "api_error", "message": poisoned_text(gemini)}})
            if name == "connect":
                raise httpx.ConnectError(poisoned_text(sol))
            if name == "midstream":
                return sse_response(anthropic_stream()[:3], then_raise=httpx.ReadError(poisoned_text(opus)))
            if name == "stall":
                return sse_response(anthropic_stream()[:4], then_stall=True)
            raise RuntimeError(poisoned_text(gemini))

        upstream.responder = responder

        for name, agent in (("ok", opus), ("http500", gemini), ("connect", sol), ("explode", gemini)):
            plan["name"] = name
            response = await stack.post(agent, raise_app_exceptions=False)
            downstream += [response.content, repr(dict(response.headers)).encode()]
        for name in ("midstream", "stall"):
            plan["name"] = name
            aborted = await stack.abortable_post(
                opus, disconnect_when=(lambda b: b"content_block_delta" in b) if name == "stall" else None
            )
            downstream += [aborted.body, repr(aborted.exception).encode()]
        # gate refusals echo nothing back either (the unknown token and the path both appear in the URL)
        for kwargs in ({"token": "bhtok-stranger-0000"}, {"subpath": "/v1/models"}):
            refused = await stack.post(opus, **kwargs)
            downstream.append(refused.content)
            downstream.append(repr(dict(refused.headers)).encode())

        captured = capfd.readouterr()
        haystacks = {
            "logs": all_log_text(caplog.records),
            "stdout": captured.out,
            "stderr": captured.err,
            "downstream": b"\n".join(downstream).decode("utf-8", "replace"),
            "proxy repr": repr(stack.proxy) + repr(stack.gate) + str(stack.proxy),
        }
        for where, text in haystacks.items():
            assert leaked(text, seeded) == [], f"secret leaked into {where}"
        assert "bhtok-stranger-0000" not in haystacks["logs"]
        assert [stack.gate.inflight_count(a.name) for a in seeded.agents.values()] == [0, 0, 0, 0]

    async def test_no_proxy_code_path_ever_opens_renames_or_rewrites_a_transcript_json(
        self, seeded: SeededSession, upstream: Upstream, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Freehand tracks ``transcript.json`` by content hash; any rewrite (even a scrub) looks like a model edit."""
        transcripts: dict[Path, tuple[bytes, int, int, int]] = {}
        for agent in seeded.agents.values():
            folder = tmp_path / "agents" / agent.name
            folder.mkdir(parents=True)
            path = folder / "transcript.json"
            path.write_bytes(json.dumps({"messages": [], "note": f"token {agent.token} is in here"}).encode())
            st = path.stat()
            transcripts[path] = (path.read_bytes(), st.st_mtime_ns, st.st_ino, st.st_size)

        stack = build_proxy_stack(seeded, upstream)
        opus, gemini = seeded["opus"], seeded["gemini"]
        plan = {"name": "ok"}

        def responder(_req: Any) -> httpx.Response:
            if plan["name"] == "ok":
                return sse_response(anthropic_stream())
            if plan["name"] == "http500":
                return httpx.Response(500, json={"error": {"message": poisoned_text(gemini)}})
            raise httpx.ConnectError(poisoned_text(gemini))

        upstream.responder = responder
        spy = FileAccessSpy("transcript.json")
        spy.install(monkeypatch)

        await stack.post(opus)
        plan["name"] = "http500"
        await stack.post(gemini)
        plan["name"] = "connect"
        await stack.post(gemini)
        upstream.responder = lambda _req: sse_response(anthropic_stream()[:4], then_stall=True)
        await stack.abortable_post(opus, disconnect_when=lambda b: b"content_block_delta" in b)
        await stack.post(opus, token="bhtok-stranger-0000")

        monkeypatch.undo()
        assert spy.hits == [], f"proxy touched a transcript file: {spy.hits}"
        for path, (data, mtime_ns, inode, size) in transcripts.items():
            st = path.stat()
            assert path.read_bytes() == data
            assert (st.st_mtime_ns, st.st_ino, st.st_size) == (mtime_ns, inode, size)


# --------------------------------------------------------------------------------------------------
# real KeyVault -> ModelProxy
# --------------------------------------------------------------------------------------------------
class TestKeyVaultIntegration:
    async def test_keys_delivered_through_the_real_unix_socket_handoff_are_the_ones_forwarded_upstream(
        self, seeded: SeededSession, upstream: Upstream, short_dir: Path
    ) -> None:
        vault = handoff_keys(short_dir / "keys.sock", REAL_KEYS)
        assert list(short_dir.iterdir()) == [], "hand-off left nothing on disk"
        stack = build_proxy_stack(seeded, upstream, vault=vault)

        upstream.responder = lambda req: sse_response(anthropic_stream() if req.url.host == "api.anthropic.com" else chat_stream())
        for alias in ("opus", "gemini"):
            assert (await stack.post(seeded[alias])).status_code == 200

        anthropic_req, gemini_req = upstream.requests
        assert anthropic_req.headers["x-api-key"] == REAL_ANTHROPIC_KEY
        assert gemini_req.headers["authorization"] == f"Bearer {REAL_GEMINI_KEY}"
        assert REAL_ANTHROPIC_KEY not in repr(vault) + str(vault)


# --------------------------------------------------------------------------------------------------
# tiny sanity checks on the suite's own wire fixtures (so a typo here cannot masquerade as a proxy bug)
# --------------------------------------------------------------------------------------------------
class TestWireFixtures:
    def test_anthropic_fixture_has_the_four_event_types_the_spec_names(self) -> None:
        blob = b"".join(anthropic_stream())
        for name in (b"message_start", b"content_block_delta", b"message_delta", b"message_stop"):
            assert b"event: " + name in blob

    def test_chat_fixture_ends_with_usage_then_done(self) -> None:
        events = chat_stream()
        assert events[-1] == b"data: [DONE]\n\n"
        assert json.loads(events[-2][len(b"data: "):])["choices"] == []

    def test_resplit_preserves_bytes(self) -> None:
        events = anthropic_stream()
        assert b"".join(resplit(events, 3)) == b"".join(events)

    def test_static_vault_repr_hides_values(self) -> None:
        assert REAL_ANTHROPIC_KEY not in repr(StaticVault())
        assert RecordingSink().records == []
