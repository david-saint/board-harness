"""Foundational invariants for board_harness.core and frozen contracts."""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from board_harness.core.catalog import load_catalog
from board_harness.core.config import load_config
from board_harness.core.db import Database
from board_harness.core.names import AGENT_NAME_POOL, RESERVED_AUTHORS, draw_agent_names, is_valid_agent_name
from board_harness.core.scrubber import TokenScrubber, scrub_tokens

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_name_pool_matches_illustrations_1_to_1() -> None:
    illus_dir = REPO_ROOT / "design" / "illustrations"
    svg_names = sorted(p.stem for p in illus_dir.glob("*.svg") if p.stem != "folder")
    assert list(AGENT_NAME_POOL) == svg_names
    assert len(AGENT_NAME_POOL) == 49
    assert (illus_dir / "folder.svg").is_file()


def test_name_pool_invariants() -> None:
    assert len(set(AGENT_NAME_POOL)) == len(AGENT_NAME_POOL)
    for name in AGENT_NAME_POOL:
        assert name.islower() and name.isalpha()
        assert name not in RESERVED_AUTHORS
        assert is_valid_agent_name(name)
    # Zero prefix collisions
    for a in AGENT_NAME_POOL:
        for b in AGENT_NAME_POOL:
            if a != b:
                assert not b.startswith(a), f"Prefix collision: {a} -> {b}"
    for reserved in RESERVED_AUTHORS:
        assert not is_valid_agent_name(reserved)


def test_draw_agent_names_bounds() -> None:
    with pytest.raises(ValueError):
        draw_agent_names(1)
    with pytest.raises(ValueError):
        draw_agent_names(len(AGENT_NAME_POOL) + 1)
    picked = draw_agent_names(4, rng=random.Random(42))
    assert len(picked) == 4 and len(set(picked)) == 4


def test_catalog_default_and_overrides() -> None:
    cat = load_catalog()
    default_lineup = cat.default_lineup()
    assert [m.model_id for m in default_lineup] == ["claude-opus-5-5", "gemini-4-neon"]
    assert [m.key_env for m in default_lineup] == ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]

    sol1 = cat.resolve("gpt-6.1", effort_override="medium")
    assert sol1.model_id == "openai/gpt-6.1-sol"
    assert sol1.provider_route == "openrouter"
    assert sol1.reasoning_effort == "medium"

    sol2 = cat.resolve("gpt-6.2@low")
    assert sol2.model_id == "openai/gpt-6.2-sol"
    assert sol2.reasoning_effort == "low"

    with pytest.raises(ValueError):
        cat.resolve("nonexistent-model")
    with pytest.raises(ValueError):
        cat.resolve("gemini", effort_override="invalid")
    with pytest.raises(ValueError):
        cat.resolve_lineup(["opus"])


def test_scrubber_redacts_proxy_and_bare_tokens() -> None:
    tok = "tok_secret_abc123XYZ"
    raw = f"POST http://server:8000/proxy/{tok}/v1/messages?beta=true err={tok}"
    out = scrub_tokens(raw, [tok])
    assert tok not in out
    assert "/proxy/[REDACTED]/v1/messages?beta=true" in out
    scrubber = TokenScrubber([tok])
    assert tok not in scrubber.scrub(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://server:8000/proxy/tok123", "http://server:8000/proxy/[REDACTED]"),
        ("http://server:8000/proxy/tok123/v1/messages", "http://server:8000/proxy/[REDACTED]/v1/messages"),
        ("http://server:8000/proxy/tok123?beta=1", "http://server:8000/proxy/[REDACTED]?beta=1"),
        ("http://server:8000/proxy/tok123#frag", "http://server:8000/proxy/[REDACTED]#frag"),
        ("failed at http://server:8000/proxy/tok123 timeout", "failed at http://server:8000/proxy/[REDACTED] timeout"),
        ('{"api_base": "http://server:8000/proxy/tok123"}', '{"api_base": "http://server:8000/proxy/[REDACTED]"}'),
        ("api_base='http://server:8000/proxy/tok123', ok", "api_base='http://server:8000/proxy/[REDACTED]', ok"),
        ("see `http://server:8000/proxy/tok123` now", "see `http://server:8000/proxy/[REDACTED]` now"),
        ("(/proxy/tok123) and [/proxy/tok456];", "(/proxy/[REDACTED]) and [/proxy/[REDACTED]];"),
        ("line1 /proxy/tok123\nline2 /proxy/tok456", "line1 /proxy/[REDACTED]\nline2 /proxy/[REDACTED]"),
    ],
)
def test_scrub_tokens_redacts_common_boundaries_and_is_idempotent(
    raw: str, expected: str
) -> None:
    once = scrub_tokens(raw)
    assert once == expected
    assert "tok123" not in once
    assert "tok456" not in once
    # Idempotent on repeated scrubbing
    assert scrub_tokens(once) == once
    scrubber = TokenScrubber(["tok123", "tok456"])
    assert scrubber.scrub(raw) == expected
    assert scrubber.scrub(once) == once


def test_database_pragmas_and_schema(tmp_db: Database) -> None:
    pragmas = tmp_db.pragma_values()
    assert pragmas["journal_mode"] == "delete"
    assert pragmas["locking_mode"] == "exclusive"
    assert pragmas["synchronous"] == 2  # FULL
    assert pragmas["foreign_keys"] == 1
    tables = {
        r["name"]
        for r in tmp_db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
    }
    expected = {
        "session_meta",
        "agents",
        "posts",
        "post_reads",
        "direct_messages",
        "agent_steps",
        "spend_ledger",
        "shared_events",
        "sse_events",
        "auth_nonces",
    }
    assert expected.issubset(tables)


def test_freehand_pin_contract_matches_installed_package() -> None:
    pin = json.loads((REPO_ROOT / "contracts" / "freehand_pin.json").read_text(encoding="utf-8"))
    import freehand
    from freehand import session as fh_session
    from freehand.runtime.agent import PRICING

    assert freehand.__version__ == pin["version"]
    prompt_text = fh_session.PROMPT.read_text(encoding="utf-8")
    assert pin["expected_closing_sentence"] in prompt_text
    for model_key in ("claude-opus-5-5", "gemini-4-neon", "gpt-6.1-sol", "gpt-6.2-sol"):
        assert model_key in PRICING


def test_config_defaults(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "missing.toml")
    assert cfg.max_shared_file_bytes == 5 * 1024 * 1024
    assert ".git" in cfg.ignored_dirs
    assert cfg.spend_alert_step_usd == 5.0
