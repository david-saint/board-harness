"""Wave-1 behavioural spec for ``board_harness.agent.*`` (prompt, status line, wrapper, snapshot, CLI, supervisor).

Strict TDD: none of the ``board_harness.agent`` modules exist yet, so collection fails with
``ModuleNotFoundError`` until Wave 2 lands. These tests are the specification builders implement against.

Everything below is deterministic: temp directories, ``httpx.MockTransport`` fakes of the ``/agent/*`` API,
real Freehand ``Agent`` instances driven by a scripted ``call_model`` (so Freehand's real loop, hooks, retry
logic, cancellation and transcript handling are exercised), and ``threading`` handshakes instead of sleeps.

Interface decisions that go BEYOND ``contracts/API_CONTRACTS.md`` (the contract fixes module paths and the
behaviours listed there; these are the seams the tests need, chosen to be minimal):

* ``write_freehand_session(root, model, *, agent_name, other_names, server_url, token, shared_dir="/shared",
  base_prompt=None)`` and ``build_freehand_config(model, *, server_url, token, shared_dir="/shared")`` live in
  ``board_harness.agent.wrapper``; ``model`` is a ``board_harness.core.catalog.ResolvedAgentModel``.
* ``BoardAgent(root, *, server_url, token, transport=None, shared_dir=Path("/shared"))``; it owns an
  ``httpx.Client`` (``base_url=server_url``, ``Authorization: Bearer <token>``, optional test ``transport``).
* ``run_wrapper(agent, *, sleep=time.sleep, monotonic=time.monotonic, wall=time.time, poll_interval_s=0.5,
  heartbeat_interval_s=5.0) -> int`` calls ``agent.start()``, sends a heartbeat, then loops on
  ``GET /agent/poll`` until ``stop`` (returns 0). It never raises for turn-level problems.
* ``board_harness.agent.board_cli.main(argv=None, *, transport=None) -> int`` reads ``BOARD_SERVER_URL`` and
  ``BOARD_PROXY_TOKEN`` from the environment and uses ``sys.stdin`` / ``sys.stdout`` / ``sys.stderr``.
* ``board_harness.agent.supervisor.run_supervisor(wrapper_argv, *, server_url, token, transport=None,
  poll_interval_s=1.0, sleep=time.sleep) -> int``.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.resources
import io
import json
import os
import queue
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import freehand.runtime.agent as freehand_agent
import httpx
import pytest
from board_harness.agent.prompt import build_agent_prompt
from board_harness.agent.snapshot import diff_snapshots, scan_shared_tree
from board_harness.agent.status_line import combine_status_line, format_board_segment
from board_harness.agent.wrapper import (
    BoardAgent,
    build_freehand_config,
    run_wrapper,
    write_freehand_session,
)
from freehand.runtime.agent import Agent

from board_harness.agent import board_cli, supervisor
from board_harness.core.catalog import ResolvedAgentModel, load_catalog
from board_harness.core.models import (
    AgentPollResponse,
    CommandEndRequest,
    CommandStartRequest,
    DirectMessageView,
    PostView,
    StatusLineResponse,
    TurnEndRequest,
    TurnEndResponse,
    WakePayload,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PIN = json.loads((REPO_ROOT / "contracts" / "freehand_pin.json").read_text(encoding="utf-8"))
SPEC_TEXT = (REPO_ROOT / "SPEC.md").read_text(encoding="utf-8")

EXPECTED_SENTENCE: str = PIN["expected_closing_sentence"]
REPLACEMENT_SENTENCE = "A reply without a tool call ends your turn."

SERVER_URL = "http://board-server:8080"
TOKEN = "tok_Zq9-secretTOKEN_value123"
SECRET_PROXY_URL = f"{SERVER_URL}/proxy/{TOKEN}/chat/completions"
POST_TS = "2026-12-05T10:00:00.000Z"


# =====================================================================================================
# 1. Prompt patcher
# =====================================================================================================


def freehand_prompt() -> str:
    return importlib.resources.files("freehand").joinpath("prompt.md").read_text(encoding="utf-8")


def spec_paragraph_template() -> str:
    match = re.search(r"### The added paragraph\n.*?```\n(.*?)```", SPEC_TEXT, re.S)
    assert match, "SPEC.md no longer contains the added-paragraph code block"
    return match.group(1)


def spec_paragraph(name: str, others: list[str]) -> str:
    return spec_paragraph_template().replace("{name}", name).replace("{others}", ", ".join(others))


def vendor_terms() -> set[str]:
    terms = {
        "anthropic", "claude", "opus", "sonnet", "haiku", "gemini", "google", "neon", "openai",
        "gpt", "chatgpt", "sol", "openrouter", "mistral", "llama", "deepseek", "qwen", "grok",
    }  # fmt: skip
    for spec in load_catalog().specs:
        terms.update({spec.key, spec.model_id, spec.provider_route, *spec.aliases})
        terms.update(w for w in re.split(r"\s+", spec.display_name) if len(w) > 2 and not w[0].isdigit())
    return {t.lower() for t in terms}


def contains_term(text: str, term: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", text, re.I) is not None


class TestPinnedFreehand:
    def test_installed_freehand_matches_the_pin(self) -> None:
        assert importlib.metadata.version(PIN["package"]) == PIN["version"]
        assert PIN["version"] == freehand_agent.VERSION

    def test_pinned_prompt_still_contains_the_expected_closing_sentence_exactly_once(self) -> None:
        assert freehand_prompt().count(EXPECTED_SENTENCE) == 1

    def test_pin_replacement_sentence_matches_the_spec(self) -> None:
        assert PIN["replacement_closing_sentence"] == REPLACEMENT_SENTENCE
        assert f"| This harness | {REPLACEMENT_SENTENCE} |" in SPEC_TEXT


class TestBuildAgentPrompt:
    def test_default_base_prompt_is_freehands_packaged_prompt(self) -> None:
        implicit = build_agent_prompt("heron", ["cedar"])
        explicit = build_agent_prompt("heron", ["cedar"], base_prompt=freehand_prompt())
        assert implicit == explicit

    def test_closing_sentence_is_replaced_exactly_once(self) -> None:
        prompt = build_agent_prompt("heron", ["cedar"])
        assert EXPECTED_SENTENCE not in prompt
        assert "reply ends the task" not in prompt
        assert prompt.count(REPLACEMENT_SENTENCE) == 1

    def test_rest_of_freehand_prompt_is_kept_word_for_word(self) -> None:
        base = freehand_prompt()
        head = base[: base.index(EXPECTED_SENTENCE)]
        prompt = build_agent_prompt("heron", ["cedar"])
        assert prompt.startswith(head + REPLACEMENT_SENTENCE)

    def test_full_prompt_is_patched_base_plus_spec_paragraph_verbatim(self) -> None:
        prompt = build_agent_prompt("heron", ["cedar", "flint"])
        patched = freehand_prompt().replace(EXPECTED_SENTENCE, REPLACEMENT_SENTENCE)
        expected = patched.rstrip() + "\n\n" + spec_paragraph("heron", ["cedar", "flint"]).rstrip()
        assert prompt.rstrip() == expected

    def test_name_and_others_are_interpolated_on_their_own_line(self) -> None:
        prompt = build_agent_prompt("wren", ["cedar", "flint", "otter"])
        assert "On the message board your name is wren. The other agents are cedar, flint, otter." in prompt
        assert "{name}" not in prompt
        assert "{others}" not in prompt

    def test_single_other_agent_has_no_trailing_separator(self) -> None:
        prompt = build_agent_prompt("wren", ["cedar"])
        assert "The other agents are cedar." in prompt

    def test_each_agent_gets_its_own_view_of_the_roster(self) -> None:
        a = build_agent_prompt("heron", ["cedar"])
        b = build_agent_prompt("cedar", ["heron"])
        assert "your name is heron. The other agents are cedar." in a
        assert "your name is cedar. The other agents are heron." in b
        assert a != b

    def test_freehand_placeholders_survive_for_load_prompt_to_expand(self) -> None:
        prompt = build_agent_prompt("heron", ["cedar"])
        assert prompt.count("{transcript_path}") == freehand_prompt().count("{transcript_path}") >= 1
        assert prompt.count("{image_part}") == freehand_prompt().count("{image_part}") >= 1

    def test_no_stray_braces_other_than_freehands_two_placeholders(self) -> None:
        prompt = build_agent_prompt("heron", ["cedar", "flint"])
        leftovers = set(re.findall(r"\{[^{}]*\}", prompt))
        assert leftovers == {"{transcript_path}", "{image_part}"}

    @pytest.mark.parametrize("provider", ["openai-chat", "anthropic"])
    def test_real_freehand_load_prompt_expands_the_patched_prompt(self, tmp_path: Path, provider: str) -> None:
        root = tmp_path / "fh"
        root.mkdir()
        (root / "config.json").write_text(json.dumps({"provider": provider}), encoding="utf-8")
        (root / "prompt.md").write_text(build_agent_prompt("heron", ["cedar"]), encoding="utf-8")
        agent = Agent(root)
        agent.start()
        assert str(root / "transcript.json") in agent.prompt
        assert "{transcript_path}" not in agent.prompt
        assert "{image_part}" not in agent.prompt
        assert REPLACEMENT_SENTENCE in agent.prompt
        assert "your name is heron" in agent.prompt

    def test_added_paragraph_is_about_195_words_and_prompt_about_395(self) -> None:
        paragraph_words = len(spec_paragraph("heron", ["cedar"]).split())
        total_words = len(build_agent_prompt("heron", ["cedar"]).split())
        assert 190 <= paragraph_words <= 200
        assert 375 <= total_words <= 410

    def test_mutated_base_prompt_without_the_closing_sentence_fails_fast(self) -> None:
        mutated = freehand_prompt().replace(EXPECTED_SENTENCE, "When you are done, stop.")
        with pytest.raises(RuntimeError):
            build_agent_prompt("heron", ["cedar"], base_prompt=mutated)

    @pytest.mark.parametrize(
        "mutation",
        [
            pytest.param(lambda s: s.rstrip("."), id="missing-final-period"),
            pytest.param(lambda s: s.replace("reply without", "reply  without"), id="doubled-space"),
            pytest.param(lambda s: s.replace(", so say", ",\nso say"), id="line-wrapped"),
            pytest.param(lambda s: s.lower(), id="lowercased"),
            pytest.param(lambda s: s.replace("ends the task", "ends the session"), id="reworded-tail"),
            pytest.param(lambda s: s[: len(s) // 2], id="truncated-half"),
        ],
    )
    def test_near_miss_of_the_closing_sentence_is_still_a_startup_failure(
        self, mutation: Callable[[str], str]
    ) -> None:
        base = f"You are a coding agent.\n\n{mutation(EXPECTED_SENTENCE)}\n"
        with pytest.raises(RuntimeError):
            build_agent_prompt("heron", ["cedar"], base_prompt=base)

    @pytest.mark.parametrize("base", ["", "   \n", "You are a coding agent.\n"])
    def test_prompts_lacking_the_sentence_entirely_fail_fast(self, base: str) -> None:
        with pytest.raises(RuntimeError):
            build_agent_prompt("heron", ["cedar"], base_prompt=base)

    def test_custom_base_prompt_is_patched_and_extended_too(self) -> None:
        base = f"Intro {{transcript_path}}.\n\n{EXPECTED_SENTENCE}\n"
        prompt = build_agent_prompt("heron", ["cedar"], base_prompt=base)
        assert prompt.startswith(f"Intro {{transcript_path}}.\n\n{REPLACEMENT_SENTENCE}")
        assert prompt.rstrip().endswith(spec_paragraph("heron", ["cedar"]).rstrip())

    def test_build_is_pure_and_repeatable(self) -> None:
        base = freehand_prompt()
        first = build_agent_prompt("heron", ["cedar"], base_prompt=base)
        second = build_agent_prompt("heron", ["cedar"], base_prompt=base)
        assert first == second
        assert base == freehand_prompt()

    def test_prompt_never_names_a_vendor_or_model(self) -> None:
        prompt = build_agent_prompt("heron", ["cedar", "flint"])
        offenders = sorted(t for t in vendor_terms() if contains_term(prompt, t))
        assert offenders == []

    def test_added_paragraph_has_no_prescriptive_workflow_rules(self) -> None:
        paragraph = spec_paragraph("heron", ["cedar"])
        prescriptive = re.compile(
            r"\b(must|should|shall|always|never|ensure|make sure|be sure|remember to|need to|have to|"
            r"do not|don't|avoid|first|then|step \d|workflow|before you)\b",
            re.I,
        )
        assert prescriptive.findall(paragraph) == []
        built = build_agent_prompt("heron", ["cedar"])
        assert prescriptive.findall(built[built.index("You are one of several agents") :]) == []

    def test_prompt_does_not_describe_the_stall_nudge(self) -> None:
        prompt = build_agent_prompt("heron", ["cedar"]).lower()
        assert "nudge" not in prompt
        assert "stall" not in prompt

    @pytest.mark.parametrize("bad_name", ["user", "all", "system"])
    def test_reserved_authors_cannot_be_agent_names(self, bad_name: str) -> None:
        with pytest.raises(ValueError):
            build_agent_prompt(bad_name, ["cedar"])
        with pytest.raises(ValueError):
            build_agent_prompt("heron", ["cedar", bad_name])

    def test_roster_mistakes_are_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_agent_prompt("heron", [])
        with pytest.raises(ValueError):
            build_agent_prompt("heron", ["heron", "cedar"])


# =====================================================================================================
# 2. Status line formatting
# =====================================================================================================


class TestFormatBoardSegment:
    def test_zero_unread(self) -> None:
        assert format_board_segment(0, [], 0) == "board: 0 unread"

    def test_zero_unread_ignores_any_stale_author_list(self) -> None:
        assert format_board_segment(0, ["heron"], 0) == "board: 0 unread"

    def test_unread_with_mentions_matches_the_spec_example(self) -> None:
        assert format_board_segment(2, ["heron", "user"], 1) == "board: 2 unread (heron, user), 1 mentions you"

    def test_unread_without_mentions_omits_the_mention_clause_entirely(self) -> None:
        segment = format_board_segment(2, ["heron", "cedar"], 0)
        assert segment == "board: 2 unread (heron, cedar)"
        assert "mentions" not in segment

    def test_mention_clause_is_always_plural_form_even_for_one(self) -> None:
        assert format_board_segment(1, ["user"], 1) == "board: 1 unread (user), 1 mentions you"

    def test_all_posts_mention_you(self) -> None:
        assert format_board_segment(3, ["a", "b"], 3).endswith(", 3 mentions you")

    def test_author_order_is_preserved_not_sorted(self) -> None:
        assert format_board_segment(3, ["wren", "cedar", "user"], 0) == "board: 3 unread (wren, cedar, user)"

    def test_system_author_is_listed_like_any_other(self) -> None:
        assert format_board_segment(1, ["system"], 1) == "board: 1 unread (system), 1 mentions you"

    def test_large_counts_have_no_thousands_separator(self) -> None:
        assert format_board_segment(1234, ["heron"], 0) == "board: 1234 unread (heron)"

    def test_unread_with_no_known_authors_has_no_empty_parentheses(self) -> None:
        assert format_board_segment(2, [], 0) == "board: 2 unread"

    def test_segment_is_a_single_line(self) -> None:
        assert "\n" not in format_board_segment(5, ["a", "b", "c"], 2)


class TestCombineStatusLine:
    BASE = "[harness] turn 3 | context 1,200 tokens | total in 2,000 (cached 0) out 40 | $0.01 | 0.2 min elapsed"

    def test_board_segment_is_appended_after_a_pipe(self) -> None:
        assert combine_status_line(self.BASE, "board: 0 unread", "") == f"{self.BASE} | board: 0 unread"

    def test_shared_segment_is_appended_only_when_non_empty(self) -> None:
        shared = "shared: 2 changed (plan.md by heron, notes.md)"
        combined = combine_status_line(self.BASE, "board: 2 unread (heron, user), 1 mentions you", shared)
        assert combined == f"{self.BASE} | board: 2 unread (heron, user), 1 mentions you | {shared}"

    def test_empty_shared_segment_leaves_no_trailing_separator(self) -> None:
        combined = combine_status_line(self.BASE, "board: 0 unread", "")
        assert not combined.endswith("|")
        assert not combined.endswith(" ")
        assert combined.count(" | ") == self.BASE.count(" | ") + 1

    def test_segments_are_passed_through_verbatim(self) -> None:
        shared = "shared: 7 changed (a.md by heron, b.md, c.md, d.md ambiguous, e.md, and 2 more)"
        assert combine_status_line("base", "board: 0 unread", shared) == f"base | board: 0 unread | {shared}"

    def test_result_stays_on_one_line(self) -> None:
        assert "\n" not in combine_status_line(self.BASE, "board: 1 unread (user)", "shared: 1 changed (a)")


# =====================================================================================================
# 3. Shared-tree snapshotter
# =====================================================================================================

IGNORED = [".git", "node_modules", ".venv", "__pycache__", "target", "dist", "build"]
FIVE_MB = 5 * 1024 * 1024


def put(root: Path, rel: str, data: bytes | str = b"x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


def run_with_timeout(fn: Callable[[], Any], seconds: float = 5.0) -> Any:
    box: list[Any] = []
    thread = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        pytest.fail(f"call did not return within {seconds}s (blocked on a special file?)")
    return box[0]


class TestScanSharedTree:
    def test_records_mtime_ns_and_size_for_regular_files_with_posix_relative_keys(self, tmp_path: Path) -> None:
        a = put(tmp_path, "a.txt", "hello")
        b = put(tmp_path, "sub/dir/b.bin", b"\x00\x01\x02")
        snap = scan_shared_tree(tmp_path)
        assert set(snap) == {"a.txt", "sub/dir/b.bin"}
        assert snap["a.txt"] == (a.lstat().st_mtime_ns, 5)
        assert snap["sub/dir/b.bin"] == (b.lstat().st_mtime_ns, 3)

    def test_keys_have_no_leading_dot_slash_and_no_backslashes(self, tmp_path: Path) -> None:
        put(tmp_path, "x/y.txt")
        assert all(not k.startswith(("./", "/")) and "\\" not in k for k in scan_shared_tree(tmp_path))

    def test_empty_files_are_recorded_and_empty_directories_are_not(self, tmp_path: Path) -> None:
        put(tmp_path, "empty.txt", b"")
        (tmp_path / "just-a-dir").mkdir()
        assert scan_shared_tree(tmp_path) == {"empty.txt": ((tmp_path / "empty.txt").lstat().st_mtime_ns, 0)}

    def test_empty_root_gives_empty_snapshot(self, tmp_path: Path) -> None:
        assert scan_shared_tree(tmp_path) == {}

    def test_unicode_spaces_and_newlines_in_names_are_preserved_exactly(self, tmp_path: Path) -> None:
        names = ["naïve file.txt", "日本語/メモ.md", "weird\nname.txt", "it's \"quoted\".txt"]
        for name in names:
            put(tmp_path, name)
        assert set(scan_shared_tree(tmp_path)) == set(names)

    @pytest.mark.parametrize("ignored", IGNORED)
    def test_ignored_directories_are_skipped_at_the_root(self, tmp_path: Path, ignored: str) -> None:
        put(tmp_path, f"{ignored}/inside.txt")
        put(tmp_path, f"{ignored}/deep/er/inside.txt")
        put(tmp_path, "keep.txt")
        assert set(scan_shared_tree(tmp_path)) == {"keep.txt"}

    @pytest.mark.parametrize("ignored", IGNORED)
    def test_ignored_directories_are_skipped_when_nested(self, tmp_path: Path, ignored: str) -> None:
        put(tmp_path, f"project/{ignored}/inside.txt")
        put(tmp_path, f"project/pkg/{ignored}/x/inside.txt")
        put(tmp_path, "project/src/main.py")
        assert set(scan_shared_tree(tmp_path)) == {"project/src/main.py"}

    def test_the_seven_ignored_names_are_exactly_the_contract_set(self) -> None:
        from board_harness.core.config import DEFAULT_IGNORED_DIRS

        assert sorted(DEFAULT_IGNORED_DIRS) == sorted(IGNORED)

    @pytest.mark.parametrize(
        "lookalike", ["builds", ".github", "node_modules2", "my.git", "targets", "distro", ".venv2", "_build"]
    )
    def test_directories_that_merely_resemble_ignored_names_are_scanned(
        self, tmp_path: Path, lookalike: str
    ) -> None:
        put(tmp_path, f"{lookalike}/file.txt")
        assert set(scan_shared_tree(tmp_path)) == {f"{lookalike}/file.txt"}

    def test_file_symlink_is_skipped_and_its_target_is_listed_once_under_its_real_path(
        self, tmp_path: Path
    ) -> None:
        put(tmp_path, "real.txt", "data")
        (tmp_path / "link.txt").symlink_to("real.txt")
        assert set(scan_shared_tree(tmp_path)) == {"real.txt"}

    def test_directory_symlink_is_not_followed(self, tmp_path: Path) -> None:
        put(tmp_path, "realdir/inner.txt")
        (tmp_path / "linkdir").symlink_to("realdir", target_is_directory=True)
        assert set(scan_shared_tree(tmp_path)) == {"realdir/inner.txt"}

    def test_symlink_pointing_outside_the_root_is_never_read(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        put(outside, "secret.txt", "TOPSECRET")
        put(outside, "d/also.txt")
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "escape.txt").symlink_to(outside / "secret.txt")
        (shared / "escape_dir").symlink_to(outside, target_is_directory=True)
        put(shared, "ok.txt")
        assert set(scan_shared_tree(shared)) == {"ok.txt"}

    def test_dangling_symlink_does_not_crash_the_scan(self, tmp_path: Path) -> None:
        (tmp_path / "dangling").symlink_to(tmp_path / "does-not-exist")
        put(tmp_path, "ok.txt")
        assert set(scan_shared_tree(tmp_path)) == {"ok.txt"}

    def test_self_referential_symlink_loop_terminates(self, tmp_path: Path) -> None:
        (tmp_path / "loop").symlink_to(".", target_is_directory=True)
        (tmp_path / "a").symlink_to("b")
        (tmp_path / "b").symlink_to("a")
        put(tmp_path, "ok.txt")
        assert set(run_with_timeout(lambda: scan_shared_tree(tmp_path))) == {"ok.txt"}

    def test_symlink_whose_target_is_huge_is_still_just_skipped(self, tmp_path: Path) -> None:
        big = put(tmp_path, "big.bin", b"")
        os.truncate(big, FIVE_MB + 1)
        (tmp_path / "link-to-big").symlink_to("big.bin")
        assert scan_shared_tree(tmp_path) == {}

    def test_file_of_exactly_five_mebibytes_is_included_and_one_byte_more_is_not(self, tmp_path: Path) -> None:
        exact = put(tmp_path, "exact.bin", b"")
        over = put(tmp_path, "over.bin", b"")
        os.truncate(exact, FIVE_MB)
        os.truncate(over, FIVE_MB + 1)
        snap = scan_shared_tree(tmp_path)
        assert "exact.bin" in snap and snap["exact.bin"][1] == FIVE_MB
        assert "over.bin" not in snap

    def test_default_cap_is_the_contract_value(self) -> None:
        assert FIVE_MB == 5_242_880

    def test_custom_max_file_bytes_is_honoured(self, tmp_path: Path) -> None:
        put(tmp_path, "small.txt", b"1234567890")
        put(tmp_path, "large.txt", b"12345678901")
        assert set(scan_shared_tree(tmp_path, max_file_bytes=10)) == {"small.txt"}

    def test_fifo_does_not_block_and_is_not_listed(self, tmp_path: Path) -> None:
        os.mkfifo(tmp_path / "pipe")
        put(tmp_path, "ok.txt")
        assert set(run_with_timeout(lambda: scan_shared_tree(tmp_path))) == {"ok.txt"}

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
    def test_unreadable_subdirectory_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        put(tmp_path, "locked/hidden.txt")
        put(tmp_path, "open.txt")
        locked = tmp_path / "locked"
        locked.chmod(0o000)
        try:
            assert set(scan_shared_tree(tmp_path)) == {"open.txt"}
        finally:
            locked.chmod(0o755)

    def test_scan_does_not_modify_the_tree(self, tmp_path: Path) -> None:
        put(tmp_path, "a.txt", "x")
        before = (tmp_path / "a.txt").lstat()
        scan_shared_tree(tmp_path)
        after = (tmp_path / "a.txt").lstat()
        assert (before.st_mtime_ns, before.st_atime_ns, before.st_size) == (
            after.st_mtime_ns,
            before.st_atime_ns,
            after.st_size,
        )

    def test_ignored_dir_marker_files_directly_in_a_normal_dir_are_kept(self, tmp_path: Path) -> None:
        put(tmp_path, "notes/build.md")
        put(tmp_path, "notes/dist.txt")
        assert set(scan_shared_tree(tmp_path)) == {"notes/build.md", "notes/dist.txt"}


class TestDiffSnapshots:
    def test_identical_snapshots_report_nothing(self) -> None:
        snap = {"a": (1, 10), "b": (2, 20)}
        assert diff_snapshots(snap, dict(snap)) == ([], [])

    def test_created_file_is_changed(self) -> None:
        assert diff_snapshots({}, {"new.txt": (5, 1)}) == (["new.txt"], [])

    def test_deleted_file_is_deleted_only(self) -> None:
        assert diff_snapshots({"gone.txt": (5, 1)}, {}) == ([], ["gone.txt"])

    def test_mtime_change_alone_is_a_modification(self) -> None:
        assert diff_snapshots({"a": (1, 10)}, {"a": (2, 10)}) == (["a"], [])

    def test_size_change_alone_is_a_modification(self) -> None:
        assert diff_snapshots({"a": (1, 10)}, {"a": (1, 11)}) == (["a"], [])

    def test_untouched_files_are_not_listed(self) -> None:
        before = {"keep": (1, 1), "edit": (1, 1), "gone": (1, 1)}
        after = {"keep": (1, 1), "edit": (2, 1), "new": (3, 3)}
        assert diff_snapshots(before, after) == (["edit", "new"], ["gone"])

    def test_results_are_sorted_lists_of_str(self) -> None:
        before = {"z": (1, 1), "m": (1, 1), "a": (1, 1)}
        after = {"y": (1, 1), "b": (1, 1), "c": (1, 1)}
        changed, deleted = diff_snapshots(before, after)
        assert changed == ["b", "c", "y"]
        assert deleted == ["a", "m", "z"]
        assert type(changed) is list and type(deleted) is list

    def test_rename_is_a_delete_plus_a_create(self) -> None:
        before = {"old.txt": (7, 5)}
        after = {"new.txt": (7, 5)}
        assert diff_snapshots(before, after) == (["new.txt"], ["old.txt"])

    def test_inputs_are_not_mutated(self) -> None:
        before, after = {"a": (1, 1)}, {"b": (2, 2)}
        diff_snapshots(before, after)
        assert before == {"a": (1, 1)} and after == {"b": (2, 2)}

    def test_end_to_end_against_a_real_directory(self, tmp_path: Path) -> None:
        put(tmp_path, "keep.txt", "k")
        modify = put(tmp_path, "modify.txt", "old")
        put(tmp_path, "delete.txt", "d")
        os.utime(modify, ns=(1_000_000_000, 1_000_000_000))
        before = scan_shared_tree(tmp_path)

        put(tmp_path, "sub/created.txt", "c")
        modify.write_text("new!")
        os.utime(modify, ns=(2_000_000_000, 2_000_000_000))
        (tmp_path / "delete.txt").unlink()
        put(tmp_path, "node_modules/pkg/index.js", "ignored")
        put(tmp_path, ".git/HEAD", "ignored")
        (tmp_path / "link").symlink_to("keep.txt")
        after = scan_shared_tree(tmp_path)

        assert diff_snapshots(before, after) == (["modify.txt", "sub/created.txt"], ["delete.txt"])

    def test_touching_mtime_without_content_change_still_counts_as_modified(self, tmp_path: Path) -> None:
        f = put(tmp_path, "a.txt", "same")
        os.utime(f, ns=(1_000_000_000, 1_000_000_000))
        before = scan_shared_tree(tmp_path)
        os.utime(f, ns=(9_000_000_000, 9_000_000_000))
        assert diff_snapshots(before, scan_shared_tree(tmp_path)) == (["a.txt"], [])

    def test_a_file_that_shrinks_below_the_cap_after_being_too_big_appears_as_created(
        self, tmp_path: Path
    ) -> None:
        f = put(tmp_path, "grow.bin", b"")
        os.truncate(f, FIVE_MB + 10)
        before = scan_shared_tree(tmp_path)
        os.truncate(f, 10)
        assert diff_snapshots(before, scan_shared_tree(tmp_path)) == (["grow.bin"], [])


# =====================================================================================================
# 4. Wrapper: fakes for the /agent/* API and a scripted model
# =====================================================================================================


@dataclass(frozen=True)
class Req:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: Any

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"


class FakeAgentServer:
    """Records every request, scripts the answers, and keeps one ordered timeline shared with the fake model."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.requests: list[Req] = []
        self.timeline: list[str] = []
        self.polls: queue.Queue[tuple[AgentPollResponse | Exception, Callable[[], bool] | None]] = queue.Queue()
        self.default_status = StatusLineResponse(
            board_segment="board: 0 unread", shared_segment="", last_seen_board_post_id=0, last_status_shared_seq=0
        )
        self.status_script: list[StatusLineResponse] = []
        self.turn_end_script: list[TurnEndResponse] = []
        self.failures: dict[str, int | Exception] = {}
        self.bad_auth: list[str] = []
        self.starved_polls = 0
        self.transport = httpx.MockTransport(self._handle)

    # -- recording -------------------------------------------------------------------------------
    def mark(self, label: str) -> None:
        with self.cond:
            self.timeline.append(label)
            self.cond.notify_all()

    def count(self, key: str) -> int:
        with self.cond:
            return sum(1 for r in self.requests if r.key == key)

    def bodies(self, key: str) -> list[Any]:
        with self.cond:
            return [r.body for r in self.requests if r.key == key]

    def wait_for_count(self, key: str, n: int, timeout: float = 8.0) -> None:
        with self.cond:
            ok = self.cond.wait_for(lambda: sum(1 for r in self.requests if r.key == key) >= n, timeout)
            timeline = list(self.timeline)
        assert ok, f"timed out waiting for {n}x {key}; timeline so far: {timeline}"

    def wait_for_label(self, label: str, timeout: float = 8.0) -> None:
        with self.cond:
            ok = self.cond.wait_for(lambda: label in self.timeline, timeout)
            timeline = list(self.timeline)
        assert ok, f"timed out waiting for {label!r}; timeline so far: {timeline}"

    def index(self, label: str, start: int = 0) -> int:
        with self.cond:
            return self.timeline.index(label, start)

    # -- scripting -------------------------------------------------------------------------------
    def push_poll(self, *, after: Callable[[], bool] | None = None, **kwargs: Any) -> None:
        """Queue one poll answer; ``after`` holds the answer back until the predicate becomes true."""
        self.polls.put((AgentPollResponse(**kwargs), after))

    def push_error(self, exc: Exception) -> None:
        self.polls.put((exc, None))

    def push_wake(self, wake_seq: int = 1, *, after: Callable[[], bool] | None = None, **kwargs: Any) -> None:
        self.push_poll(wake=make_wake(wake_seq, **kwargs), after=after)

    def turn_ends(self, n: int) -> Callable[[], bool]:
        return lambda: self.count("POST /agent/turn-end") >= n

    def failures_reported(self, n: int) -> Callable[[], bool]:
        return lambda: self.count("POST /agent/failed") >= n

    def push_stop(self, *, after_turn_ends: int = 0, after_failures: int = 0) -> None:
        """A stop that is only delivered once the scripted turns are really over (turns must not race the stop)."""
        self.push_poll(
            stop=True,
            after=lambda: self.count("POST /agent/turn-end") >= after_turn_ends
            and self.count("POST /agent/failed") >= after_failures,
        )

    # -- handler ---------------------------------------------------------------------------------
    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        req = Req(
            request.method,
            request.url.path,
            parse_qs(request.url.query.decode()),
            {k.lower(): v for k, v in request.headers.items()},
            body,
        )
        with self.cond:
            self.requests.append(req)
            self.timeline.append(req.key)
            self.cond.notify_all()
        if req.headers.get("authorization") != f"Bearer {TOKEN}":
            self.bad_auth.append(req.key)
            return httpx.Response(401, json={"detail": "bad token"})
        scripted = self.failures.get(req.key)
        if isinstance(scripted, Exception):
            raise scripted
        if isinstance(scripted, int):
            return httpx.Response(scripted, json={"detail": "scripted failure"})
        return self._route(req)

    def _route(self, req: Req) -> httpx.Response:
        if req.key == "GET /agent/status-line":
            with self.cond:
                status = self.status_script.pop(0) if self.status_script else self.default_status
            return httpx.Response(200, json=status.model_dump(mode="json"))
        if req.key == "GET /agent/poll":
            try:
                item, after = self.polls.get(timeout=8)
            except queue.Empty:
                self.starved_polls += 1
                item, after = AgentPollResponse(stop=True), None
            if after is not None:
                with self.cond:
                    released = self.cond.wait_for(after, 8)
                if not released:
                    self.starved_polls += 1
                    item = AgentPollResponse(stop=True)
            if isinstance(item, Exception):
                raise item
            return httpx.Response(200, json=item.model_dump(mode="json"))
        if req.key == "POST /agent/turn-end":
            with self.cond:
                answer = self.turn_end_script.pop(0) if self.turn_end_script else TurnEndResponse(action="idle")
            return httpx.Response(200, json=answer.model_dump(mode="json"))
        if req.path in ("/agent/shared/cmd-start", "/agent/shared/cmd-end"):
            return httpx.Response(200, json={"recorded": 1})
        if req.path in ("/agent/wake-ack", "/agent/events", "/agent/heartbeat", "/agent/failed"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"detail": f"unexpected route {req.key}"})


@pytest.fixture
def server() -> Iterator[FakeAgentServer]:
    fake = FakeAgentServer()
    yield fake
    assert fake.bad_auth == [], "every /agent/* call must carry 'Authorization: Bearer <agent token>'"
    assert fake.starved_polls == 0, "the wrapper/supervisor polled more often than the test scripted"


def make_post(post_id: int, author: str = "user", body: str = "Solve the thing", ts: str = POST_TS) -> PostView:
    return PostView(id=post_id, author=author, body=body, created_at=ts)


def make_dm(dm_id: int, body: str, agent: str = "heron") -> DirectMessageView:
    return DirectMessageView(
        id=dm_id, agent_name=agent, direction="user_to_agent", body=body, delivered=False, created_at=POST_TS
    )


def make_wake(wake_seq: int = 1, **kwargs: Any) -> WakePayload:
    kwargs.setdefault("reason", "user_post")
    kwargs.setdefault("posts", [make_post(1)])
    return WakePayload(wake_seq=wake_seq, **kwargs)


def chat_reply(text: str) -> dict[str, Any]:
    return {
        "output": {"role": "assistant", "content": text},
        "usage": {"input_tokens": 10, "output_tokens": 2},
        "model": "scripted",
        "status": "completed",
    }


def chat_bash(command: str, call_id: str = "call-1") -> dict[str, Any]:
    args = json.dumps({"command": command})
    call = {"id": call_id, "type": "function", "function": {"name": "bash", "arguments": args}}
    return {
        "output": {"role": "assistant", "content": "", "tool_calls": [call]},
        "usage": {"input_tokens": 10, "output_tokens": 2},
        "model": "scripted",
        "status": "completed",
    }


@dataclass
class Gate:
    """Holds one scripted model call open until the test releases it."""

    response: dict[str, Any]
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)


class ScriptedModel:
    def __init__(self, server: FakeAgentServer, *steps: dict[str, Any] | Gate | BaseException) -> None:
        self.server = server
        self.steps = list(steps)
        self.seen_items: list[list[dict[str, Any]]] = []
        self.unexpected_calls = 0
        self.agent: Agent | None = None

    def attach(self, agent: Agent) -> ScriptedModel:
        self.agent = agent
        agent.call_model = self  # type: ignore[method-assign,assignment]
        return self

    def __call__(self) -> dict[str, Any]:
        assert self.agent is not None
        self.server.mark("MODEL")
        self.seen_items.append(json.loads(json.dumps(self.agent.items)))
        if not self.steps:
            self.unexpected_calls += 1
            raise AssertionError("the wrapper made an unscripted model call")
        step = self.steps.pop(0)
        if isinstance(step, Gate):
            step.entered.set()
            assert step.release.wait(8), "test never released the model gate"
            step = step.response
        if isinstance(step, BaseException):
            raise step
        return step


def user_texts(items: list[dict[str, Any]]) -> list[str]:
    return [
        i["content"]
        for i in items
        if i.get("role") == "user"
        and isinstance(i.get("content"), str)
        and not i["content"].startswith("[harness] turn ")
    ]


class RunningWrapper:
    def __init__(self, agent: BoardAgent, **kwargs: Any) -> None:
        kwargs.setdefault("sleep", lambda _s: None)
        self.result: list[int] = []
        self.error: list[BaseException] = []

        def target() -> None:
            try:
                self.result.append(run_wrapper(agent, **kwargs))
            except BaseException as exc:  # surfaced by finish()
                self.error.append(exc)

        self.thread = threading.Thread(target=target, daemon=True, name="wrapper-under-test")
        self.thread.start()

    def finish(self, timeout: float = 15.0) -> int:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "run_wrapper did not return after the stop poll"
        if self.error:
            raise self.error[0]
        return self.result[0]


@dataclass
class Rig:
    agent: BoardAgent
    server: FakeAgentServer
    root: Path
    shared: Path

    def model(self, *steps: dict[str, Any] | Gate | BaseException) -> ScriptedModel:
        return ScriptedModel(self.server, *steps).attach(self.agent)

    def run(self, **kwargs: Any) -> RunningWrapper:
        return RunningWrapper(self.agent, **kwargs)

    def harness_log(self) -> str:
        path = self.root / "log" / "harness.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""


def resolved(alias: str, effort: str | None = None) -> ResolvedAgentModel:
    return load_catalog().resolve(alias, effort)


@pytest.fixture
def rig(tmp_path: Path, server: FakeAgentServer, monkeypatch: pytest.MonkeyPatch) -> Rig:
    monkeypatch.delenv("BOARD_PROXY_TOKEN", raising=False)
    root = tmp_path / "freehand"
    shared = tmp_path / "shared"
    shared.mkdir()
    root.mkdir()
    write_freehand_session(
        root,
        resolved("gemini"),
        agent_name="heron",
        other_names=["cedar"],
        server_url=SERVER_URL,
        token=TOKEN,
        shared_dir=shared,
    )
    agent = BoardAgent(root, server_url=SERVER_URL, token=TOKEN, transport=server.transport, shared_dir=shared)
    return Rig(agent, server, root, shared)


# =====================================================================================================
# 4a. Wrapper: structure, generated config
# =====================================================================================================


class TestBoardAgentStructure:
    def test_subclasses_freehands_agent_from_the_installed_package(self) -> None:
        assert issubclass(BoardAgent, Agent)
        assert BoardAgent.__mro__[1] is Agent
        assert Agent.__module__ == "freehand.runtime.agent"

    def test_status_line_is_the_extension_seam_and_the_loop_is_not_reimplemented(self) -> None:
        own = set(vars(BoardAgent))
        assert "status_line" in own
        for method in (
            "run_turn", "call_model", "submit", "cancel", "queue_message", "interrupted", "tool_bash",
            "save_transcript", "load_transcript_if_edited", "account", "load_config", "load_prompt",
        ):  # fmt: skip
            assert method not in own, f"BoardAgent must not override Freehand's {method}()"

    def test_hooks_and_observer_are_wired_through_freehands_public_attributes(self, rig: Rig) -> None:
        assert callable(rig.agent.pre_bash_hook)
        assert callable(rig.agent.post_bash_hook)
        assert callable(rig.agent.observer)

    def test_constructing_the_agent_makes_no_network_calls(self, rig: Rig) -> None:
        assert rig.server.requests == []


def base_config(model: ResolvedAgentModel, **kwargs: Any) -> dict[str, Any]:
    return build_freehand_config(model, server_url=SERVER_URL, token=TOKEN, **kwargs)


class TestGeneratedConfig:
    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_anthropic_agent_config(self, effort: str) -> None:
        cfg = base_config(resolved("opus", effort))
        assert cfg["provider"] == "anthropic"
        assert cfg["model"] == "claude-opus-5-5"
        assert cfg["api_base"] == f"{SERVER_URL}/proxy/{TOKEN}"
        assert cfg["api_key_env"] == "BOARD_PROXY_TOKEN"
        assert cfg["auth"] == "api_key"
        assert cfg["reasoning_effort"] == effort

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
    def test_gemini_agent_config(self, effort: str) -> None:
        cfg = base_config(resolved("gemini", effort))
        assert cfg["provider"] == "openai-chat"
        assert cfg["model"] == "gemini-4-neon"
        assert cfg["api_base"] == f"{SERVER_URL}/proxy/{TOKEN}"
        assert cfg["auth"] == "none"
        assert cfg["api_key_env"] is None
        assert cfg["reasoning_effort"] == effort
        assert cfg.get("request_extra") is None
        assert cfg.get("send_reasoning") in (None, "auto")

    @pytest.mark.parametrize("alias", ["gpt-6.1", "gpt-6.2"])
    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
    def test_openrouter_agent_config(self, alias: str, effort: str) -> None:
        model = resolved(alias, effort)
        cfg = base_config(model)
        assert cfg["provider"] == "openai-chat"
        assert cfg["model"] == model.model_id
        assert cfg["model"].startswith("openai/")
        assert cfg["api_base"] == f"{SERVER_URL}/proxy/{TOKEN}"
        assert cfg["auth"] == "none"
        assert cfg["api_key_env"] is None
        assert cfg["send_reasoning"] is True
        assert cfg["reasoning_effort"] is None
        assert cfg["request_extra"] == {"reasoning": {"effort": effort}}

    def test_openrouter_effort_is_sent_exactly_once(self) -> None:
        cfg = base_config(resolved("gpt-6.1", "xhigh"))
        assert json.dumps(cfg).count("xhigh") == 1

    @pytest.mark.parametrize("alias", ["opus", "gemini", "gpt-6.1"])
    def test_every_route_pins_bounded_retries_and_removes_freehands_default_limits(self, alias: str) -> None:
        cfg = base_config(resolved(alias))
        assert cfg["unbounded_connection_retries"] is False
        assert cfg["retry_budget_s"] == 60
        assert "max_turns" in cfg and cfg["max_turns"] is None
        assert "max_cost_usd" in cfg and cfg["max_cost_usd"] is None

    @pytest.mark.parametrize("alias", ["opus", "gemini", "gpt-6.2"])
    def test_status_line_stays_on_because_the_board_segment_rides_on_it(self, alias: str) -> None:
        assert base_config(resolved(alias))["status_line"] is True

    def test_workdir_is_the_shared_folder_and_context_window_comes_from_the_catalog(self) -> None:
        model = resolved("gemini")
        cfg = base_config(model, shared_dir="/shared")
        assert cfg["workdir"] == "/shared"
        assert cfg["context_window"] == model.context_window
        assert base_config(model, shared_dir="/tmp/elsewhere")["workdir"] == "/tmp/elsewhere"

    @pytest.mark.parametrize("server_url", [f"{SERVER_URL}/", f"{SERVER_URL}//"])
    def test_trailing_slashes_on_the_server_url_do_not_double_up(self, server_url: str) -> None:
        cfg = build_freehand_config(resolved("gemini"), server_url=server_url, token=TOKEN)
        assert cfg["api_base"] == f"{SERVER_URL}/proxy/{TOKEN}"

    def test_the_agent_token_is_the_only_secret_in_the_config_and_no_provider_key_name_leaks(self) -> None:
        text = json.dumps(base_config(resolved("opus")))
        assert text.count(TOKEN) == 1
        for key_env in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
            assert key_env not in text

    def test_config_is_json_serialisable_for_every_catalog_model(self) -> None:
        for spec in load_catalog().specs:
            json.dumps(base_config(resolved(spec.key)))


class TestWriteFreehandSession:
    def test_writes_config_json_and_prompt_md_and_nothing_that_would_start_a_run(self, rig: Rig) -> None:
        names = {p.name for p in rig.root.iterdir()}
        assert {"config.json", "prompt.md"} <= names
        assert "task.md" not in names
        assert "transcript.json" not in names
        cfg = json.loads((rig.root / "config.json").read_text())
        assert cfg == base_config(resolved("gemini"), shared_dir=str(rig.shared))

    def test_prompt_file_is_the_patched_prompt_with_freehand_placeholders_unexpanded(self, rig: Rig) -> None:
        text = (rig.root / "prompt.md").read_text()
        assert text.rstrip() == build_agent_prompt("heron", ["cedar"]).rstrip()
        assert "{transcript_path}" in text and "{image_part}" in text

    def test_rewriting_on_restart_never_touches_transcript_or_state(self, rig: Rig) -> None:
        (rig.root / ".state").mkdir(exist_ok=True)
        transcript = rig.root / "transcript.json"
        transcript.write_bytes(b'{"items": [{"role": "user", "content": "memory"}]}')
        meta = rig.root / ".state" / "meta.json"
        meta.write_text('{"turn": 9}')
        before = (transcript.read_bytes(), meta.read_bytes())
        write_freehand_session(
            rig.root,
            resolved("gemini"),
            agent_name="heron",
            other_names=["cedar"],
            server_url=SERVER_URL,
            token=TOKEN,
            shared_dir=rig.shared,
        )
        assert (transcript.read_bytes(), meta.read_bytes()) == before

    def test_freehand_effective_config_after_its_own_merge_with_defaults(self, rig: Rig) -> None:
        agent = Agent(rig.root)
        agent.load_config()
        assert agent.cfg["unbounded_connection_retries"] is False
        assert agent.cfg["retry_budget_s"] == 60
        assert agent.cfg["max_turns"] is None
        assert agent.cfg["max_cost_usd"] is None
        assert agent.cfg["workdir"] == str(rig.shared)
        assert agent.cfg["status_line"] is True

    def test_freehand_default_max_turns_would_have_been_a_silent_cap(self) -> None:
        # Control: omitting the key would leave Freehand's default of 1000 turns per run.
        assert freehand_agent.DEFAULT_CONFIG["max_turns"] == 1000
        assert freehand_agent.DEFAULT_CONFIG["unbounded_connection_retries"] is True

    def test_anthropic_agent_gets_the_placeholder_key_from_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "fh-anthropic"
        root.mkdir()
        write_freehand_session(
            root, resolved("opus"), agent_name="heron", other_names=["cedar"], server_url=SERVER_URL, token=TOKEN
        )
        monkeypatch.setenv("BOARD_PROXY_TOKEN", TOKEN)
        agent = Agent(root)
        agent.start()
        assert agent.provider.name == "anthropic"
        assert agent.credentials() == (TOKEN, "api_key")

    @pytest.mark.parametrize("alias", ["gemini", "gpt-6.1"])
    def test_chat_agents_send_no_credential_even_if_the_token_env_is_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias: str
    ) -> None:
        root = tmp_path / "fh-chat"
        root.mkdir()
        write_freehand_session(
            root, resolved(alias), agent_name="heron", other_names=["cedar"], server_url=SERVER_URL, token=TOKEN
        )
        monkeypatch.setenv("BOARD_PROXY_TOKEN", TOKEN)
        monkeypatch.setenv("OPENAI_API_KEY", "should-never-be-used")
        agent = Agent(root)
        agent.start()
        assert agent.provider.name == "openai-chat"
        assert agent.credentials() == (None, "none")


# =====================================================================================================
# 4b. Wrapper: per-turn status line cache
# =====================================================================================================


def status(board: str, shared: str = "", seen: int = 0, seq: int = 0) -> StatusLineResponse:
    return StatusLineResponse(
        board_segment=board, shared_segment=shared, last_seen_board_post_id=seen, last_status_shared_seq=seq
    )


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(freehand_agent, "now", lambda: 1_000.0)


class TestStatusLineCaching:
    def test_two_calls_in_one_turn_fetch_once_and_return_the_same_string(
        self, rig: Rig, frozen_clock: None
    ) -> None:
        rig.server.status_script = [
            status("board: 2 unread (heron, user), 1 mentions you", "shared: 1 changed (plan.md by heron)"),
            status("board: 0 unread"),
        ]
        rig.agent.meta.update(turn=3, t0=1_000.0)
        first = rig.agent.status_line()
        second = rig.agent.status_line()
        assert first == second
        assert rig.server.count("GET /agent/status-line") == 1
        assert first.endswith(" | board: 2 unread (heron, user), 1 mentions you | shared: 1 changed (plan.md by heron)")

    def test_advancing_the_turn_triggers_a_fresh_fetch(self, rig: Rig, frozen_clock: None) -> None:
        rig.server.status_script = [status("board: 2 unread (heron, user), 1 mentions you"), status("board: 0 unread")]
        rig.agent.meta.update(turn=3, t0=1_000.0)
        turn3 = rig.agent.status_line()
        rig.agent.meta["turn"] = 4
        turn4 = rig.agent.status_line()
        again = rig.agent.status_line()
        assert rig.server.count("GET /agent/status-line") == 2
        assert turn4 == again
        assert turn4 != turn3
        assert "turn 4" in turn4 and "turn 3" in turn3
        assert turn4.endswith(" | board: 0 unread")
        assert "mentions you" not in turn4

    def test_line_starts_with_freehands_own_status_line(self, rig: Rig, frozen_clock: None) -> None:
        rig.agent.meta.update(turn=3, t0=1_000.0)
        base = Agent.status_line(rig.agent)
        assert base.startswith("[harness] turn 3 | ")
        line = rig.agent.status_line()
        assert line.startswith(base)
        assert line == f"{base} | board: 0 unread"

    def test_fetch_sends_the_agent_bearer_token_on_the_documented_route(self, rig: Rig) -> None:
        rig.agent.meta["turn"] = 1
        rig.agent.status_line()
        (req,) = rig.server.requests
        assert (req.method, req.path) == ("GET", "/agent/status-line")
        assert req.headers["authorization"] == f"Bearer {TOKEN}"

    def test_server_errors_do_not_crash_the_turn(self, rig: Rig, frozen_clock: None) -> None:
        rig.server.failures["GET /agent/status-line"] = 500
        rig.agent.meta.update(turn=5, t0=1_000.0)
        base = Agent.status_line(rig.agent)
        line = rig.agent.status_line()
        assert line.startswith(base)
        assert "\n" not in line

    def test_timeouts_do_not_crash_the_turn(self, rig: Rig) -> None:
        rig.server.failures["GET /agent/status-line"] = httpx.ReadTimeout("slow")
        rig.agent.meta["turn"] = 5
        assert rig.agent.status_line().startswith("[harness] turn 5")

    def test_real_freehand_loop_calls_status_line_twice_per_model_call_but_the_server_sees_one_fetch(
        self, rig: Rig
    ) -> None:
        rig.server.status_script = [status("board: 1 unread (user)", seen=3), status("board: 0 unread", seen=4)]
        rig.model(chat_bash("true"), chat_reply("done"))
        rig.agent.start()
        freehand_calls: list[int] = []
        real_status_line = rig.agent.status_line

        def counting() -> str:
            freehand_calls.append(rig.agent.meta["turn"])
            return real_status_line()

        rig.agent.status_line = counting  # type: ignore[method-assign]
        assert rig.agent.submit("go") == ("replied", "done")
        assert freehand_calls == [1, 1, 2, 2], "Freehand calls status_line() twice per model call"
        assert rig.server.count("GET /agent/status-line") == 2
        notes = [
            i["content"]
            for i in rig.agent.items
            if i.get("role") == "user" and str(i.get("content")).startswith("[harness] turn ")
        ]
        assert len(notes) == 2
        assert notes[0].endswith("| board: 1 unread (user)")
        assert notes[1].endswith("| board: 0 unread")


# =====================================================================================================
# 4c. Wrapper: bash hooks, observer, scrubbing
# =====================================================================================================


class TestBashHooks:
    def test_pre_hook_reports_command_start_and_never_blocks_the_command(self, rig: Rig) -> None:
        blocked = rig.agent.pre_bash_hook("echo hi")
        assert blocked is None
        (start,) = [CommandStartRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-start")]
        assert start.cmd_id
        assert isinstance(start.started_mono, float)

    def test_post_hook_reports_created_modified_and_deleted_paths_relative_to_shared(self, rig: Rig) -> None:
        put(rig.shared, "modify.txt", "old")
        put(rig.shared, "delete.txt", "x")
        os.utime(rig.shared / "modify.txt", ns=(1_000_000_000, 1_000_000_000))
        rig.agent.pre_bash_hook("make stuff")
        put(rig.shared, "sub/created.txt", "new")
        (rig.shared / "modify.txt").write_text("newer")
        os.utime(rig.shared / "modify.txt", ns=(5_000_000_000, 5_000_000_000))
        (rig.shared / "delete.txt").unlink()
        put(rig.shared, "node_modules/x/index.js", "ignored")
        put(rig.shared, ".git/index", "ignored")
        (rig.shared / "alias.txt").symlink_to("modify.txt")
        rig.agent.post_bash_hook("make stuff", 0, 0.25)

        (start,) = [CommandStartRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-start")]
        (end,) = [CommandEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-end")]
        assert end.cmd_id == start.cmd_id
        assert end.changed_paths == ["modify.txt", "sub/created.txt"]
        assert end.deleted_paths == ["delete.txt"]
        assert end.exit_code == 0
        assert end.ended_mono >= start.started_mono

    def test_exit_code_is_reported(self, rig: Rig) -> None:
        rig.agent.pre_bash_hook("false")
        rig.agent.post_bash_hook("false", 3, 0.1)
        (end,) = [CommandEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-end")]
        assert end.exit_code == 3

    def test_command_that_changes_nothing_still_reports_an_empty_window(self, rig: Rig) -> None:
        put(rig.shared, "stable.txt")
        rig.agent.pre_bash_hook("ls")
        rig.agent.post_bash_hook("ls", 0, 0.01)
        (end,) = [CommandEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-end")]
        assert end.changed_paths == [] and end.deleted_paths == []

    def test_each_command_gets_its_own_id_and_windows_do_not_bleed_together(self, rig: Rig) -> None:
        rig.agent.pre_bash_hook("one")
        put(rig.shared, "first.txt")
        rig.agent.post_bash_hook("one", 0, 0.1)
        rig.agent.pre_bash_hook("two")
        put(rig.shared, "second.txt")
        rig.agent.post_bash_hook("two", 0, 0.1)
        starts = [CommandStartRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-start")]
        ends = [CommandEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-end")]
        assert len({s.cmd_id for s in starts}) == 2
        assert [e.cmd_id for e in ends] == [s.cmd_id for s in starts]
        assert [e.changed_paths for e in ends] == [["first.txt"], ["second.txt"]]

    def test_server_failure_on_cmd_start_does_not_block_or_raise(self, rig: Rig) -> None:
        rig.server.failures["POST /agent/shared/cmd-start"] = 500
        assert rig.agent.pre_bash_hook("echo hi") is None

    def test_connection_failure_on_cmd_start_does_not_block_or_raise(self, rig: Rig) -> None:
        rig.server.failures["POST /agent/shared/cmd-start"] = httpx.ConnectError("down")
        assert rig.agent.pre_bash_hook("echo hi") is None

    def test_server_failure_on_cmd_end_does_not_raise(self, rig: Rig) -> None:
        rig.agent.pre_bash_hook("x")
        rig.server.failures["POST /agent/shared/cmd-end"] = 503
        rig.agent.post_bash_hook("x", 0, 0.1)

    def test_post_hook_without_a_matching_pre_hook_does_not_crash(self, rig: Rig) -> None:
        rig.agent.post_bash_hook("orphan", 0, 0.1)

    def test_real_bash_command_inside_a_real_freehand_turn_is_bracketed_by_the_hooks(self, rig: Rig) -> None:
        put(rig.shared, "old.txt", "old")
        rig.server.status_script = [status("board: 0 unread", seen=2)]
        rig.model(chat_bash("echo created > made.txt && rm old.txt"), chat_reply("ok"))
        rig.agent.start()
        assert rig.agent.submit("go") == ("replied", "ok")
        timeline = rig.server.timeline
        assert timeline.index("POST /agent/shared/cmd-start") < timeline.index("POST /agent/shared/cmd-end")
        (end,) = [CommandEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-end")]
        assert end.changed_paths == ["made.txt"]
        assert end.deleted_paths == ["old.txt"]
        assert end.exit_code == 0


class TestObserverAndScrubbing:
    def tool_start(self, command: str, description: str) -> dict[str, Any]:
        return {"name": "bash", "args": {"command": command, "description": description}, "output": None}

    def test_observer_forwards_the_plain_language_description_to_the_server(self, rig: Rig) -> None:
        rig.agent.observe("tool_start", **self.tool_start("ls -la", "List the shared folder"))
        rig.server.wait_for_count("POST /agent/events", 1)
        (body,) = rig.server.bodies("POST /agent/events")
        assert isinstance(body, dict)
        assert "List the shared folder" in json.dumps(body)

    def test_events_never_contain_the_proxy_token_in_url_or_raw_form(self, rig: Rig) -> None:
        command = f"curl {SECRET_PROXY_URL} -H 'x-api-key: {TOKEN}'"
        rig.agent.observe("tool_start", **self.tool_start(command, f"Call {SECRET_PROXY_URL}"))
        rig.server.wait_for_count("POST /agent/events", 1)
        payload = json.dumps(rig.server.bodies("POST /agent/events"))
        assert TOKEN not in payload
        assert "/proxy/[REDACTED]/" in payload or "[REDACTED]" in payload

    def test_harness_log_and_stderr_never_contain_the_token(
        self, rig: Rig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rig.agent.log(f"model call failed talking to {SECRET_PROXY_URL}; token={TOKEN}")
        log = rig.harness_log()
        assert "model call failed" in log
        assert TOKEN not in log
        assert "/proxy/[REDACTED]/" in log
        assert TOKEN not in capsys.readouterr().err

    def test_token_scrubbing_never_rewrites_transcript_json_on_disk(self, rig: Rig) -> None:
        seed = Agent(rig.root)
        seed.items = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": f"I will call {SECRET_PROXY_URL} now"},
        ]
        seed.save_transcript()
        seed.save_meta()
        transcript = rig.root / "transcript.json"
        before = hashlib.sha256(transcript.read_bytes()).hexdigest()
        assert TOKEN.encode() in transcript.read_bytes()

        rig.agent.log(f"url {SECRET_PROXY_URL}")
        rig.agent.observe("tool_start", **self.tool_start(f"echo {SECRET_PROXY_URL}", "Echo the url"))
        rig.agent.observe("log", message=f"raw {TOKEN}")
        rig.server.push_poll(stop=True)
        assert rig.run().finish() == 0

        assert hashlib.sha256(transcript.read_bytes()).hexdigest() == before
        assert TOKEN.encode() in transcript.read_bytes()

    def test_token_in_a_tool_result_stays_in_the_transcript_and_freehand_sees_no_external_edit(
        self, rig: Rig
    ) -> None:
        rig.model(chat_bash(f"echo {SECRET_PROXY_URL}"), chat_reply("done"))
        rig.server.push_wake(1)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0

        raw = (rig.root / "transcript.json").read_bytes()
        assert TOKEN.encode() in raw, "Freehand's transcript must keep the exact bytes it wrote"
        assert hashlib.sha256(raw).hexdigest() == rig.agent.transcript_sha
        assert rig.agent.meta["transcript_edits"] == 0
        assert TOKEN not in rig.harness_log()
        assert TOKEN not in json.dumps(rig.server.bodies("POST /agent/events"))


# =====================================================================================================
# 4d. Wrapper: the poll loop
# =====================================================================================================


class TestWrapperHeartbeat:
    def test_sends_a_heartbeat_with_both_clocks_before_the_first_poll(self, rig: Rig) -> None:
        rig.server.push_poll(stop=True)
        code = rig.run(monotonic=lambda: 1234.5, wall=lambda: 1_700_000_000.25).finish()
        assert code == 0
        keys = [r.key for r in rig.server.requests]
        assert "POST /agent/heartbeat" in keys
        assert keys.index("POST /agent/heartbeat") < keys.index("GET /agent/poll")
        assert rig.server.bodies("POST /agent/heartbeat")[0] == {"mono": 1234.5, "wall": 1_700_000_000.25}


class TestWrapperTurnLifecycle:
    def test_wake_is_acknowledged_before_the_first_model_call_then_turn_end_is_reported(self, rig: Rig) -> None:
        rig.server.status_script = [status("board: 0 unread", seen=1)]
        model = rig.model(chat_reply("Nothing to add."))
        rig.server.push_wake(7)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0

        timeline = rig.server.timeline
        assert timeline.index("POST /agent/wake-ack") < timeline.index("MODEL") < timeline.index("POST /agent/turn-end")
        assert rig.server.bodies("POST /agent/wake-ack") == [{"wake_seq": 7}]
        (end,) = [TurnEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/turn-end")]
        assert end.reply_text == "Nothing to add."
        assert model.unexpected_calls == 0

    def test_turn_end_reports_the_last_status_line_cursor_the_agent_was_shown(self, rig: Rig) -> None:
        rig.server.status_script = [status("board: 1 unread (user)", seen=40), status("board: 0 unread", seen=42)]
        rig.model(chat_bash("true"), chat_reply("ok"))
        rig.server.push_wake(1)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        (end,) = [TurnEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/turn-end")]
        assert end.last_seen_post_id == 42

    def test_wake_posts_are_rendered_like_board_read_and_other_unread_count_is_stated(self, rig: Rig) -> None:
        wake = make_wake(
            1,
            posts=[make_post(1, "user", "Solve the thing"), make_post(4, "cedar", "@heron thoughts?")],
            other_unread_count=17,
        )
        model = rig.model(chat_reply("ok"))
        rig.server.push_poll(wake=wake)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        text = "\n".join(user_texts(model.seen_items[0]))
        assert f"#1 user {POST_TS}\nSolve the thing" in text
        assert f"#4 cedar {POST_TS}\n@heron thoughts?" in text
        assert text.index("#1 user") < text.index("#4 cedar")
        assert re.search(r"\b17\b[^\n]*unread|unread[^\n]*\b17\b", text, re.I)

    def test_no_other_unread_sentence_when_the_backlog_is_empty(self, rig: Rig) -> None:
        model = rig.model(chat_reply("ok"))
        rig.server.push_wake(1, other_unread_count=0)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        assert "unread" not in "\n".join(user_texts(model.seen_items[0])).lower()

    def test_stall_nudge_text_is_delivered_verbatim(self, rig: Rig) -> None:
        nudge = "Everyone is idle. You have 4 unread posts."
        model = rig.model(chat_reply("ok"))
        rig.server.push_poll(wake=make_wake(1, reason="stall_nudge", posts=[], nudge_text=nudge, other_unread_count=4))
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        assert nudge in "\n".join(user_texts(model.seen_items[0]))

    def test_direct_message_wake_delivers_the_message_body(self, rig: Rig) -> None:
        model = rig.model(chat_reply("ok"))
        wake = make_wake(1, reason="dm", posts=[], direct_messages=[make_dm(9, "Please re-run the benchmark")])
        rig.server.push_poll(wake=wake)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        assert "Please re-run the benchmark" in "\n".join(user_texts(model.seen_items[0]))

    def test_continue_answer_acks_the_new_wake_and_starts_the_next_turn_without_polling(self, rig: Rig) -> None:
        rig.server.turn_end_script.extend(
            [
                TurnEndResponse(
                    action="continue",
                    wake=make_wake(8, posts=[make_post(2, "cedar", "@heron late arrival")], other_unread_count=0),
                ),
                TurnEndResponse(action="idle"),
            ]
        )
        model = rig.model(chat_reply("first"), chat_reply("second"))
        rig.server.push_wake(7)
        rig.server.push_stop(after_turn_ends=2)
        assert rig.run().finish() == 0

        labels = [lbl for lbl in rig.server.timeline if lbl in {"POST /agent/wake-ack", "POST /agent/turn-end", "MODEL"}]
        assert labels == [
            "POST /agent/wake-ack", "MODEL", "POST /agent/turn-end",
            "POST /agent/wake-ack", "MODEL", "POST /agent/turn-end",
        ]  # fmt: skip
        assert [b["wake_seq"] for b in rig.server.bodies("POST /agent/wake-ack")] == [7, 8]
        assert "@heron late arrival" in "\n".join(user_texts(model.seen_items[1]))
        assert [TurnEndRequest.model_validate(b).reply_text for b in rig.server.bodies("POST /agent/turn-end")] == [
            "first",
            "second",
        ]

    def test_paused_answer_returns_to_idle_polling_without_another_turn(self, rig: Rig) -> None:
        rig.server.turn_end_script.append(TurnEndResponse(action="paused"))
        model = rig.model(chat_reply("ok"))
        rig.server.push_wake(1)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        assert len(model.seen_items) == 1
        assert rig.server.count("POST /agent/turn-end") == 1

    def test_second_wake_after_idle_runs_a_second_turn_with_memory_of_the_first(self, rig: Rig) -> None:
        model = rig.model(chat_reply("one"), chat_reply("two"))
        rig.server.push_wake(1)
        rig.server.push_wake(2, posts=[make_post(5, "cedar", "second ping")], after=rig.server.turn_ends(1))
        rig.server.push_stop(after_turn_ends=2)
        assert rig.run().finish() == 0
        second = "\n".join(user_texts(model.seen_items[1]))
        assert "Solve the thing" in second and "second ping" in second

    def test_stop_poll_exits_zero_and_makes_no_model_calls(self, rig: Rig) -> None:
        model = rig.model()
        rig.server.push_poll(stop=True)
        assert rig.run().finish() == 0
        assert model.seen_items == []
        assert rig.server.count("POST /agent/turn-end") == 0
        assert rig.server.count("POST /agent/failed") == 0

    def test_empty_polls_are_harmless(self, rig: Rig) -> None:
        rig.server.push_poll()
        rig.server.push_poll()
        rig.server.push_poll(stop=True)
        assert rig.run().finish() == 0
        assert rig.server.count("GET /agent/poll") == 3


class TestMidTurnDirectMessages:
    def test_dm_in_a_poll_during_a_turn_is_queued_into_the_running_turn(self, rig: Rig) -> None:
        gate = Gate(chat_bash("true"))
        model = rig.model(gate, chat_reply("saw it"))
        queued: list[str] = []
        original = rig.agent.queue_message

        def spy(text: str, images: Any = None) -> None:
            queued.append(text)
            original(text, images)

        rig.agent.queue_message = spy  # type: ignore[method-assign]
        rig.server.push_wake(1)
        run = rig.run()
        assert gate.entered.wait(8)

        rig.server.push_poll(queued_dms=[make_dm(3, "please also check the docs")])
        rig.server.push_poll()
        rig.server.wait_for_count("GET /agent/poll", 3)
        assert len(queued) == 1 and "please also check the docs" in queued[0]
        gate.release.set()
        rig.server.wait_for_count("POST /agent/turn-end", 1)
        rig.server.push_poll(stop=True)
        assert run.finish() == 0

        assert any("please also check the docs" in t for t in user_texts(model.seen_items[1]))
        assert rig.server.count("POST /agent/turn-end") == 1

    def test_several_dms_in_one_poll_arrive_in_order(self, rig: Rig) -> None:
        gate = Gate(chat_bash("true"))
        model = rig.model(gate, chat_reply("ok"))
        rig.server.push_wake(1)
        run = rig.run()
        assert gate.entered.wait(8)
        rig.server.push_poll(queued_dms=[make_dm(3, "first message"), make_dm(4, "second message")])
        rig.server.push_poll()
        rig.server.wait_for_count("GET /agent/poll", 3)
        gate.release.set()
        rig.server.wait_for_count("POST /agent/turn-end", 1)
        rig.server.push_poll(stop=True)
        assert run.finish() == 0
        text = "\n".join(user_texts(model.seen_items[1]))
        assert text.index("first message") < text.index("second message")

    def test_the_running_turn_is_not_cancelled_by_a_queued_dm(self, rig: Rig) -> None:
        gate = Gate(chat_reply("finished normally"))
        rig.model(gate)
        cancelled: list[bool] = []
        original = rig.agent.cancel
        rig.agent.cancel = lambda: (cancelled.append(True), original())[1]  # type: ignore[method-assign]
        rig.server.push_wake(1)
        run = rig.run()
        assert gate.entered.wait(8)
        rig.server.push_poll(queued_dms=[make_dm(3, "fyi")])
        rig.server.push_poll()
        rig.server.wait_for_count("GET /agent/poll", 3)
        gate.release.set()
        rig.server.wait_for_count("POST /agent/turn-end", 1)
        assert cancelled == [], "a queued DM must never cancel the running turn"
        rig.server.push_poll(stop=True)
        assert run.finish() == 0
        (end,) = [TurnEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/turn-end")]
        assert end.reply_text == "finished normally"


@dataclass
class Spy:
    calls: list[str] = field(default_factory=list)
    events: dict[str, threading.Event] = field(default_factory=lambda: {"cancel": threading.Event(), "interrupted": threading.Event()})


def spy_on_freehand_control(agent: BoardAgent) -> Spy:
    spy = Spy()
    for name in ("cancel", "interrupted"):
        original = getattr(agent, name)

        def wrapped(*a: Any, _orig: Callable[..., Any] = original, _name: str = name, **k: Any) -> Any:
            spy.calls.append(_name)
            try:
                return _orig(*a, **k)
            finally:
                spy.events[_name].set()

        setattr(agent, name, wrapped)
    return spy


class TestCancelAndStop:
    def test_cancel_signal_kills_the_running_command_and_marks_the_turn_interrupted(self, rig: Rig) -> None:
        spy = spy_on_freehand_control(rig.agent)
        rig.model(chat_bash("sleep 60"), chat_reply("after the interrupt"))
        rig.server.push_wake(1)
        run = rig.run()
        rig.server.wait_for_count("POST /agent/shared/cmd-start", 1)

        started = time.monotonic()
        rig.server.push_poll(cancel=True)
        assert spy.events["interrupted"].wait(10), "cancel must be followed by Freehand's interrupted()"
        assert time.monotonic() - started < 10, "the 60s sleep must be killed, not waited for"
        assert spy.calls == ["cancel", "interrupted"]

        rig.server.push_wake(2, posts=[make_post(2, "user", "carry on")])
        rig.server.push_stop(after_turn_ends=1)
        assert run.finish() == 0

        # No turn-end for the interrupted turn: the server already owns that idle transition.
        replies = [TurnEndRequest.model_validate(b).reply_text for b in rig.server.bodies("POST /agent/turn-end")]
        assert replies == ["after the interrupt"]
        assert rig.server.count("POST /agent/failed") == 0

    def test_interrupt_is_recorded_in_the_transcript_and_open_tool_calls_are_closed(self, rig: Rig) -> None:
        rig.model(chat_bash("sleep 60", call_id="call-sleep"))
        rig.server.push_wake(1)
        run = rig.run()
        rig.server.wait_for_count("POST /agent/shared/cmd-start", 1)
        rig.server.push_poll(cancel=True)
        rig.server.push_poll(stop=True)
        assert run.finish() == 0  # run_wrapper returns only after the turn thread has fully unwound

        items = json.loads((rig.root / "transcript.json").read_text())["items"]
        results = [i for i in items if i.get("role") == "tool"]
        assert [r["tool_call_id"] for r in results] == ["call-sleep"]
        assert "interrupted by the user" in results[0]["content"]
        assert any(
            json.loads(line)["kind"] == "interrupt"
            for line in (rig.root / "log" / "journal.jsonl").read_text().splitlines()
        )

    def test_a_command_killed_by_cancel_still_closes_its_shared_attribution_window(self, rig: Rig) -> None:
        rig.model(chat_bash("echo partial > half.txt; sleep 60"))
        rig.server.push_wake(1)
        run = rig.run()
        rig.server.wait_for_count("POST /agent/shared/cmd-start", 1)
        rig.server.push_poll(cancel=True)
        rig.server.wait_for_count("POST /agent/shared/cmd-end", 1)
        rig.server.push_poll(stop=True)
        assert run.finish() == 0
        (start,) = [CommandStartRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-start")]
        (end,) = [CommandEndRequest.model_validate(b) for b in rig.server.bodies("POST /agent/shared/cmd-end")]
        assert end.cmd_id == start.cmd_id

    def test_cancel_while_idle_is_a_noop_and_does_not_poison_the_next_turn(self, rig: Rig) -> None:
        spy = spy_on_freehand_control(rig.agent)
        model = rig.model(chat_reply("fine"))
        rig.server.push_poll(cancel=True)
        run = rig.run()
        rig.server.wait_for_count("GET /agent/poll", 2)  # the idle cancel has been handled
        assert spy.calls == []
        assert rig.agent.notes == []
        rig.server.push_wake(1)
        rig.server.push_stop(after_turn_ends=1)
        assert run.finish() == 0
        assert len(model.seen_items) == 1
        assert "user interrupted" not in "\n".join(user_texts(model.seen_items[0]))

    def test_a_wake_that_races_the_unwinding_of_a_cancelled_turn_waits_for_it_and_then_runs(
        self, rig: Rig
    ) -> None:
        # The server flips the agent to idle the instant it signals cancel, so the next wake can arrive while the
        # previous turn thread is still closing its tool calls. Turns must never overlap.
        model = rig.model(chat_bash("sleep 60"), chat_reply("recovered"))
        rig.server.push_wake(1)
        run = rig.run()
        rig.server.wait_for_count("POST /agent/shared/cmd-start", 1)
        rig.server.push_poll(cancel=True)
        rig.server.push_wake(2, posts=[make_post(3, "user", "try again")])
        rig.server.push_stop(after_turn_ends=1)
        assert run.finish() == 0
        assert len(model.seen_items) == 2
        second = [i["content"] for i in model.seen_items[1] if i.get("role") == "user"]
        assert any("[harness] the user interrupted your previous turn." in t for t in second)
        assert any("try again" in t for t in second)
        replies = [TurnEndRequest.model_validate(b).reply_text for b in rig.server.bodies("POST /agent/turn-end")]
        assert replies == ["recovered"]

    def test_stop_during_a_turn_cancels_it_and_exits_cleanly_with_code_zero(self, rig: Rig) -> None:
        spy = spy_on_freehand_control(rig.agent)
        rig.model(chat_bash("sleep 60"))
        rig.server.push_wake(1)
        run = rig.run()
        rig.server.wait_for_count("POST /agent/shared/cmd-start", 1)
        started = time.monotonic()
        rig.server.push_poll(stop=True)
        assert run.finish() == 0
        assert time.monotonic() - started < 10
        assert "cancel" in spy.calls
        assert rig.server.count("POST /agent/failed") == 0
        assert rig.server.count("POST /agent/turn-end") == 0


def connection_always_down(agent: Agent, attempts: list[int], cap: int | None = None) -> None:
    """Replace Freehand's one-shot sender with a dead network (mimicking the state its real preamble sets)."""

    def always_down(token: str | None, kind: str) -> dict[str, Any]:
        attempts.append(1)
        agent._response_started = False  # type: ignore[attr-defined]
        agent._req = None
        if cap is not None and len(attempts) > cap:
            raise AssertionError(f"still retrying after {cap} attempts")
        raise ConnectionResetError(f"connection reset talking to {SECRET_PROXY_URL}")

    agent._sleep = lambda _seconds: None  # type: ignore[method-assign]
    agent._send_once = always_down  # type: ignore[method-assign]


class TestFailureReporting:
    def test_control_freehands_default_config_would_retry_a_dead_connection_forever(self, tmp_path: Path) -> None:
        root = tmp_path / "default-fh"
        root.mkdir()
        (root / "config.json").write_text(json.dumps({"provider": "openai-chat", "api_base": "http://x/y"}))
        agent = Agent(root)
        agent.log_to_stderr = False
        agent.start()
        attempts: list[int] = []
        connection_always_down(agent, attempts, cap=150)
        agent.items = [agent.provider.user([{"type": "input_text", "text": "hi"}])]
        with pytest.raises(AssertionError, match="still retrying"):
            agent.run_turn()

    def test_with_the_harness_config_the_same_dead_network_ends_in_an_error_not_a_hang(self, rig: Rig) -> None:
        rig.agent.start()
        attempts: list[int] = []
        connection_always_down(rig.agent, attempts, cap=150)
        rig.agent.items = [rig.agent.provider.user([{"type": "input_text", "text": "hi"}])]
        status, text = rig.agent.run_turn()
        assert status == "error"
        assert 1 <= len(attempts) < 150
        assert "connection" in text.lower()

    def test_persistent_connection_errors_end_in_failed_not_in_an_endless_retry_loop(self, rig: Rig) -> None:
        attempts: list[int] = []
        connection_always_down(rig.agent, attempts, cap=150)
        rig.server.push_wake(1)
        rig.server.push_stop(after_failures=1)
        assert rig.run().finish() == 0

        assert 1 <= len(attempts) < 150
        (failed,) = rig.server.bodies("POST /agent/failed")
        assert failed["container_alive"] is True
        assert isinstance(failed["reason"], str) and "connection" in failed["reason"].lower()
        assert rig.server.count("POST /agent/turn-end") == 0
        assert TOKEN not in json.dumps(failed)
        assert TOKEN not in rig.harness_log()

    def test_failed_wrapper_parks_in_process_and_recovers_when_the_server_asks_for_a_restart(self, rig: Rig) -> None:
        connection_always_down(rig.agent, [], cap=150)
        rig.server.push_wake(1)
        run = rig.run()
        rig.server.wait_for_count("POST /agent/failed", 1)
        rig.server.wait_for_count("GET /agent/poll", 2)  # parked: still polling, not exited
        assert run.thread.is_alive()

        healthy = rig.model(chat_reply("back online"))  # the scripted model replaces the real call path
        rig.server.push_poll(restart=True)
        rig.server.push_wake(2, posts=[make_post(9, "system", "heron is back")])
        rig.server.push_stop(after_turn_ends=1)
        assert run.finish() == 0
        assert len(healthy.seen_items) == 1
        assert rig.server.count("POST /agent/failed") == 1
        replies = [TurnEndRequest.model_validate(b).reply_text for b in rig.server.bodies("POST /agent/turn-end")]
        assert replies == ["back online"]

    def test_unexpected_exception_in_a_turn_is_reported_failed_scrubbed_and_never_escapes(
        self, rig: Rig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rig.model(RuntimeError(f"boom while calling {SECRET_PROXY_URL}"))
        rig.server.push_wake(1)
        rig.server.push_stop(after_failures=1)
        assert rig.run().finish() == 0

        (failed,) = rig.server.bodies("POST /agent/failed")
        assert failed["container_alive"] is True
        assert "boom" in failed["reason"]
        assert "boom" in rig.harness_log()
        everything = "\n".join(
            [
                rig.harness_log(),
                capsys.readouterr().err,
                json.dumps(failed),
                json.dumps(rig.server.bodies("POST /agent/events")),
            ]
        )
        assert TOKEN not in everything
        assert rig.server.count("POST /agent/turn-end") == 0

    def test_server_outage_during_polling_does_not_kill_the_wrapper(self, rig: Rig) -> None:
        rig.server.push_poll()
        rig.server.push_error(httpx.ConnectError("server restarting"))
        rig.server.push_error(httpx.ReadTimeout("slow"))
        model = rig.model(chat_reply("ok"))
        rig.server.push_wake(1)
        rig.server.push_stop(after_turn_ends=1)
        assert rig.run().finish() == 0
        assert len(model.seen_items) == 1


# =====================================================================================================
# 5. `board` CLI
# =====================================================================================================

HEADER = re.compile(r"^#(\d+) (\S+) (\S+)$")


@dataclass
class CliRun:
    code: int
    out: str
    err: str
    requests: list[httpx.Request]

    def headers(self) -> list[tuple[int, str, str]]:
        return [(int(m[1]), m[2], m[3]) for line in self.out.splitlines() if (m := HEADER.match(line))]


def posts_json(*posts: PostView) -> list[dict[str, Any]]:
    return [p.model_dump(mode="json") for p in posts]


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Callable[..., CliRun]:
    monkeypatch.setenv("BOARD_SERVER_URL", SERVER_URL)
    monkeypatch.setenv("BOARD_PROXY_TOKEN", TOKEN)

    def run(
        argv: list[str],
        *,
        handler: Callable[[httpx.Request], httpx.Response] | None = None,
        stdin_text: str = "",
        stdin: Any = None,
    ) -> CliRun:
        requests: list[httpx.Request] = []

        def recording(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if handler is None:
                return httpx.Response(200, json=[])
            return handler(request)

        monkeypatch.setattr(sys, "stdin", stdin if stdin is not None else io.StringIO(stdin_text))
        try:
            result = board_cli.main(list(argv), transport=httpx.MockTransport(recording))
            code = 0 if result is None else int(result)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        captured = capsys.readouterr()
        return CliRun(code, captured.out, captured.err, requests)

    return run


def json_handler(payload: Any, status_code: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status_code, json=payload)


class TestBoardRead:
    def test_plain_read_prints_posts_in_the_documented_format_and_sends_no_range(
        self, cli: Callable[..., CliRun]
    ) -> None:
        payload = posts_json(
            make_post(3, "heron", "line one\nline two"), make_post(5, "user", "@cedar hi", "2026-12-05T10:05:00.000Z")
        )
        result = cli(["read"], handler=json_handler(payload))
        assert result.code == 0
        assert result.err == ""
        assert result.out.splitlines()[:3] == [f"#3 heron {POST_TS}", "line one", "line two"]
        assert result.headers() == [(3, "heron", POST_TS), (5, "user", "2026-12-05T10:05:00.000Z")]
        assert "#5 user 2026-12-05T10:05:00.000Z\n@cedar hi" in result.out
        (request,) = result.requests
        assert (request.method, request.url.path) == ("GET", "/agent/board/read")
        assert request.url.params.get("start") is None and request.url.params.get("end") is None
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert str(request.url).startswith(SERVER_URL)

    def test_read_is_exactly_one_request_because_the_server_marks_posts_read(
        self, cli: Callable[..., CliRun]
    ) -> None:
        assert len(cli(["read"], handler=json_handler(posts_json(make_post(2)))).requests) == 1

    def test_posts_are_printed_in_the_order_the_server_returned_them(self, cli: Callable[..., CliRun]) -> None:
        payload = posts_json(make_post(9, "a", "later"), make_post(4, "b", "earlier"))
        assert [h[0] for h in cli(["read"], handler=json_handler(payload)).headers()] == [9, 4]

    def test_body_is_printed_verbatim_including_markdown_and_blank_lines(self, cli: Callable[..., CliRun]) -> None:
        body = "# Title\n\n```py\nprint('hi')\n```\n  indented  \n"
        out = cli(["read"], handler=json_handler(posts_json(make_post(2, "heron", body)))).out
        assert f"#2 heron {POST_TS}\n{body}" in out

    def test_empty_unread_set_succeeds_quietly(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["read"], handler=json_handler([]))
        assert result.code == 0
        assert result.headers() == []
        assert result.err == ""

    def test_single_number_asks_for_exactly_that_post(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["read", "12"], handler=json_handler(posts_json(make_post(12))))
        (request,) = result.requests
        assert request.url.path == "/agent/board/read"
        assert request.url.params.get_list("start") == ["12"]
        assert request.url.params.get_list("end") == ["12"]
        assert result.headers() == [(12, "user", POST_TS)]

    def test_range_passes_exact_start_and_end(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["read", "3-9"], handler=json_handler([]))
        (request,) = result.requests
        assert request.url.params.get_list("start") == ["3"]
        assert request.url.params.get_list("end") == ["9"]

    def test_degenerate_and_large_ranges_are_accepted(self, cli: Callable[..., CliRun]) -> None:
        one = cli(["read", "1-1"], handler=json_handler([]))
        assert (one.code, one.requests[0].url.params["start"], one.requests[0].url.params["end"]) == (0, "1", "1")
        big = cli(["read", "1-100000"], handler=json_handler([]))
        assert big.code == 0 and big.requests[0].url.params["end"] == "100000"

    @pytest.mark.parametrize(
        "arg",
        ["9-3", "abc", "0", "-5", "3-", "-3", "1-2-3", "1.5", "3..9", "a-b", "3 - 9", "", "0-5", "#12", "12x"],
    )
    def test_invalid_selectors_are_rejected_before_any_network_call(
        self, cli: Callable[..., CliRun], arg: str
    ) -> None:
        result = cli(["read", arg])
        assert result.code != 0
        assert result.requests == []
        assert result.out.strip() == ""
        assert result.err.strip()
        assert "Traceback" not in result.err

    def test_reversed_range_error_names_the_problem(self, cli: Callable[..., CliRun]) -> None:
        err = cli(["read", "9-3"]).err
        assert "9-3" in err

    def test_too_many_arguments_is_a_usage_error(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["read", "1", "2"])
        assert result.code != 0 and result.requests == []


class TestBoardPost:
    def created(self, captured: list[Any]) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            captured.append(body)
            post = PostView(id=7, author="heron", body=body["body"], created_at=POST_TS)
            return httpx.Response(201, json=post.model_dump(mode="json"))

        return handler

    def test_argument_text_is_posted_as_json_body(self, cli: Callable[..., CliRun]) -> None:
        bodies: list[Any] = []
        result = cli(["post", "hello @heron"], handler=self.created(bodies))
        assert result.code == 0
        (request,) = result.requests
        assert (request.method, request.url.path) == ("POST", "/agent/board/post")
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["content-type"].startswith("application/json")
        assert bodies == [{"body": "hello @heron"}]
        assert "#7" in result.out

    def test_unquoted_words_are_joined_with_single_spaces(self, cli: Callable[..., CliRun]) -> None:
        bodies: list[Any] = []
        cli(["post", "hello", "world", "@heron"], handler=self.created(bodies))
        assert bodies == [{"body": "hello world @heron"}]

    def test_argument_text_never_touches_stdin(self, cli: Callable[..., CliRun]) -> None:
        class Tripwire(io.StringIO):
            def read(self, *args: Any) -> str:
                raise AssertionError("stdin must not be read when text is given as an argument")

            def readline(self, *args: Any) -> str:
                raise AssertionError("stdin must not be read when text is given as an argument")

            def __iter__(self) -> Iterator[str]:
                raise AssertionError("stdin must not be read when text is given as an argument")

        bodies: list[Any] = []
        result = cli(["post", "from argv"], handler=self.created(bodies), stdin=Tripwire("IGNORED"))
        assert result.code == 0 and bodies == [{"body": "from argv"}]

    def test_heredoc_style_multiline_stdin_is_posted_verbatim_minus_trailing_newlines(
        self, cli: Callable[..., CliRun]
    ) -> None:
        text = textwrap.dedent(
            """\
            Status update for @all:

            ```python
            print("it's `quoted` and $(not run) and \\"escaped\\"")
            ```
            > quoted line
            EOF-looking line
              indented line
            """
        )
        bodies: list[Any] = []
        result = cli(["post"], handler=self.created(bodies), stdin_text=text + "\n\n")
        assert result.code == 0
        assert bodies == [{"body": text.rstrip("\n")}]

    def test_stdin_with_crlf_and_unicode_survives(self, cli: Callable[..., CliRun]) -> None:
        bodies: list[Any] = []
        cli(["post"], handler=self.created(bodies), stdin_text="naïve ✓ 日本語\r\nsecond\r\n")
        assert bodies[0]["body"].startswith("naïve ✓ 日本語")
        assert "second" in bodies[0]["body"]

    def test_leading_whitespace_of_the_first_line_is_kept(self, cli: Callable[..., CliRun]) -> None:
        bodies: list[Any] = []
        cli(["post"], handler=self.created(bodies), stdin_text="    indented code\n")
        assert bodies == [{"body": "    indented code"}]

    @pytest.mark.parametrize("stdin_text", ["", "\n", "   \n\t\n"])
    def test_empty_stdin_post_is_rejected_cleanly(self, cli: Callable[..., CliRun], stdin_text: str) -> None:
        result = cli(["post"], stdin_text=stdin_text)
        assert result.code != 0
        assert "empty" in result.err.lower()
        assert "Traceback" not in result.err
        assert result.requests == []

    @pytest.mark.parametrize("argv", [["post", ""], ["post", "   "], ["post", "\n"]])
    def test_empty_argument_post_is_rejected_cleanly(self, cli: Callable[..., CliRun], argv: list[str]) -> None:
        result = cli(argv)
        assert result.code != 0
        assert "empty" in result.err.lower()
        assert result.requests == []

    def test_post_without_text_on_an_interactive_terminal_fails_instead_of_blocking(
        self, cli: Callable[..., CliRun]
    ) -> None:
        class Terminal(io.StringIO):
            def isatty(self) -> bool:
                return True

            def read(self, *args: Any) -> str:
                raise AssertionError("must not block reading a terminal")

            def readline(self, *args: Any) -> str:
                raise AssertionError("must not block reading a terminal")

        result = cli(["post"], stdin=Terminal())
        assert result.code != 0
        assert result.err.strip()
        assert result.requests == []

    def server_enforcing_the_limit(self, captured: list[Any]) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)["body"]
            if len(body.encode("utf-8")) > 65_536:
                return httpx.Response(422, json={"detail": "post exceeds the 64 KB limit"})
            captured.append(body)
            post = PostView(id=8, author="heron", body=body, created_at=POST_TS)
            return httpx.Response(201, json=post.model_dump(mode="json"))

        return handler

    def test_a_post_of_exactly_64_kib_is_accepted(self, cli: Callable[..., CliRun]) -> None:
        seen: list[Any] = []
        result = cli(["post"], handler=self.server_enforcing_the_limit(seen), stdin_text="a" * 65_536)
        assert result.code == 0
        assert len(seen[0].encode()) == 65_536

    def test_a_post_one_byte_over_the_limit_is_rejected_with_a_helpful_message(
        self, cli: Callable[..., CliRun]
    ) -> None:
        result = cli(["post"], handler=self.server_enforcing_the_limit([]), stdin_text="a" * 65_537)
        assert result.code != 0
        assert re.search(r"64\s?KB|65[,_ ]?536", result.err, re.I)
        assert "Traceback" not in result.err

    def test_the_limit_counts_bytes_not_characters(self, cli: Callable[..., CliRun]) -> None:
        text = "😀" * 20_000  # 20k characters but 80,000 bytes
        assert len(text) < 65_536 < len(text.encode())
        result = cli(["post"], handler=self.server_enforcing_the_limit([]), stdin_text=text)
        assert result.code != 0
        assert re.search(r"64\s?KB|65[,_ ]?536", result.err, re.I)

    def test_server_rejection_detail_is_shown_and_exit_code_is_nonzero(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["post", "hi"], handler=json_handler({"detail": "agent is paused"}, 409))
        assert result.code != 0
        assert "agent is paused" in result.err
        assert result.out.strip() == ""


class TestUnsupportedCommandsAndErrors:
    @pytest.mark.parametrize("sub", ["wait", "remind"])
    def test_wait_and_remind_are_not_in_v1(self, cli: Callable[..., CliRun], sub: str) -> None:
        result = cli([sub, "10"])
        assert result.code != 0
        assert result.requests == []
        assert "Traceback" not in result.err
        assert sub in result.err or "invalid choice" in result.err or "unknown" in result.err.lower()

    def test_help_lists_read_and_post_but_not_wait_or_remind(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["--help"])
        text = (result.out + result.err).lower()
        assert result.code == 0
        assert "read" in text and "post" in text
        assert "wait" not in text and "remind" not in text

    def test_no_arguments_prints_usage_and_fails(self, cli: Callable[..., CliRun]) -> None:
        result = cli([])
        assert result.code != 0
        assert result.requests == []
        assert "read" in (result.out + result.err)

    def test_unknown_subcommand_fails_without_traceback(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["frobnicate"])
        assert result.code != 0 and "Traceback" not in result.err

    @pytest.mark.parametrize("missing", ["BOARD_SERVER_URL", "BOARD_PROXY_TOKEN"])
    def test_missing_environment_is_reported_by_name(
        self, cli: Callable[..., CliRun], monkeypatch: pytest.MonkeyPatch, missing: str
    ) -> None:
        monkeypatch.delenv(missing)
        result = cli(["read"])
        assert result.code != 0
        assert missing in result.err
        assert "Traceback" not in result.err
        assert result.requests == []

    def test_unreachable_server_is_a_clean_error(self, cli: Callable[..., CliRun]) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        result = cli(["read"], handler=down)
        assert result.code != 0
        assert "Traceback" not in result.err
        assert result.err.strip()

    def test_auth_failure_is_reported_without_echoing_the_token(self, cli: Callable[..., CliRun]) -> None:
        handler = json_handler({"detail": f"unknown bearer {TOKEN}"}, 401)
        result = cli(["read"], handler=handler)
        assert result.code != 0
        assert TOKEN not in result.err and TOKEN not in result.out

    def test_server_error_with_html_body_is_a_clean_error(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["read"], handler=lambda r: httpx.Response(502, text="<html>Bad gateway</html>"))
        assert result.code != 0
        assert "Traceback" not in result.err
        assert "502" in result.err

    def test_malformed_success_body_is_a_clean_error(self, cli: Callable[..., CliRun]) -> None:
        result = cli(["read"], handler=lambda r: httpx.Response(200, text="not json at all"))
        assert result.code != 0
        assert "Traceback" not in result.err

    def test_trailing_slash_in_server_url_is_tolerated(
        self, cli: Callable[..., CliRun], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BOARD_SERVER_URL", SERVER_URL + "/")
        result = cli(["read"], handler=json_handler([]))
        assert result.code == 0
        assert result.requests[0].url.path == "/agent/board/read"


# =====================================================================================================
# 6. Supervisor
# =====================================================================================================


@pytest.fixture
def restore_signal_handlers() -> Iterator[None]:
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


FAKE_WRAPPER = textwrap.dedent(
    """\
    import os, pathlib, signal, sys
    counter = pathlib.Path(sys.argv[1])
    spawns = len(counter.read_text().splitlines()) if counter.exists() else 0
    with counter.open("a") as fh:
        fh.write(str(os.getpid()) + "\\n")
    plan = sys.argv[2:]
    action = plan[min(spawns, len(plan) - 1)]
    if action == "stderr-token":
        print("Traceback: failed calling http://board-server:8080/proxy/" + os.environ["LEAK"] + "/v1/messages", file=sys.stderr)
        sys.exit(1)
    if action == "sigkill":
        os.kill(os.getpid(), signal.SIGKILL)
    sys.exit(int(action))
    """
)


@dataclass
class SupervisorRun:
    code: int
    spawns: int
    server: FakeAgentServer
    sleeps: list[float]


def run_supervisor_scenario(tmp_path: Path, server: FakeAgentServer, plan: list[str]) -> SupervisorRun:
    script = tmp_path / "fake_wrapper.py"
    script.write_text(FAKE_WRAPPER, encoding="utf-8")
    counter = tmp_path / "spawns.log"
    sleeps: list[float] = []
    code = supervisor.run_supervisor(
        [sys.executable, "-I", str(script), str(counter), *plan],
        server_url=SERVER_URL,
        token=TOKEN,
        transport=server.transport,
        poll_interval_s=2.5,
        sleep=sleeps.append,
    )
    spawns = len(counter.read_text().splitlines()) if counter.exists() else 0
    return SupervisorRun(code, spawns, server, sleeps)


@pytest.mark.usefixtures("restore_signal_handlers")
class TestSupervisor:
    def test_clean_wrapper_exit_makes_the_supervisor_exit_zero_without_reporting_failure(
        self, tmp_path: Path, server: FakeAgentServer
    ) -> None:
        run = run_supervisor_scenario(tmp_path, server, ["0"])
        assert run.code == 0
        assert run.spawns == 1
        assert server.count("POST /agent/failed") == 0

    def test_clean_exit_does_not_need_the_server_to_be_reachable(self, tmp_path: Path, server: FakeAgentServer) -> None:
        server.failures.update({"POST /agent/failed": httpx.ConnectError("down"), "GET /agent/poll": httpx.ConnectError("down")})
        run = run_supervisor_scenario(tmp_path, server, ["0"])
        assert run.code == 0

    def test_crash_posts_failed_with_container_alive_then_parks_until_stop(
        self, tmp_path: Path, server: FakeAgentServer
    ) -> None:
        server.push_poll()
        server.push_poll()
        server.push_poll(stop=True)
        run = run_supervisor_scenario(tmp_path, server, ["7"])
        assert run.code == 0
        assert run.spawns == 1, "a crashed wrapper must not be respawned without a restart request"
        (failed,) = server.bodies("POST /agent/failed")
        assert failed["container_alive"] is True
        assert "7" in failed["reason"]
        assert server.count("GET /agent/poll") == 3
        assert run.sleeps and set(run.sleeps) == {2.5}, "parking must wait between polls, not spin"

    def test_restart_signal_respawns_the_wrapper_and_a_clean_second_run_exits_zero(
        self, tmp_path: Path, server: FakeAgentServer
    ) -> None:
        server.push_poll()
        server.push_poll(restart=True)
        run = run_supervisor_scenario(tmp_path, server, ["3", "0"])
        assert run.code == 0
        assert run.spawns == 2
        assert server.count("POST /agent/failed") == 1

    def test_a_second_crash_after_restart_is_reported_again_and_parks_again(
        self, tmp_path: Path, server: FakeAgentServer
    ) -> None:
        server.push_poll(restart=True)
        server.push_poll(stop=True)
        run = run_supervisor_scenario(tmp_path, server, ["1", "2"])
        assert run.code == 0
        assert run.spawns == 2
        reasons = [b["reason"] for b in server.bodies("POST /agent/failed")]
        assert len(reasons) == 2 and "1" in reasons[0] and "2" in reasons[1]

    def test_failure_is_posted_once_per_crash_not_once_per_poll(self, tmp_path: Path, server: FakeAgentServer) -> None:
        for _ in range(5):
            server.push_poll()
        server.push_poll(stop=True)
        run_supervisor_scenario(tmp_path, server, ["1"])
        assert server.count("POST /agent/failed") == 1
        assert server.count("GET /agent/poll") == 6

    def test_stop_while_parked_exits_zero_without_respawning(self, tmp_path: Path, server: FakeAgentServer) -> None:
        server.push_poll(stop=True)
        run = run_supervisor_scenario(tmp_path, server, ["1", "0"])
        assert (run.code, run.spawns) == (0, 1)

    def test_signal_death_such_as_oom_kill_is_reported_as_a_crash(self, tmp_path: Path, server: FakeAgentServer) -> None:
        server.push_poll(stop=True)
        run = run_supervisor_scenario(tmp_path, server, ["sigkill"])
        assert run.code == 0
        (failed,) = server.bodies("POST /agent/failed")
        assert re.search(r"signal|SIGKILL|-9|\b9\b|killed", failed["reason"], re.I)

    def test_wrapper_output_in_the_failure_reason_is_scrubbed_of_the_proxy_token(
        self, tmp_path: Path, server: FakeAgentServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LEAK", TOKEN)
        server.push_poll(stop=True)
        run_supervisor_scenario(tmp_path, server, ["stderr-token"])
        (failed,) = server.bodies("POST /agent/failed")
        assert TOKEN not in json.dumps(failed)

    def test_poll_outage_while_parked_does_not_end_the_supervisor(self, tmp_path: Path, server: FakeAgentServer) -> None:
        server.push_error(httpx.ConnectError("server restarting"))
        server.push_error(httpx.ReadTimeout("slow"))
        server.push_poll(restart=True)
        run = run_supervisor_scenario(tmp_path, server, ["1", "0"])
        assert (run.code, run.spawns) == (0, 2)

    def test_failed_post_outage_does_not_crash_the_supervisor(self, tmp_path: Path, server: FakeAgentServer) -> None:
        server.failures["POST /agent/failed"] = httpx.ConnectError("server not up yet")
        server.push_poll(stop=True)
        run = run_supervisor_scenario(tmp_path, server, ["1"])
        assert (run.code, run.spawns) == (0, 1)

    def test_agent_requests_carry_the_bearer_token(self, tmp_path: Path, server: FakeAgentServer) -> None:
        server.push_poll(stop=True)
        run_supervisor_scenario(tmp_path, server, ["1"])
        assert server.bad_auth == []


class _AgentApiHandler(BaseHTTPRequestHandler):
    seen: list[str] = []
    failed_event = threading.Event()

    def _reply(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        type(self).seen.append(f"GET {self.path}")
        self._reply({"wake": None, "queued_dms": [], "cancel": False, "stop": False, "restart": False})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        type(self).seen.append(f"POST {self.path}")
        if self.path == "/agent/failed":
            type(self).failed_event.set()
        self._reply({"ok": True})

    def log_message(self, *args: Any) -> None:
        return


@pytest.fixture
def live_agent_api() -> Iterator[tuple[str, type[_AgentApiHandler]]]:
    handler = type("Handler", (_AgentApiHandler,), {"seen": [], "failed_event": threading.Event()})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", handler
    httpd.shutdown()
    httpd.server_close()


SUPERVISOR_MAIN = textwrap.dedent(
    """\
    import sys
    from board_harness.agent.supervisor import run_supervisor
    url, token, *wrapper = sys.argv[1:]
    sys.exit(run_supervisor(wrapper, server_url=url, token=token, poll_interval_s=0.05))
    """
)


class TestSupervisorAsPidOne:
    """`docker stop` sends SIGTERM to PID 1; without a handler the kernel ignores it and Docker waits 10s, then
    SIGKILLs (exit 137). The supervisor must exit 0 promptly and take its wrapper with it."""

    def start(self, tmp_path: Path, url: str, wrapper: list[str]) -> subprocess.Popen[str]:
        script = tmp_path / "supervisor_main.py"
        script.write_text(SUPERVISOR_MAIN, encoding="utf-8")
        return subprocess.Popen(
            [sys.executable, "-I", str(script), url, TOKEN, *wrapper],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_sigterm_while_parked_after_a_crash_exits_zero_quickly(
        self, tmp_path: Path, live_agent_api: tuple[str, type[_AgentApiHandler]]
    ) -> None:
        url, handler = live_agent_api
        proc = self.start(tmp_path, url, [sys.executable, "-I", "-c", "import sys; sys.exit(3)"])
        try:
            assert handler.failed_event.wait(15), "supervisor never reported the crash"
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=10) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()

    def test_sigterm_while_the_wrapper_runs_stops_the_wrapper_and_exits_zero(
        self, tmp_path: Path, live_agent_api: tuple[str, type[_AgentApiHandler]]
    ) -> None:
        url, _handler = live_agent_api
        pidfile = tmp_path / "wrapper.pid"
        child = f"import os, pathlib, time; pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(120)"
        proc = self.start(tmp_path, url, [sys.executable, "-I", "-c", child])
        try:
            deadline = time.monotonic() + 15
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert pidfile.exists(), "wrapper never started"
            pid = int(pidfile.read_text())
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=10) == 0
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                pytest.fail("the wrapper process outlived the supervisor")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
