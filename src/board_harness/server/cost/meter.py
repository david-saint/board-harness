"""Authoritative spend meter backed by SQLite ``spend_ledger`` and Freehand's pricing table."""
from __future__ import annotations

import math
from typing import Any

from freehand.runtime.agent import LONG_CONTEXT_ABOVE, PRICING, base_model

from board_harness.core.db import Database
from board_harness.core.models import SpendSummary, SpendTotals, UsageRecord, utc_now_iso

_MILESTONE_EPSILON = 1e-9


def check_spend_milestone(total_usd: float, step_usd: float, last_milestone: int) -> int | None:
    """Return the newly reached milestone index if *total_usd* crossed above *last_milestone*."""
    if not math.isfinite(step_usd) or step_usd <= 0.0:
        raise ValueError(f"spend_alert_step_usd must be positive, got {step_usd!r}")
    if total_usd <= 0.0:
        return None
    current = math.floor((total_usd / step_usd) + _MILESTONE_EPSILON)
    if current > last_milestone:
        return current
    return None


def _price_record(record: UsageRecord) -> tuple[float, bool]:
    """Compute ``(cost_usd, cost_known)`` for *record*.

    ``UsageRecord`` token buckets are disjoint:
    - ``input_tokens``: uncached prompt tokens
    - ``cached_input_tokens``: prompt cache reads
    - ``cache_write_tokens``: prompt cache writes
    - ``output_tokens``: completion tokens (already including ``reasoning_tokens``)
    """
    if record.reported_cost_usd is not None and math.isfinite(record.reported_cost_usd):
        return float(record.reported_cost_usd), True

    billable_tokens = (
        record.input_tokens
        + record.cached_input_tokens
        + record.cache_write_tokens
        + record.output_tokens
    )
    if billable_tokens <= 0:
        return 0.0, False

    rate_table: dict[str, Any] | None = PRICING.get(base_model(record.model_id))
    if rate_table is None:
        return 0.0, False

    total_prompt_tokens = (
        record.input_tokens + record.cached_input_tokens + record.cache_write_tokens
    )
    long_tier = rate_table.get("long")
    long_above = int(rate_table.get("long_above") or LONG_CONTEXT_ABOVE)
    rate: dict[str, Any] = (
        long_tier if (isinstance(long_tier, dict) and total_prompt_tokens > long_above) else rate_table
    )

    input_rate = float(rate.get("input", 0.0))
    cached_rate = float(rate.get("cached_input", 0.0))
    write_rate = float(rate.get("cache_write", input_rate))
    output_rate = float(rate.get("output", 0.0))

    cost_usd = (
        record.input_tokens * input_rate
        + record.cached_input_tokens * cached_rate
        + record.cache_write_tokens * write_rate
        + record.output_tokens * output_rate
    )
    if record.interrupted and record.output_tokens <= 0 and cost_usd <= 0.0:
        return 0.0, False
    return cost_usd, True


class CostMeter:
    """Authoritative server-side spend meter implementing ``UsageSink``."""

    check_spend_milestone = staticmethod(check_spend_milestone)

    def __init__(self, db: Database) -> None:
        self._db = db

    def record_usage(self, record: UsageRecord) -> SpendSummary:
        """Persist one usage row atomically and return updated agent & session spend totals."""
        cost_usd, cost_known = _price_record(record)
        now = utc_now_iso()

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO spend_ledger (
                    agent_name,
                    provider_route,
                    model_id,
                    input_tokens,
                    cached_input_tokens,
                    cache_write_tokens,
                    output_tokens,
                    reasoning_tokens,
                    cost_usd,
                    cost_known,
                    interrupted,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.agent_name,
                    record.provider_route,
                    record.model_id,
                    record.input_tokens,
                    record.cached_input_tokens,
                    record.cache_write_tokens,
                    record.output_tokens,
                    record.reasoning_tokens,
                    cost_usd,
                    1 if cost_known else 0,
                    1 if record.interrupted else 0,
                    now,
                ),
            )

            agent_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(CASE WHEN cost_known = 1 THEN cost_usd ELSE 0.0 END), 0.0) AS cost_usd,
                    COALESCE(MIN(cost_known), 1) AS cost_known
                FROM spend_ledger
                WHERE agent_name = ?
                """,
                (record.agent_name,),
            ).fetchone()

            total_row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS session_total_usd "
                "FROM spend_ledger WHERE cost_known = 1"
            ).fetchone()

            session_total_usd = float(total_row["session_total_usd"]) if total_row is not None else 0.0

            new_milestone_usd: float | None = None
            meta_row = conn.execute(
                "SELECT spend_alert_step_usd, last_alerted_milestone FROM session_meta WHERE id = 1"
            ).fetchone()
            if meta_row is not None:
                step_usd = float(meta_row["spend_alert_step_usd"])
                last_milestone = int(meta_row["last_alerted_milestone"])
                reached = check_spend_milestone(session_total_usd, step_usd, last_milestone)
                if reached is not None:
                    conn.execute(
                        "UPDATE session_meta SET last_alerted_milestone = ?, updated_at = ? WHERE id = 1",
                        (reached, now),
                    )
                    new_milestone_usd = round(reached * step_usd, 10)

        agent_spend = SpendTotals(
            input_tokens=int(agent_row["input_tokens"]) if agent_row is not None else 0,
            cached_input_tokens=int(agent_row["cached_input_tokens"]) if agent_row is not None else 0,
            cache_write_tokens=int(agent_row["cache_write_tokens"]) if agent_row is not None else 0,
            output_tokens=int(agent_row["output_tokens"]) if agent_row is not None else 0,
            reasoning_tokens=int(agent_row["reasoning_tokens"]) if agent_row is not None else 0,
            cost_usd=float(agent_row["cost_usd"]) if agent_row is not None else 0.0,
            cost_known=bool(agent_row["cost_known"]) if agent_row is not None else True,
        )

        return SpendSummary(
            agent_name=record.agent_name,
            agent_spend=agent_spend,
            session_total_usd=session_total_usd,
            new_milestone_usd=new_milestone_usd,
        )
