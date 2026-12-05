"""Mention parsing quirks and ``BoardService`` behaviour (posting limits, exact per-agent read sets, search).

Contract: ``contracts/API_CONTRACTS.md`` section 2 (``board.mentions`` / ``board.service``) and SPEC.md
"Board" + "Mentions".  Everything here runs against a real SQLite file in ``tmp_path``.
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest

from board_harness.core.db import Database
from board_harness.core.models import PostView

# isort: split
from board_harness.server.board.mentions import parse_mentions
from board_harness.server.board.service import BoardService

VALID = ("heron", "cedar", "flint")
NAMES = set(VALID)
ISO_UTC_MS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


# ==================================================================================================
# parse_mentions
# ==================================================================================================
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("@heron", ["heron"], id="bare"),
        pytest.param("hey @heron please look", ["heron"], id="mid-sentence"),
        pytest.param("(@heron)", ["heron"], id="parens"),
        pytest.param("[@heron]", ["heron"], id="brackets"),
        pytest.param("{@heron}", ["heron"], id="braces"),
        pytest.param("<@heron>", ["heron"], id="angle-brackets-not-at-line-start"),
        pytest.param("@heron, thoughts?", ["heron"], id="comma"),
        pytest.param("thanks @heron.", ["heron"], id="period"),
        pytest.param("@heron: ready", ["heron"], id="colon"),
        pytest.param("@heron; next", ["heron"], id="semicolon"),
        pytest.param("@heron! go", ["heron"], id="bang"),
        pytest.param("@heron? ", ["heron"], id="question"),
        pytest.param("@heron's lexer", ["heron"], id="possessive-ascii-apostrophe"),
        pytest.param("@heron’s lexer", ["heron"], id="possessive-curly-apostrophe"),
        pytest.param("@heron—thanks", ["heron"], id="em-dash-follows"),
        pytest.param("@heron\tTAB", ["heron"], id="tab-follows"),
        pytest.param("@Heron", ["heron"], id="title-case"),
        pytest.param("@HERON", ["heron"], id="upper-case"),
        pytest.param("@HeRoN", ["heron"], id="mixed-case"),
        pytest.param("done @heron", ["heron"], id="end-of-message"),
        pytest.param("first line\n@heron\nlast line", ["heron"], id="own-line-lf"),
        pytest.param("first line\r\n@heron\r\nlast line", ["heron"], id="own-line-crlf"),
        pytest.param("see `@heron` for details", ["heron"], id="inline-backticks-are-not-fences"),
        pytest.param("`@heron`", ["heron"], id="whole-body-inline-backticks"),
        pytest.param("@all", ["all"], id="all"),
        pytest.param("@All: standup", ["all"], id="all-title-case"),
        pytest.param("@user", ["user"], id="user"),
        pytest.param('"@user"', ["user"], id="user-in-double-quotes"),
        pytest.param('"@heron"', ["heron"], id="agent-in-double-quotes"),
        pytest.param("'@heron'", ["heron"], id="agent-in-single-quotes"),
        pytest.param("@@heron", ["heron"], id="double-at"),
        pytest.param("@heron@cedar", ["heron"], id="second-at-is-preceded-by-a-word-char"),
        pytest.param("-@heron", ["heron"], id="hyphen-before-is-not-a-word-char"),
        pytest.param("ping -> @heron", ["heron"], id="arrow-is-not-a-blockquote"),
        pytest.param("a > @heron", ["heron"], id="greater-than-mid-line-is-not-a-blockquote"),
    ],
)
def test_mentions_that_must_match(body: str, expected: list[str]) -> None:
    assert parse_mentions(body, VALID) == expected


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("email@heron.com", id="email-address"),
        pytest.param("foo@heron", id="word-char-before"),
        pytest.param("123@heron", id="digit-before"),
        pytest.param("_@heron", id="underscore-before"),
        pytest.param("café@heron", id="unicode-letter-before"),
        pytest.param("@heron-2", id="hyphen-suffix"),
        pytest.param("@heron-", id="trailing-hyphen-is-part-of-the-name-token"),
        pytest.param("@heron_x", id="underscore-suffix"),
        pytest.param("@herons", id="plural-is-a-different-token"),
        pytest.param("@heronñ", id="unicode-letter-after"),
        pytest.param("@unknown_agent", id="unknown-name"),
        pytest.param("@system", id="system-is-reserved"),
        pytest.param("@System", id="system-title-case"),
        pytest.param("@SYSTEM", id="system-upper-case"),
        pytest.param("@all-hands", id="all-prefix-hyphen"),
        pytest.param("@all2", id="all-prefix-digit"),
        pytest.param("@users", id="user-prefix-plural"),
        pytest.param("@alluser", id="glued-reserved-names"),
        pytest.param("@", id="lone-at"),
        pytest.param("@ heron", id="space-after-at"),
        pytest.param("heron", id="no-at-sign"),
        pytest.param("", id="empty-body"),
        pytest.param("   \n\t  ", id="whitespace-body"),
    ],
)
def test_text_that_must_not_mention_anyone(body: str) -> None:
    assert parse_mentions(body, VALID) == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("```\n@heron\n```", [], id="plain-fence"),
        pytest.param("```python\n@heron\n```", [], id="fence-with-info-string"),
        pytest.param("~~~\n@heron\n~~~", [], id="tilde-fence"),
        pytest.param("~~~bash\n@heron\n~~~", [], id="tilde-fence-with-info-string"),
        pytest.param("```\ncode\n@heron more code\n```", [], id="mention-mid-line-inside-fence"),
        pytest.param("````\n@heron\n```\n@cedar\n````", [], id="inner-triple-backtick-does-not-close-four"),
        pytest.param("````\n@heron\n```\n@cedar\n````\n@flint", ["flint"], id="four-tick-fence-then-text"),
        pytest.param("~~~~\n@heron\n~~~\n@cedar\n~~~~\n@flint", ["flint"], id="short-tilde-run-does-not-close"),
        pytest.param("```\n@heron\n@cedar", [], id="unclosed-fence-swallows-to-eof"),
        pytest.param("intro @flint\n```\n@heron", ["flint"], id="text-before-unclosed-fence-still-counts"),
        pytest.param("~~~\n@heron\n```\n@cedar\n~~~\n@flint", ["flint"], id="backticks-do-not-close-tildes"),
        pytest.param("```\n@heron\n~~~\n@cedar\n```\n@flint", ["flint"], id="tildes-do-not-close-backticks"),
        pytest.param("  ```\n@heron\n  ```\n@cedar", ["cedar"], id="fence-indented-two-spaces"),
        pytest.param("```\r\n@heron\r\n```\r\n@cedar", ["cedar"], id="crlf-fence-then-text"),
        pytest.param("```\n@heron\n```\n@cedar\n```\n@flint\n```", ["cedar"], id="mention-between-two-fences"),
        pytest.param("@heron\n```\n@cedar\n```\n@flint", ["heron", "flint"], id="text-before-and-after-fence"),
        pytest.param("```text\n> @heron\n```\n@cedar", ["cedar"], id="quote-marker-inside-fence"),
    ],
)
def test_fenced_code_blocks_are_ignored(body: str, expected: list[str]) -> None:
    assert parse_mentions(body, VALID) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("> @heron", [], id="blockquote"),
        pytest.param("  > @heron", [], id="indented-blockquote"),
        pytest.param("   >   @heron", [], id="indented-blockquote-extra-space"),
        pytest.param(">> @heron", [], id="nested-blockquote"),
        pytest.param("> > @heron", [], id="spaced-nested-blockquote"),
        pytest.param(">@heron", [], id="blockquote-without-space"),
        pytest.param("> @heron\n@cedar", ["cedar"], id="line-after-blockquote-still-matches"),
        pytest.param("> @heron\r\n@cedar", ["cedar"], id="line-after-blockquote-crlf"),
        pytest.param("> quoted\n> @heron\n\n@cedar", ["cedar"], id="blank-line-then-match"),
        pytest.param("@cedar\n> @heron", ["cedar"], id="match-before-blockquote"),
        pytest.param("> @heron said so\nI agree @heron", ["heron"], id="quoted-and-unquoted-same-name"),
        pytest.param("> ```\n> @heron\n> ```\n@cedar", ["cedar"], id="fence-inside-a-quote-is-just-quote"),
        pytest.param("> ```\n@heron", ["heron"], id="quoted-fence-marker-does-not-open-a-fence"),
    ],
)
def test_blockquote_lines_are_ignored_but_only_those_lines(body: str, expected: list[str]) -> None:
    assert parse_mentions(body, VALID) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("@cedar @heron @CEDAR @heron @all", ["cedar", "heron", "all"], id="first-appearance-order"),
        pytest.param("@user @all @heron", ["user", "all", "heron"], id="reserved-targets-keep-position"),
        pytest.param("@heron @heron @heron", ["heron"], id="triple-duplicate"),
        pytest.param("@Heron then @HERON then @heron", ["heron"], id="case-variants-collapse"),
    ],
)
def test_mentions_are_deduplicated_in_order_of_first_appearance(body: str, expected: list[str]) -> None:
    assert parse_mentions(body, VALID) == expected


def test_only_valid_names_and_the_two_reserved_targets_resolve() -> None:
    assert parse_mentions("@heron @cedar", ["cedar"]) == ["cedar"]
    assert parse_mentions("@all @user @heron", []) == ["all", "user"]


def test_valid_names_may_be_any_iterable_including_a_single_use_generator() -> None:
    body = "@heron @cedar @flint"
    assert parse_mentions(body, (n for n in VALID)) == ["heron", "cedar", "flint"]
    assert parse_mentions(body, frozenset(VALID)) == ["heron", "cedar", "flint"]
    assert parse_mentions(body, {n: None for n in VALID}) == ["heron", "cedar", "flint"]


def test_large_bodies_are_parsed_correctly() -> None:
    filler = "lorem ipsum dolor " * 3000
    assert parse_mentions(filler + "@heron", VALID) == ["heron"]
    assert parse_mentions("@heron " * 9000, VALID) == ["heron"]
    assert parse_mentions("@" + "a" * 60_000, VALID) == []


# ==================================================================================================
# BoardService: creating posts
# ==================================================================================================
def read_ids(db: Database, agent: str) -> set[int]:
    return {int(r["post_id"]) for r in db.query_all("SELECT post_id FROM post_reads WHERE agent_name = ?", (agent,))}


def make_post(board: BoardService, author: str, body: str, woke: list[str] | None = None) -> PostView:
    return board.create_post(author, body, valid_agent_names=NAMES, woke_agents=woke)


def test_post_ids_start_at_one_and_roundtrip_every_field(board: BoardService) -> None:
    first = make_post(board, "user", "Problem statement @heron @all")
    second = make_post(board, "heron", "On it", woke=["cedar"])
    assert (first.id, second.id) == (1, 2)
    assert first.author == "user"
    assert first.body == "Problem statement @heron @all"
    assert first.mentions == ["heron", "all"]
    assert first.woke_agents == []
    assert first.notified_user is False
    assert ISO_UTC_MS.match(first.created_at)
    assert second.woke_agents == ["cedar"]
    assert board.list_posts() == [first, second]


def test_mentions_inside_code_and_quotes_are_not_recorded(board: BoardService) -> None:
    post = make_post(board, "cedar", "> @heron said\n```\n@flint\n```\nreal @user ping")
    assert post.mentions == ["user"]


def test_bodies_are_stored_verbatim(board: BoardService) -> None:
    body = "  indented\n\ttabbed  \n\né中\U0001f600 trailing   \n"
    post = make_post(board, "user", body)
    assert post.body == body
    assert board.list_posts()[0].body == body


def test_agent_author_reads_own_post_but_user_and_system_have_no_read_rows(db: Database, board: BoardService) -> None:
    make_post(board, "user", "problem")
    make_post(board, "system", "notice")
    make_post(board, "heron", "mine")
    assert read_ids(db, "heron") == {3}
    assert read_ids(db, "cedar") == set()
    assert read_ids(db, "flint") == set()


@pytest.mark.parametrize("body", ["", " ", "   ", "\n", "\t\r\n  ", " ", "  \n"])
def test_empty_and_whitespace_only_bodies_are_rejected(board: BoardService, body: str) -> None:
    with pytest.raises(ValueError):
        make_post(board, "user", body)
    assert board.list_posts() == []


def test_rejected_post_burns_no_id_and_leaves_no_row(board: BoardService) -> None:
    with pytest.raises(ValueError):
        make_post(board, "heron", "   ")
    with pytest.raises(ValueError):
        make_post(board, "heron", "x" * 65_537)
    assert board.list_posts() == []
    assert make_post(board, "heron", "ok").id == 1


def test_exactly_64_kib_of_ascii_is_accepted_and_one_more_byte_is_rejected(board: BoardService) -> None:
    assert BoardService.MAX_POST_BYTES == 65_536
    at_limit = "a" * 65_536
    post = make_post(board, "user", at_limit)
    assert post.body == at_limit
    assert board.list_posts()[0].body == at_limit
    with pytest.raises(ValueError):
        make_post(board, "user", "a" * 65_537)
    assert [p.id for p in board.list_posts()] == [1]


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        pytest.param("é" * 32_768, True, id="2-byte-chars-exactly-65536-bytes"),
        pytest.param("é" * 32_769, False, id="2-byte-chars-65538-bytes"),
        pytest.param("€" * 21_845 + "a", True, id="3-byte-chars-plus-1-ascii-exactly-65536"),
        pytest.param("€" * 21_845 + "ab", False, id="3-byte-chars-plus-2-ascii-65537"),
        pytest.param("€" * 21_846, False, id="3-byte-chars-65538"),
        pytest.param("\U0001f600" * 16_384, True, id="4-byte-emoji-exactly-65536"),
        pytest.param("\U0001f600" * 16_384 + "x", False, id="4-byte-emoji-plus-one-ascii"),
        pytest.param("\U0001f600" * 16_383 + "€" + "a", True, id="mixed-widths-exactly-65536"),
        pytest.param("€" * 30_000, False, id="under-65536-chars-but-90000-bytes"),
        pytest.param("a" * 65_535 + "\n", True, id="trailing-newline-counts-as-a-byte-at-limit"),
        pytest.param("a" * 65_536 + "\n", False, id="trailing-newline-is-not-trimmed-before-measuring"),
    ],
)
def test_size_limit_is_measured_in_utf8_bytes_of_the_raw_body(board: BoardService, body: str, accepted: bool) -> None:
    if accepted:
        assert len(body.encode("utf-8")) == 65_536
        assert make_post(board, "user", body).body == body
    else:
        assert len(body.encode("utf-8")) > 65_536
        with pytest.raises(ValueError):
            make_post(board, "user", body)
        assert board.list_posts() == []


def test_lone_surrogate_is_a_value_error_not_a_crash(board: BoardService) -> None:
    with pytest.raises(ValueError):  # UnicodeEncodeError is a ValueError
        make_post(board, "user", "broken \ud800 text")
    assert board.list_posts() == []


def test_concurrent_posters_get_unique_contiguous_ids(board: BoardService) -> None:
    errors: list[BaseException] = []

    def worker(k: int) -> None:
        try:
            for i in range(25):
                make_post(board, "user", f"worker {k} post {i}")
        except BaseException as exc:  # pragma: no cover - only on failure
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    posts = board.list_posts()
    assert [p.id for p in posts] == list(range(1, 201))
    assert len({p.body for p in posts}) == 200


def test_posts_reads_and_woke_agents_survive_reopening_the_database(
    db: Database, board: BoardService, session_dir: Path
) -> None:
    make_post(board, "user", "problem")
    make_post(board, "heron", "@cedar look", woke=["cedar"])
    make_post(board, "cedar", "done")
    board.read_unread("flint")
    db.close()

    reopened = Database(session_dir / "state.db")
    try:
        board2 = BoardService(reopened)
        assert [p.id for p in board2.list_posts()] == [1, 2, 3]
        assert board2.list_posts()[1].woke_agents == ["cedar"]
        assert board2.read_unread("flint") == []
        assert [p.id for p in board2.read_unread("heron", mark_read=False)] == [1, 3]
        assert make_post(board2, "user", "next").id == 4
    finally:
        reopened.close()


# ==================================================================================================
# BoardService: exact per-agent read tracking
# ==================================================================================================
def seed_board(board: BoardService) -> None:
    make_post(board, "user", "problem statement")  # 1
    make_post(board, "heron", "my plan")  # 2
    make_post(board, "cedar", "@flint please review")  # 3
    make_post(board, "heron", "@all sync up")  # 4
    make_post(board, "user", "ok")  # 5
    make_post(board, "system", "maintenance notice")  # 6


def test_own_posts_never_appear_in_the_authors_unread(board: BoardService) -> None:
    seed_board(board)
    assert [p.id for p in board.read_unread("heron", mark_read=False)] == [1, 3, 5, 6]
    assert [p.id for p in board.read_unread("cedar", mark_read=False)] == [1, 2, 4, 5, 6]
    assert [p.id for p in board.read_unread("flint", mark_read=False)] == [1, 2, 3, 4, 5, 6]


def test_at_all_by_an_author_is_not_unread_or_a_mention_for_that_author(board: BoardService) -> None:
    seed_board(board)
    summary = board.unread_summary("heron")
    assert summary.mentions_you_count == 0
    assert 4 not in [p.id for p in board.read_unread("heron", mark_read=False)]


def test_read_unread_is_ascending_marks_read_and_is_then_empty(db: Database, board: BoardService) -> None:
    seed_board(board)
    first = board.read_unread("flint")
    assert [p.id for p in first] == [1, 2, 3, 4, 5, 6]
    assert read_ids(db, "flint") == {1, 2, 3, 4, 5, 6}
    assert board.read_unread("flint") == []
    late = make_post(board, "user", "later")
    assert [p.id for p in board.read_unread("flint")] == [late.id]


def test_peeking_with_mark_read_false_changes_nothing(db: Database, board: BoardService) -> None:
    seed_board(board)
    peek = board.read_unread("flint", mark_read=False)
    assert [p.id for p in peek] == [1, 2, 3, 4, 5, 6]
    assert read_ids(db, "flint") == set()
    assert board.unread_summary("flint").count == 6


def test_read_state_is_per_agent(db: Database, board: BoardService) -> None:
    seed_board(board)
    board.read_unread("flint")
    assert board.unread_summary("flint").count == 0
    assert board.unread_summary("cedar").count == 5
    assert read_ids(db, "cedar") == {3}


def test_unread_summary_reports_count_authors_mentions_and_latest(board: BoardService) -> None:
    seed_board(board)
    flint = board.unread_summary("flint")
    assert flint.count == 6
    assert set(flint.authors) == {"user", "heron", "cedar", "system"}
    assert len(flint.authors) == len(set(flint.authors))
    assert flint.mentions_you_count == 2  # post 3 (@flint) and post 4 (@all)
    assert flint.latest_post_id == 6
    cedar = board.unread_summary("cedar")
    assert cedar.count == 5
    assert set(cedar.authors) == {"user", "heron", "system"}
    assert cedar.mentions_you_count == 1  # only @all; post 3 was cedar's own


def test_unread_summary_at_zero(board: BoardService) -> None:
    seed_board(board)
    board.read_unread("flint")
    summary = board.unread_summary("flint")
    assert (summary.count, summary.authors, summary.mentions_you_count) == (0, [], 0)


def test_mentions_in_blockquotes_and_fences_do_not_count_as_mentions_of_you(board: BoardService) -> None:
    make_post(board, "heron", "> @cedar earlier\n```\n@cedar\n```\nnothing for you")
    summary = board.unread_summary("cedar")
    assert summary.count == 1
    assert summary.mentions_you_count == 0


def test_read_range_marks_only_the_unread_posts_inside_the_range(db: Database, board: BoardService) -> None:
    for i in range(1, 13):
        make_post(board, "user", f"post {i}")
    got = board.read_range("flint", 3, 9)
    assert [p.id for p in got] == [3, 4, 5, 6, 7, 8, 9]
    assert read_ids(db, "flint") == {3, 4, 5, 6, 7, 8, 9}
    assert [p.id for p in board.read_unread("flint", mark_read=False)] == [1, 2, 10, 11, 12]
    assert board.unread_summary("flint").count == 5


def test_read_range_reprints_already_read_posts_without_disturbing_the_read_set(
    db: Database, board: BoardService
) -> None:
    for i in range(1, 7):
        make_post(board, "user", f"post {i}")
    board.mark_posts_read("flint", [2, 3])
    got = board.read_range("flint", 1, 4)
    assert [p.id for p in got] == [1, 2, 3, 4]
    assert read_ids(db, "flint") == {1, 2, 3, 4}


def test_rereading_a_single_post_prints_it_again_every_time(db: Database, board: BoardService) -> None:
    for i in range(1, 13):
        make_post(board, "user", f"post {i}")
    board.read_unread("flint")
    before = read_ids(db, "flint")
    assert [p.id for p in board.read_range("flint", 12, 12)] == [12]
    assert [p.id for p in board.read_range("flint", 12, 12)] == [12]
    assert read_ids(db, "flint") == before == set(range(1, 13))


def test_read_range_past_the_end_or_on_missing_posts_is_quiet(db: Database, board: BoardService) -> None:
    for i in range(1, 4):
        make_post(board, "user", f"post {i}")
    assert [p.id for p in board.read_range("flint", 2, 99)] == [2, 3]
    assert read_ids(db, "flint") == {2, 3}
    assert board.read_range("flint", 50, 50) == []
    assert read_ids(db, "flint") == {2, 3}


def test_read_range_with_mark_read_false_is_a_pure_peek(db: Database, board: BoardService) -> None:
    for i in range(1, 6):
        make_post(board, "user", f"post {i}")
    assert [p.id for p in board.read_range("flint", 2, 4, mark_read=False)] == [2, 3, 4]
    assert read_ids(db, "flint") == set()


def test_reading_a_range_for_one_agent_does_not_touch_another(db: Database, board: BoardService) -> None:
    for i in range(1, 6):
        make_post(board, "user", f"post {i}")
    board.read_range("flint", 1, 5)
    assert read_ids(db, "cedar") == set()


def test_out_of_order_waking_post_leaves_the_earlier_backlog_unread(db: Database, board: BoardService) -> None:
    for i in range(1, 6):
        make_post(board, "heron", f"background chatter {i}")  # 1..5, nobody woken
    waking = make_post(board, "cedar", "@flint this one is for you")  # 6
    board.mark_posts_read("flint", [waking.id])  # what ack_wake does
    assert read_ids(db, "flint") == {6}
    assert board.unread_summary("flint").count == 5
    assert [p.id for p in board.read_unread("flint")] == [1, 2, 3, 4, 5]
    assert board.unread_summary("flint").count == 0


def test_mark_posts_read_is_selective_idempotent_and_accepts_any_iterable(db: Database, board: BoardService) -> None:
    for i in range(1, 7):
        make_post(board, "user", f"post {i}")
    board.mark_posts_read("flint", {2, 4})
    board.mark_posts_read("flint", (p for p in (4, 5)))
    board.mark_posts_read("flint", [])
    board.mark_posts_read("flint", [2])
    assert read_ids(db, "flint") == {2, 4, 5}
    assert [p.id for p in board.read_unread("flint", mark_read=False)] == [1, 3, 6]


# ==================================================================================================
# BoardService: list_posts search / author filter
# ==================================================================================================
def seed_search_board(board: BoardService) -> None:
    make_post(board, "user", "Design the Parser plan")  # 1
    make_post(board, "heron", "Lexer done, see plan.md")  # 2
    make_post(board, "cedar", "@heron progress 100% done")  # 3
    make_post(board, "system", "cedar has failed")  # 4
    make_post(board, "cedar", "progress 1000 files; a_b and axb")  # 5
    make_post(board, "heron", "l'école ouvre demain")  # 6


def ids(posts: list[PostView]) -> list[int]:
    return [p.id for p in posts]


def test_list_posts_without_filters_is_every_post_in_order(board: BoardService) -> None:
    seed_search_board(board)
    assert ids(board.list_posts()) == [1, 2, 3, 4, 5, 6]


def test_empty_string_filters_mean_no_filter(board: BoardService) -> None:
    """The page sends ``?search=&author=`` with empty values when the boxes are cleared."""
    seed_search_board(board)
    assert ids(board.list_posts(search="", author="")) == [1, 2, 3, 4, 5, 6]
    assert ids(board.list_posts(search=None, author=None)) == [1, 2, 3, 4, 5, 6]


def test_search_is_a_case_insensitive_substring_match_on_the_body(board: BoardService) -> None:
    seed_search_board(board)
    assert ids(board.list_posts(search="plan")) == [1, 2]
    assert ids(board.list_posts(search="PLAN")) == [1, 2]
    assert ids(board.list_posts(search="pLaN.Md")) == [2]
    assert ids(board.list_posts(search="nothing like this")) == []


def test_search_looks_at_bodies_only_not_author_names(board: BoardService) -> None:
    seed_search_board(board)
    # heron authored posts 2 and 6 but only post 3 (by cedar) and none other has "heron" in the body.
    assert ids(board.list_posts(search="heron")) == [3]


def test_search_treats_sql_wildcards_literally(board: BoardService) -> None:
    seed_search_board(board)
    assert ids(board.list_posts(search="100%")) == [3]
    assert ids(board.list_posts(search="a_b")) == [5]
    assert ids(board.list_posts(search="%")) == [3]
    assert ids(board.list_posts(search="_")) == [5]


def test_search_is_case_insensitive_beyond_ascii(board: BoardService) -> None:
    seed_search_board(board)
    assert ids(board.list_posts(search="L'ÉCOLE")) == [6]


def test_search_text_is_never_interpreted_as_sql(board: BoardService) -> None:
    seed_search_board(board)
    assert board.list_posts(search="x'; DROP TABLE posts; --") == []
    assert board.list_posts(search='" OR 1=1 --') == []
    assert ids(board.list_posts()) == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize(
    ("author", "expected"),
    [("user", [1]), ("system", [4]), ("heron", [2, 6]), ("cedar", [3, 5]), ("flint", []), ("ghost", [])],
)
def test_author_filter_covers_user_system_and_agents(board: BoardService, author: str, expected: list[int]) -> None:
    seed_search_board(board)
    assert ids(board.list_posts(author=author)) == expected


def test_search_and_author_filters_combine_with_and(board: BoardService) -> None:
    seed_search_board(board)
    assert ids(board.list_posts(search="progress", author="cedar")) == [3, 5]
    assert ids(board.list_posts(search="progress", author="heron")) == []
    assert ids(board.list_posts(search="plan", author="user")) == [1]


def test_listing_never_marks_anything_read(db: Database, board: BoardService) -> None:
    seed_search_board(board)
    board.list_posts(search="plan")
    board.list_posts(author="user")
    assert read_ids(db, "flint") == set()
    assert board.unread_summary("flint").count == 6
