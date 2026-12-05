"""``SessionEngine`` state machine: waking rules, wakes in flight, the atomic pre-idle check, quiet vs
stalled, pause / interrupt / failure / restart controls, direct messages, resume and Mac-sleep-safe heartbeats.

Contract: ``contracts/API_CONTRACTS.md`` section 2 (``SessionEngine``), SPEC.md "Session lifetime",
"Direct messages and replies", "Controls" and "Failed agents".  The engine is driven the way the HTTP
routes drive it; nothing sleeps and the only clocks are the explicit ``now_mono`` / ``now_wall`` arguments.
Helpers (``h.begin()``, ``h.ack()``, ``h.make_idle()`` ...) live in ``sc_support.py``.
"""
from __future__ import annotations

import re
import sys
import threading
from typing import Any

import pytest
from sc_support import AgentFailedError, Harness, put_file, run_shared_command

# isort: split
from board_harness.server.state.engine import SessionEngine

BOARD_SEGMENT = re.compile(r"^board: (\d+) unread(?: \(([^)]*)\))?(?:, (\d+) mentions you)?$")


def parse_board_segment(segment: str) -> tuple[int, set[str], int]:
    match = BOARD_SEGMENT.match(segment)
    assert match is not None, f"unexpected board segment: {segment!r}"
    authors = set(match.group(2).split(", ")) if match.group(2) else set()
    return int(match.group(1)), authors, int(match.group(3) or 0)


def race_turn_end_against_user_post(h: Harness, trial: int) -> dict[str, Any]:
    """Run heron's ``complete_turn`` and a user post on two threads released by the same barrier."""
    barrier = threading.Barrier(2)
    outcome: dict[str, Any] = {}

    def ender() -> None:
        barrier.wait(timeout=10)
        outcome["resp"] = h.engine.complete_turn("heron", "")

    def poster() -> None:
        barrier.wait(timeout=10)
        outcome["post"] = h.engine.post_from_user(f"message {trial}")

    threads = [threading.Thread(target=ender), threading.Thread(target=poster)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return outcome


# ==================================================================================================
# Waking rules
# ==================================================================================================
class TestWakingRules:
    def test_mention_wakes_only_the_named_idle_agent(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_agent("heron", "@cedar can you check the lexer?")
        assert post.mentions == ["cedar"]
        assert post.woke_agents == ["cedar"]
        h.assert_wake_pending("cedar", "mention")
        assert h.wake_post_ids("cedar") == [post.id]
        assert h.state("flint") == "idle"
        assert h.state("heron") == "working"

    def test_a_quoted_mention_still_wakes(self, h: Harness) -> None:
        h.begin()
        h.make_idle("heron", "flint")
        post = h.engine.post_from_agent("cedar", 'Per the plan, "@heron" owns the lexer.')
        assert post.woke_agents == ["heron"]
        h.assert_wake_pending("heron", "mention")

    def test_mentions_are_case_insensitive(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_agent("heron", "@CEDAR please look, @Flint too")
        assert sorted(post.woke_agents) == ["cedar", "flint"]

    def test_at_all_wakes_every_idle_peer_but_not_the_working_author(self, h: Harness) -> None:
        h.begin()
        h.make_idle("heron", "flint")
        post = h.engine.post_from_agent("cedar", "@all status check")
        assert sorted(post.woke_agents) == ["flint", "heron"]
        assert h.state("cedar") == "working"
        h.assert_wake_pending("heron", "mention")
        h.assert_wake_pending("flint", "mention")

    def test_at_all_never_wakes_an_idle_author(self, h: Harness) -> None:
        """A detached background job can post after its agent's turn ended: the author is idle then."""
        h.begin()
        h.make_idle("heron", "cedar", "flint")
        post = h.engine.post_from_agent("cedar", "@all background build finished")
        assert sorted(post.woke_agents) == ["flint", "heron"]
        assert h.state("cedar") == "idle"
        assert post.id in h.read_ids("cedar")

    def test_mentioning_yourself_wakes_nobody(self, h: Harness) -> None:
        h.begin()
        h.make_idle("heron", "cedar", "flint")
        post = h.engine.post_from_agent("heron", "note to self @heron")
        assert post.woke_agents == []
        assert h.state("heron") == "idle"

    def test_user_post_wakes_every_idle_agent_even_without_a_mention(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_user("Any update?")
        assert post.author == "user"
        assert post.mentions == []
        assert sorted(post.woke_agents) == ["cedar", "flint"]
        h.assert_wake_pending("cedar", "user_post")
        h.assert_wake_pending("flint", "user_post")

    def test_user_post_naming_one_agent_still_wakes_all_idle_agents(self, h: Harness) -> None:
        h.begin()
        h.make_idle("heron", "cedar")
        post = h.engine.post_from_user("@heron please look at the grammar")
        assert sorted(post.woke_agents) == ["cedar", "heron"]
        assert h.state("flint") == "working"

    def test_an_agent_post_that_mentions_no_one_wakes_nobody(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_agent("heron", "FYI the lexer is done")
        assert post.mentions == []
        assert post.woke_agents == []
        assert h.state("cedar") == h.state("flint") == "idle"
        assert post.id in h.unread_ids("cedar")

    def test_mentioning_user_wakes_no_agent_but_notifies_the_user(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_agent("heron", "@user the lexer is ready for review")
        assert post.mentions == ["user"]
        assert post.woke_agents == []
        assert post.notified_user is True
        assert h.state("cedar") == h.state("flint") == "idle"

    def test_notified_user_is_only_set_for_agent_posts_that_really_mention_user(self, h: Harness) -> None:
        h.begin()
        plain = h.engine.post_from_agent("heron", "nothing for the user here")
        quoted = h.engine.post_from_agent("heron", "> @user earlier\n```\n@user\n```\nnope")
        by_user = h.engine.post_from_user("@user (talking to myself)")
        system = h.engine.post_system_notice("@user heads up")
        assert [p.notified_user for p in (plain, quoted, by_user, system)] == [False, False, False, False]
        again = h.engine.post_from_agent("cedar", 'ping "@user" and @USER')
        assert again.notified_user is True

    def test_mentions_inside_fences_and_blockquotes_wake_nobody(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_agent("heron", "```\n@cedar\n```\n> @flint\nnothing for you")
        assert post.mentions == []
        assert post.woke_agents == []

    def test_paused_and_failed_agents_are_never_woken(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.pause_agent("cedar")
        h.engine.mark_agent_failed("flint", "boom")
        assert (h.state("cedar"), h.state("flint")) == ("paused", "failed")
        assert h.engine.post_from_user("hello?").woke_agents == []
        assert h.engine.post_from_agent("heron", "@all anyone?").woke_agents == []
        assert h.engine.post_from_agent("heron", "@cedar @flint ping").woke_agents == []
        assert (h.state("cedar"), h.state("flint")) == ("paused", "failed")

    def test_a_working_agent_is_not_interrupted_and_sees_posts_in_its_status_line(self, h: Harness) -> None:
        h.begin()
        seq_before = h.wake_seq("heron")
        by_user = h.engine.post_from_user("new information")
        by_peer = h.engine.post_from_agent("cedar", "@heron have you seen this?")
        assert by_user.woke_agents == []
        assert by_peer.woke_agents == []
        assert h.state("heron") == "working"
        assert h.wake_seq("heron") == seq_before
        count, authors, mentions = parse_board_segment(h.engine.fetch_status_line("heron").board_segment)
        assert (count, authors, mentions) == (2, {"user", "cedar"}, 1)

    def test_system_failure_notice_wakes_idle_peers_exactly_once(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        view = h.engine.mark_agent_failed("heron", "wrapper crashed")
        assert view.state == "failed"
        assert view.last_failure_reason == "wrapper crashed"
        notices = h.system_posts()
        assert len(notices) == 1
        assert "heron" in notices[0].body
        assert sorted(notices[0].woke_agents) == ["cedar", "flint"]
        h.assert_wake_pending("cedar", "system_failure")
        h.assert_wake_pending("flint", "system_failure")
        assert h.wake_post_ids("cedar") == [notices[0].id]

    def test_system_notice_wakes_only_when_asked_and_never_the_excluded_agent(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        calm = h.engine.post_system_notice("Scheduled maintenance at noon")
        assert calm.author == "system"
        assert calm.woke_agents == []
        loud = h.engine.post_system_notice("heron needs attention", wake_idle_peers=True, exclude_agent="cedar")
        assert loud.woke_agents == ["flint"]
        assert h.state("cedar") == "idle"

    def test_rejected_posts_change_nothing(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        before = [p.id for p in h.posts()]
        for attempt in (
            lambda: h.engine.post_from_user("   "),
            lambda: h.engine.post_from_user("x" * 65_537),
            lambda: h.engine.post_from_agent("heron", ""),
            lambda: h.engine.post_from_agent("heron", "@cedar " + "y" * 65_536),
        ):
            with pytest.raises(ValueError):
                attempt()
        assert [p.id for p in h.posts()] == before
        assert h.state("cedar") == h.state("flint") == "idle"


# ==================================================================================================
# Wakes in flight
# ==================================================================================================
class TestWakeInFlight:
    def test_a_woken_agent_is_not_idle_so_the_stall_check_waits_for_it(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_agent("heron", "@cedar please verify the grammar")
        assert h.state("cedar") == "wake_in_flight"
        resp = h.finish("heron")
        assert resp.action == "idle"
        assert h.session_status() == "active"  # not quiet, not stalled: cedar is about to run
        assert h.state("flint") == "idle"  # flint holds 1 unread but nobody is nudged yet

        h.ack("cedar")
        assert post.id in h.read_ids("cedar")
        h.finish("cedar")
        # Now everybody is idle and flint is the only holder of unread posts -> exactly one nudge for flint.
        h.assert_wake_pending("flint", "stall_nudge")
        assert h.state("heron") == h.state("cedar") == "idle"

    def test_waking_posts_stay_unread_until_the_wake_is_acknowledged(self, h: Harness) -> None:
        post = h.engine.post_from_user("hello everyone")
        assert post.id == 1
        assert h.state("cedar") == "wake_in_flight"
        assert h.read_ids("cedar") == set()
        assert h.unread_count("cedar") == 1
        assert h.wake_post_ids("cedar") == [1]

        h.ack("cedar")
        assert h.read_ids("cedar") == {1}
        assert h.unread_count("cedar") == 0
        assert h.unread_count("heron") == 1  # acks are per agent

    def test_posts_stay_unread_if_the_agent_crashes_before_acknowledging(self, h: Harness) -> None:
        post = h.engine.post_from_user("go")
        h.engine.mark_agent_failed("heron", "container died before the wake was delivered")
        assert h.state("heron") == "failed"
        assert post.id not in h.read_ids("heron")
        assert post.id in h.unread_ids("heron")

        view = h.engine.restart_agent("heron")
        assert view.internal_state == "idle"
        assert post.id in h.unread_ids("heron")

    def test_an_ack_with_the_wrong_wake_seq_is_rejected_and_changes_nothing(self, h: Harness) -> None:
        h.engine.post_from_user("go")
        seq = h.wake_seq("cedar")
        assert seq >= 1
        assert h.engine.ack_wake("cedar", seq + 1) is False
        assert h.engine.ack_wake("cedar", 0) is False
        assert h.state("cedar") == "wake_in_flight"
        assert h.read_ids("cedar") == set()
        assert h.engine.ack_wake("cedar", seq) is True
        assert h.state("cedar") == "working"

    def test_acking_an_idle_agent_is_rejected(self, h: Harness) -> None:
        assert h.engine.ack_wake("heron", 1) is False
        assert h.state("heron") == "idle"

    def test_acking_a_dm_wake_marks_the_message_delivered(self, h: Harness) -> None:
        dm = h.engine.send_dm_from_user("heron", "please check the parser")
        assert dm.delivered is False
        assert h.dm_rows("heron")[0]["delivered"] == 0
        assert h.wake_dm_ids("heron") == [dm.id]
        h.ack("heron")
        assert h.dm_rows("heron")[0]["delivered"] == 1

    def test_wake_seq_increases_with_every_wake_and_agents_already_woken_are_not_woken_again(self, h: Harness) -> None:
        h.engine.post_from_user("one")
        first = h.wake_seq("cedar")
        h.ack("cedar")
        h.finish("cedar")
        second_post = h.engine.post_from_user("two")
        assert second_post.woke_agents == ["cedar"]  # heron / flint are still waiting on wake #1
        assert h.wake_seq("cedar") > first

    def test_turn_number_counts_acknowledged_turns(self, h: Harness) -> None:
        assert h.turn_number("cedar") == 0
        h.engine.post_from_user("one")
        h.ack("cedar")
        assert h.turn_number("cedar") == 1
        h.finish("cedar")
        h.engine.post_from_user("two")
        h.ack("cedar")
        assert h.turn_number("cedar") == 2

    def test_a_second_waking_post_before_the_ack_is_never_lost(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        first = h.engine.post_from_agent("heron", "@cedar a")
        second = h.engine.post_from_agent("flint", "@cedar b")  # flint is idle (background job)
        assert first.woke_agents == ["cedar"]
        assert second.woke_agents == []  # cedar is already woken, not idle
        h.ack("cedar")
        assert first.id in h.read_ids("cedar")
        resp = h.finish("cedar")
        if second.id in h.read_ids("cedar"):  # design 1: merged into the wake payload
            assert resp.action == "idle"
        else:  # design 2: caught by the atomic pre-idle check
            assert resp.action == "continue"
            assert resp.wake is not None
            assert [p.id for p in resp.wake.posts] == [second.id]


# ==================================================================================================
# The atomic pre-idle check at the end of a turn
# ==================================================================================================
class TestAtomicPreIdleCheck:
    def test_a_waking_post_after_the_last_status_line_turns_idle_into_a_new_turn(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        old_seq = h.wake_seq("heron")
        post = h.engine.post_from_user("Also handle unicode identifiers")
        assert "heron" not in post.woke_agents

        resp = h.finish("heron", "all done")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert resp.wake.reason == "user_post"
        assert [p.id for p in resp.wake.posts] == [post.id]
        assert resp.wake.wake_seq > old_seq
        assert h.state("heron") == "wake_in_flight"
        assert post.id in h.unread_ids("heron")  # unread until the new wake is acknowledged
        assert h.session_status() == "active"

        assert h.engine.ack_wake("heron", resp.wake.wake_seq) is True
        assert post.id in h.read_ids("heron")
        assert h.turn_number("heron") == 2

    def test_a_post_that_was_shown_in_the_status_line_does_not_continue_the_turn(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        post = h.engine.post_from_user("Also handle unicode identifiers")
        status = h.engine.fetch_status_line("heron")
        assert status.last_seen_board_post_id == post.id
        assert parse_board_segment(status.board_segment) == (1, {"user"}, 0)
        resp = h.finish("heron")
        assert resp.action == "idle"
        assert post.id in h.unread_ids("heron")  # the agent chose not to read it

    def test_a_post_landing_right_after_the_status_line_is_still_caught(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.fetch_status_line("heron")  # the last status line the agent saw...
        late = h.engine.post_from_user("one more thing")  # ...then a post lands...
        resp = h.finish("heron")  # ...and the turn ends immediately.
        assert resp.action == "continue"
        assert resp.wake is not None
        assert [p.id for p in resp.wake.posts] == [late.id]

    def test_a_peer_mention_after_the_status_line_continues_the_turn(self, h: Harness) -> None:
        h.begin()
        h.make_idle("flint")
        h.engine.fetch_status_line("heron")
        post = h.engine.post_from_agent("cedar", "@heron I need your answer")
        resp = h.finish("heron")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert resp.wake.reason == "mention"
        assert [p.id for p in resp.wake.posts] == [post.id]

    def test_your_own_at_all_does_not_continue_your_own_turn(self, h: Harness) -> None:
        h.begin()
        h.make_idle("flint")
        h.engine.post_from_agent("heron", "@all sync up")
        assert h.finish("heron").action == "idle"

    def test_a_peer_at_all_after_the_status_line_continues_the_turn(self, h: Harness) -> None:
        h.begin()
        h.make_idle("flint")
        post = h.engine.post_from_agent("cedar", "@all heads up")
        resp = h.finish("heron")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert [p.id for p in resp.wake.posts] == [post.id]

    def test_a_post_that_mentions_nobody_is_not_a_waking_post(self, h: Harness) -> None:
        h.begin()
        post = h.engine.post_from_agent("cedar", "just thinking out loud")
        resp = h.finish("heron")
        assert resp.action == "idle"
        assert post.id in h.unread_ids("heron")

    def test_a_mention_inside_a_code_fence_is_not_a_waking_post(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "```\n@heron\n```")
        assert h.finish("heron").action == "idle"

    def test_a_queued_direct_message_that_was_never_delivered_continues_the_turn(self, h: Harness) -> None:
        h.begin()
        seq = h.wake_seq("heron")
        dm = h.engine.send_dm_from_user("heron", "also check the tokenizer")
        assert h.state("heron") == "working"  # queued for mid-turn delivery, turn is not cancelled
        assert h.wake_seq("heron") == seq
        assert h.dm_rows("heron")[0]["delivered"] == 0

        resp = h.finish("heron", "done with the first thing")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert resp.wake.reason == "dm"
        assert [d.id for d in resp.wake.direct_messages] == [dm.id]
        assert h.state("heron") == "wake_in_flight"
        assert h.dm_rows("heron", "user_to_agent")[0]["delivered"] == 0
        h.engine.ack_wake("heron", resp.wake.wake_seq)
        assert h.dm_rows("heron", "user_to_agent")[0]["delivered"] == 1

    def test_a_failure_notice_after_the_status_line_continues_the_turn(self, h: Harness) -> None:
        h.begin()
        h.engine.mark_agent_failed("cedar", "boom")
        resp = h.finish("heron")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert resp.wake.reason == "system_failure"

    def test_an_explicit_last_seen_post_id_covers_posts_up_to_that_id(self, h: Harness) -> None:
        h.begin()
        post = h.engine.post_from_user("seen by the wrapper")
        assert h.finish("heron", last_seen_post_id=post.id).action == "idle"

    def test_an_explicit_last_seen_post_id_older_than_a_waking_post_continues(self, h: Harness) -> None:
        h.begin()
        post = h.engine.post_from_user("unseen")
        resp = h.finish("heron", last_seen_post_id=post.id - 1)
        assert resp.action == "continue"
        assert resp.wake is not None
        assert [p.id for p in resp.wake.posts] == [post.id]

    def test_an_agent_paused_during_its_turn_settles_into_paused_instead_of_continuing(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.pause_agent("heron")
        post = h.engine.post_from_user("this must not restart a paused agent")
        resp = h.finish("heron")
        assert resp.action == "paused"
        assert h.state("heron") == "paused"
        assert post.id in h.unread_ids("heron")

    def test_every_unseen_waking_post_is_delivered_in_order_and_the_rest_is_only_counted(self, h: Harness) -> None:
        h.begin()
        first = h.engine.post_from_user("one")
        second = h.engine.post_from_agent("cedar", "@heron two")
        quiet = h.engine.post_from_agent("cedar", "no mention here")
        resp = h.finish("heron")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert [p.id for p in resp.wake.posts] == [first.id, second.id]
        assert resp.wake.other_unread_count == 1
        assert h.engine.ack_wake("heron", resp.wake.wake_seq) is True
        assert h.unread_ids("heron") == [quiet.id]
        assert h.finish("heron").action == "idle"

    def test_the_post_that_woke_an_agent_does_not_wake_it_again_when_its_turn_ends(self, h: Harness) -> None:
        h.begin()
        assert h.finish("heron").action == "idle"  # no status line was ever fetched in this turn

    def test_status_line_cursors_are_per_agent(self, h: Harness) -> None:
        h.begin()
        post = h.engine.post_from_user("for everyone")
        h.engine.fetch_status_line("heron")
        assert h.finish("heron").action == "idle"
        resp = h.finish("cedar")
        assert resp.action == "continue"
        assert resp.wake is not None
        assert [p.id for p in resp.wake.posts] == [post.id]

    def test_concurrent_turn_end_and_user_post_never_lose_the_wake(self, h: Harness) -> None:
        """Whatever the interleaving, the post must either continue the turn or wake the now-idle agent."""
        h.begin()
        previous = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)  # force frequent thread switches so a non-atomic check/set would be caught
        try:
            for trial in range(150):
                outcome = race_turn_end_against_user_post(h, trial)
                assert set(outcome) == {"resp", "post"}, f"trial {trial}: a thread crashed or hung"
                continued = outcome["resp"].action == "continue"
                assert continued or h.state("heron") == "wake_in_flight", f"trial {trial}: the waking post was lost"
                h.ack("heron")
        finally:
            sys.setswitchinterval(previous)


# ==================================================================================================
# Status line
# ==================================================================================================
class TestStatusLine:
    def test_zero_unread_and_no_shared_changes(self, h: Harness) -> None:
        status = h.engine.fetch_status_line("heron")
        assert status.board_segment == "board: 0 unread"
        assert status.shared_segment == ""
        assert status.last_seen_board_post_id == 0
        assert status.last_status_shared_seq == 0

    def test_board_segment_names_authors_and_counts_mentions_of_you(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "@heron ping")
        h.engine.post_from_agent("flint", "hello")
        assert parse_board_segment(h.engine.fetch_status_line("heron").board_segment) == (
            2,
            {"cedar", "flint"},
            1,
        )
        assert h.engine.fetch_status_line("cedar").board_segment == "board: 1 unread (flint)"
        assert h.engine.fetch_status_line("flint").board_segment == "board: 1 unread (cedar)"

    def test_the_mentions_suffix_is_present_exactly_when_something_mentions_you(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "@heron ping")
        assert h.engine.fetch_status_line("heron").board_segment == "board: 1 unread (cedar), 1 mentions you"
        h.engine.post_from_agent("cedar", "@all everyone")
        assert h.engine.fetch_status_line("heron").board_segment.endswith(", 2 mentions you")

    def test_fetching_a_status_line_never_marks_posts_read(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "hello")
        for _ in range(3):
            assert h.engine.fetch_status_line("heron").board_segment == "board: 1 unread (cedar)"
        h.board.read_unread("heron")
        assert h.engine.fetch_status_line("heron").board_segment == "board: 0 unread"

    def test_the_cursors_advance_atomically_with_each_fetch(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "one")
        last = h.engine.post_from_agent("cedar", "two")
        status = h.engine.fetch_status_line("heron")
        assert status.last_seen_board_post_id == last.id
        assert int(h.agent_row("heron")["last_seen_board_post_id"]) == last.id

    def test_shared_segment_lists_changes_by_others_once(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1.0, end=2.0, write={"plan.md": "# plan\n"})
        status = h.engine.fetch_status_line("cedar")
        assert status.shared_segment == "shared: 1 changed (plan.md by heron)"
        assert status.last_status_shared_seq >= 1
        assert h.engine.fetch_status_line("cedar").shared_segment == ""  # already shown
        assert h.engine.fetch_status_line("heron").shared_segment == ""  # your own change is not news

    def test_out_of_command_files_show_without_an_author(self, h: Harness) -> None:
        put_file(h.shared_root, "drop.txt", "dropped from the Mac")
        h.shared.poll_out_of_command()
        assert h.engine.fetch_status_line("cedar").shared_segment == "shared: 1 changed (drop.txt)"


# ==================================================================================================
# quiet / stalled / the single stall nudge
# ==================================================================================================
class TestQuietAndStall:
    def test_everyone_idle_with_nothing_unread_is_quiet_and_nobody_is_nudged(self, h: Harness) -> None:
        h.begin()
        h.make_idle("heron", "cedar")
        assert h.session_status() == "active"
        h.make_idle("flint")
        assert h.session_status() == "quiet"
        h.assert_no_wake_anywhere()
        assert {h.state(n) for n in h.agents} == {"idle"}

    def test_a_quiet_session_becomes_active_again_when_the_user_posts(self, h: Harness) -> None:
        h.begin()
        h.make_idle("heron", "cedar", "flint")
        assert h.session_status() == "quiet"
        h.engine.post_from_user("one more thing")
        assert h.session_status() == "active"

    def test_everyone_idle_with_unread_posts_nudges_each_holder_exactly_once(self, h: Harness) -> None:
        h.begin()
        post = h.engine.post_from_agent("heron", "FYI the lexer is done")  # mentions nobody
        h.make_idle("cedar", "flint")
        resp = h.finish("heron")  # last one to go idle: heron holds nothing unread
        assert resp.action == "idle"
        h.assert_wake_pending("cedar", "stall_nudge")
        h.assert_wake_pending("flint", "stall_nudge")
        assert h.state("heron") == "idle"
        assert h.wake_post_ids("cedar") == []  # a nudge states facts; it carries no posts
        assert h.unread_count("cedar") == 1  # and reading stays the agent's choice
        assert int(h.session_row()["stall_nudged_at_post_id"]) == post.id
        assert h.session_status() == "active"

    def test_an_agent_that_goes_idle_last_while_holding_unread_is_nudged_too(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("heron", "cedar")
        resp = h.finish("flint")
        h.assert_wake_pending("flint", "stall_nudge", resp)
        h.assert_wake_pending("cedar", "stall_nudge")

    def test_only_agents_holding_unread_posts_are_nudged(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar")
        h.board.read_unread("cedar")  # cedar read it and has nothing unread
        h.make_idle("flint")
        h.finish("heron")
        h.assert_wake_pending("flint", "stall_nudge")
        assert h.state("cedar") == "idle"
        assert h.state("heron") == "idle"

    def test_reading_after_a_nudge_and_choosing_silence_settles_quiet_not_stalled(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.board.read_unread("cedar")  # `board read`
        h.board.read_unread("flint")
        h.finish("cedar")  # ends the turn without posting
        assert h.session_status() == "active"  # flint is still working
        h.finish("flint")
        assert h.session_status() == "quiet"
        h.assert_no_wake_anywhere()
        assert {h.state(n) for n in h.agents} == {"idle"}

    def test_ending_the_turn_still_holding_unread_posts_is_stalled_with_no_second_nudge(self, h: Harness) -> None:
        h.begin()
        post = h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.finish("cedar")  # did not read
        h.finish("flint")
        assert h.session_status() == "stalled"
        h.assert_no_wake_anywhere()
        assert {h.state(n) for n in h.agents} == {"idle"}
        assert int(h.session_row()["stall_nudged_at_post_id"]) == post.id

    def test_one_agent_still_holding_unread_is_enough_to_be_stalled(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.board.read_unread("cedar")
        h.finish("cedar")
        h.finish("flint")  # flint never read it
        assert h.session_status() == "stalled"
        h.assert_no_wake_anywhere()

    def test_a_new_board_post_resets_the_stall_cycle(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.finish("cedar")
        h.finish("flint")
        assert h.session_status() == "stalled"

        fresh = h.engine.post_from_user("Any thoughts?")
        assert sorted(fresh.woke_agents) == sorted(h.agents)
        assert h.session_status() == "active"
        assert h.nudge_armed() is True
        for name in h.agents:
            h.ack(name)
        h.make_idle("heron", "cedar")
        resp = h.finish("flint")  # everyone silent again; cedar & flint still hold the first FYI post
        h.assert_wake_pending("flint", "stall_nudge", resp)
        h.assert_wake_pending("cedar", "stall_nudge")
        assert int(h.session_row()["stall_nudged_at_post_id"]) == fresh.id

    def test_an_agent_post_after_a_stall_also_resets_the_cycle(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.finish("cedar")
        h.finish("flint")
        assert h.session_status() == "stalled"

        h.dm_wake("heron", "what is the status?")
        update = h.engine.post_from_agent("heron", "Status: parser next")  # still mentions nobody
        h.finish("heron")
        h.assert_wake_pending("cedar", "stall_nudge")
        h.assert_wake_pending("flint", "stall_nudge")
        assert int(h.session_row()["stall_nudged_at_post_id"]) == update.id

    def test_a_direct_message_alone_does_not_reset_the_stall_cycle(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.finish("cedar")
        h.finish("flint")
        assert h.session_status() == "stalled"

        h.dm_wake("heron", "what is the status?")
        h.finish("heron", "Nothing new to report")
        assert h.session_status() == "stalled"
        h.assert_no_wake_anywhere()

    def test_a_paused_agent_is_outside_the_stall_check_and_is_not_nudged(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.engine.pause_agent("flint")
        h.finish("heron")
        h.assert_wake_pending("cedar", "stall_nudge")
        assert h.state("flint") == "paused"

    def test_a_paused_agents_unread_posts_do_not_prevent_quiet(self, h: Harness) -> None:
        h.begin()
        h.make_idle("flint")
        h.engine.pause_agent("flint")
        h.engine.post_from_agent("heron", "FYI for flint, who is paused")
        h.board.read_unread("cedar")
        h.make_idle("heron")
        h.finish("cedar")
        assert h.session_status() == "quiet"
        assert h.state("flint") == "paused"

    def test_a_failed_agent_is_outside_the_stall_check(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar")
        h.engine.mark_agent_failed("flint", "oom")  # the notice wakes idle cedar
        h.ack("cedar")  # reads the notice
        h.finish("cedar")
        h.engine.fetch_status_line("heron")
        h.board.read_unread("heron")
        h.finish("heron")
        assert h.session_status() == "quiet"
        assert h.state("flint") == "failed"

    def test_a_waking_failure_notice_is_not_itself_a_stall(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.mark_agent_failed("heron", "oom")
        assert h.session_status() == "active"
        h.assert_wake_pending("cedar", "system_failure")
        h.assert_wake_pending("flint", "system_failure")


# ==================================================================================================
# pause / unpause / interrupt one agent
# ==================================================================================================
class TestAgentControls:
    def test_pausing_an_idle_agent_takes_effect_immediately(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar")
        view = h.engine.pause_agent("cedar")
        assert view.name == "cedar"
        assert view.state == "paused"
        assert h.state("cedar") == "paused"

    def test_pausing_a_working_agent_does_not_interrupt_it(self, h: Harness) -> None:
        h.begin()
        view = h.engine.pause_agent("heron")
        assert view.internal_state == "working"  # the running turn (and its model calls) carry on
        assert h.state("heron") == "working"

        resp = h.finish("heron", "wrapping up")
        assert resp.action == "paused"
        assert h.state("heron") == "paused"
        assert [r["body"] for r in h.dm_rows("heron", "agent_to_user")] == ["wrapping up"]

    def test_unpause_returns_to_idle_with_unread_mentions_left_unread_and_no_auto_wake(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar")
        h.engine.pause_agent("cedar")
        mention = h.engine.post_from_agent("heron", "@cedar are you there?")
        assert mention.woke_agents == []
        view = h.engine.unpause_agent("cedar")
        assert view.state == "idle"
        assert h.state("cedar") == "idle"
        assert h.unread_ids("cedar") == [mention.id]

    def test_pause_and_unpause_are_idempotent(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar")
        h.engine.pause_agent("cedar")
        assert h.engine.pause_agent("cedar").state == "paused"
        h.engine.unpause_agent("cedar")
        assert h.state("cedar") == "idle"

    def test_unknown_agents_are_rejected(self, h: Harness) -> None:
        for call in (h.engine.pause_agent, h.engine.unpause_agent, h.engine.interrupt_agent):
            with pytest.raises((KeyError, LookupError, ValueError)):
                call("ghost")

    def test_interrupting_a_working_agent_idles_it_and_it_can_be_woken_again(self, h: Harness) -> None:
        h.begin()
        view = h.engine.interrupt_agent("heron")
        assert view.internal_state == "idle"
        assert h.state("heron") == "idle"
        post = h.engine.post_from_user("Carry on, heron")
        assert post.woke_agents == ["heron"]  # cedar / flint are still working

    def test_interrupting_an_idle_agent_is_a_no_op(self, h: Harness) -> None:
        view = h.engine.interrupt_agent("heron")
        assert view.internal_state == "idle"
        assert h.state("heron") == "idle"

    def test_interrupting_a_woken_but_not_started_agent_voids_the_wake(self, h: Harness) -> None:
        post = h.engine.post_from_user("go")
        h.engine.interrupt_agent("heron")
        assert h.state("heron") == "idle"
        assert post.id in h.unread_ids("heron")

    def test_mark_agent_failed_posts_one_notice_even_when_reported_twice(self, h: Harness) -> None:
        h.begin()
        first = h.engine.mark_agent_failed("heron", "model calls keep failing")
        again = h.engine.mark_agent_failed("heron", "heartbeat missed")
        assert first.state == again.state == "failed"
        assert len(h.system_posts()) == 1
        assert first.last_failed_at is not None
        assert first.container_alive is True

    def test_a_dead_container_is_recorded_on_the_agent(self, h: Harness) -> None:
        h.begin()
        view = h.engine.mark_agent_failed("heron", "container exited with 137", container_alive=False)
        assert view.container_alive is False
        assert int(h.agent_row("heron")["container_alive"]) == 0

    def test_restart_brings_the_agent_back_idle_and_posts_a_recovery_notice(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.mark_agent_failed("heron", "wrapper crashed")
        failure_notice = h.system_posts()[0]
        h.ack("cedar")
        h.ack("flint")
        h.make_idle("cedar", "flint")  # heron is failed, so this settles the session quiet
        assert h.session_status() == "quiet"
        view = h.engine.restart_agent("heron")
        assert view.state == "idle"
        assert view.container_alive is True
        assert view.last_restarted_at is not None
        recovery = h.system_posts()[-1]
        assert recovery.id != failure_notice.id
        assert recovery.author == "system"
        assert "heron" in recovery.body
        assert recovery.woke_agents == []  # only the *failure* notice wakes idle peers (cedar / flint were idle)

    def test_a_restarted_agent_can_be_woken_again(self, h: Harness) -> None:
        h.begin()
        h.engine.mark_agent_failed("heron", "wrapper crashed")
        h.engine.restart_agent("heron")
        post = h.engine.post_from_user("welcome back")
        assert post.woke_agents == ["heron"]


# ==================================================================================================
# pause / unpause the whole session
# ==================================================================================================
class TestSessionPause:
    def test_pausing_the_session_interrupts_every_working_agent(self, h: Harness) -> None:
        h.begin()
        h.make_idle("flint")
        snap = h.engine.pause_session()
        assert snap.session.status == "paused"
        assert h.session_status() == "paused"
        assert {a.state for a in snap.agents} <= {"idle", "paused"}
        assert {h.state(n) for n in h.agents}.isdisjoint({"working", "wake_in_flight"})

    def test_interrupting_a_woken_agent_leaves_its_waking_post_unread(self, h: Harness) -> None:
        post = h.engine.post_from_user("go")
        h.engine.pause_session()
        h.assert_no_wake_anywhere()
        for name in h.agents:
            assert post.id in h.unread_ids(name)

    def test_nothing_wakes_while_the_session_is_paused(self, h: Harness) -> None:
        h.begin()
        h.engine.pause_session()
        assert h.engine.post_from_user("Anyone there?").woke_agents == []
        assert h.engine.post_from_agent("heron", "@cedar hello").woke_agents == []
        h.assert_no_wake_anywhere()

    def test_unpausing_leaves_agents_idle_and_unread_until_something_new_arrives(self, h: Harness) -> None:
        h.begin()
        h.engine.pause_session()
        held = h.engine.post_from_user("While you were paused")
        snap = h.engine.unpause_session()
        assert snap.session.status != "paused"
        assert {a.name: a.internal_state for a in snap.agents} == {n: "idle" for n in h.agents}
        h.assert_no_wake_anywhere()
        for name in h.agents:
            assert held.id in h.unread_ids(name)
        fresh = h.engine.post_from_user("Back to work")
        assert sorted(fresh.woke_agents) == sorted(h.agents)

    def test_session_pause_does_not_change_individually_paused_or_failed_agents(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.pause_agent("cedar")
        h.engine.mark_agent_failed("flint", "oom")
        h.engine.pause_session()
        snap = h.engine.unpause_session()
        assert {a.name: a.internal_state for a in snap.agents} == {
            "heron": "idle",
            "cedar": "paused",
            "flint": "failed",
        }

    def test_pausing_twice_is_harmless(self, h: Harness) -> None:
        h.begin()
        h.engine.pause_session()
        assert h.engine.pause_session().session.status == "paused"
        assert h.engine.unpause_session().session.status != "paused"


# ==================================================================================================
# direct messages
# ==================================================================================================
class TestDirectMessages:
    def test_a_dm_to_an_idle_agent_wakes_only_that_agent_and_never_touches_the_board(self, h: Harness) -> None:
        dm = h.engine.send_dm_from_user("heron", "please look at the lexer")
        assert dm.direction == "user_to_agent"
        assert dm.agent_name == "heron"
        assert dm.body == "please look at the lexer"
        assert dm.delivered is False
        assert dm.id >= 1
        h.assert_wake_pending("heron", "dm")
        assert h.wake_dm_ids("heron") == [dm.id]
        assert h.state("cedar") == h.state("flint") == "idle"
        assert h.posts() == []

    def test_a_dm_to_a_working_agent_is_queued_without_cancelling_the_turn(self, h: Harness) -> None:
        h.begin()
        seq = h.wake_seq("heron")
        dm = h.engine.send_dm_from_user("heron", "one more requirement")
        assert h.state("heron") == "working"
        assert h.wake_seq("heron") == seq
        assert dm.delivered is False
        assert h.dm_rows("heron", "user_to_agent")[0]["delivered"] == 0
        assert [p.id for p in h.posts()] == [1]

    def test_a_dm_to_a_paused_agent_runs_exactly_one_turn_and_returns_to_paused(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        h.engine.pause_agent("cedar")
        dm = h.engine.send_dm_from_user("cedar", "quick question")
        h.assert_wake_pending("cedar", "dm")
        assert h.wake_dm_ids("cedar") == [dm.id]
        h.ack("cedar")

        on_board = h.engine.post_from_user("hello board")  # lands while cedar runs its DM turn
        assert on_board.woke_agents == ["flint"]  # paused cedar is cut off from the board

        resp = h.finish("cedar", "here is my answer")
        assert resp.action == "paused"
        assert h.state("cedar") == "paused"
        later = h.engine.post_from_agent("heron", "@cedar are you there?")
        assert later.woke_agents == []
        assert h.unread_ids("cedar") == [on_board.id, later.id]

    def test_a_dm_to_a_failed_agent_fails_fast_and_stores_nothing(self, h: Harness) -> None:
        h.engine.mark_agent_failed("heron", "oom")
        with pytest.raises(AgentFailedError):
            h.engine.send_dm_from_user("heron", "are you ok?")
        assert h.dm_rows("heron") == []
        assert h.state("heron") == "failed"

    def test_agent_failed_error_is_an_ordinary_exception_type(self) -> None:
        assert issubclass(AgentFailedError, Exception)

    def test_unknown_agents_and_blank_messages_are_rejected(self, h: Harness) -> None:
        with pytest.raises((KeyError, LookupError, ValueError)):
            h.engine.send_dm_from_user("ghost", "hello")
        for body in ("", "   \n"):
            with pytest.raises(ValueError):
                h.engine.send_dm_from_user("heron", body)
        assert h.dm_rows("heron") == []
        assert h.state("heron") == "idle"

    def test_the_turn_end_reply_goes_to_the_user_only_and_never_the_board(self, h: Harness) -> None:
        h.begin()
        h.finish("heron", "Here is my summary")
        replies = h.dm_rows("heron", "agent_to_user")
        assert [r["body"] for r in replies] == ["Here is my summary"]
        assert int(replies[0]["turn_number"]) == 1
        assert [p.id for p in h.posts()] == [1]

    def test_a_silent_turn_end_records_no_reply(self, h: Harness) -> None:
        h.begin()
        h.finish("heron", "")
        h.finish("cedar", "   ")
        assert h.dm_rows("heron", "agent_to_user") == []
        assert h.dm_rows("cedar", "agent_to_user") == []


# ==================================================================================================
# resume
# ==================================================================================================
class TestResume:
    def test_resume_normalises_states_disarms_the_nudge_and_preserves_unread_posts(self, h: Harness) -> None:
        h.begin()
        h.make_idle("cedar", "flint")
        mention = h.engine.post_from_agent("heron", "@cedar please check the grammar")  # cedar: wake in flight
        h.engine.pause_agent("flint")
        assert (h.state("heron"), h.state("cedar"), h.state("flint")) == ("working", "wake_in_flight", "paused")

        # The server stops here; a brand-new engine boots over the same state.db.
        engine = SessionEngine(h.db, h.board, h.shared, h.sse)
        snap = engine.resume_session()
        assert {a.name: a.internal_state for a in snap.agents} == {
            "heron": "idle",
            "cedar": "idle",
            "flint": "paused",
        }
        assert mention.id in h.unread_ids("cedar")  # never acknowledged, so never read
        assert h.nudge_armed() is False
        h.assert_no_wake_anywhere()

        welcome = engine.post_from_user("Welcome back")
        assert sorted(welcome.woke_agents) == ["cedar", "heron"]
        assert h.nudge_armed() is True

    def test_resume_leaves_a_stalled_sessions_unread_posts_alone(self, h: Harness) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        h.ack("cedar")
        h.ack("flint")
        h.finish("cedar")
        h.finish("flint")
        assert h.session_status() == "stalled"

        engine = SessionEngine(h.db, h.board, h.shared, h.sse)
        engine.resume_session()
        assert h.nudge_armed() is False
        h.assert_no_wake_anywhere()
        assert h.unread_count("cedar") == h.unread_count("flint") == 1

    def test_resume_keeps_failed_agents_failed(self, h: Harness) -> None:
        h.begin()
        h.engine.mark_agent_failed("cedar", "oom", container_alive=False)
        engine = SessionEngine(h.db, h.board, h.shared, h.sse)
        snap = engine.resume_session()
        cedar = next(a for a in snap.agents if a.name == "cedar")
        assert cedar.internal_state == "failed"
        assert cedar.container_alive is False

    def test_resume_records_edits_made_while_the_session_was_stopped_without_an_author(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1.0, end=2.0, write={"plan.md": "v1"})
        put_file(h.shared_root, "plan.md", "v2 edited on the Mac while stopped")
        put_file(h.shared_root, "dropped.txt", "dragged in from Finder")
        engine = SessionEngine(h.db, h.board, h.shared, h.sse)
        engine.resume_session()
        changes, _ = h.shared.unseen_changes_for("cedar", 0)
        by_path = {c.path: c for c in changes if c.author is None}
        assert set(by_path) == {"plan.md", "dropped.txt"}
        assert all(c.ambiguous is False for c in by_path.values())


# ==================================================================================================
# heartbeats and Mac sleep
# ==================================================================================================
WALL0 = 1_800_000_000.0


def check(h: Harness, mono: float, wall: float, *, beating: tuple[str, ...] = ("cedar", "flint")) -> list[str]:
    """Run ``check_heartbeats`` after the named peers have just beaten, so only the others can look stale."""
    for name in beating:
        h.engine.record_heartbeat(name, mono, wall)
    return h.engine.check_heartbeats(mono, wall)


class TestHeartbeats:
    def test_record_heartbeat_persists_both_clocks(self, h: Harness) -> None:
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        row = h.agent_row("heron")
        assert float(row["last_heartbeat_mono"]) == 1000.0
        assert float(row["last_heartbeat_wall"]) == WALL0

    def test_a_healthy_agent_is_not_failed(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        assert check(h, 1030.0, WALL0 + 30) == []
        assert h.state("heron") == "working"

    def test_missed_heartbeats_without_a_sleep_jump_mark_the_agent_failed(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        assert check(h, 1060.0, WALL0 + 60) == ["heron"]
        assert h.state("heron") == "failed"
        assert len(h.system_posts()) == 1
        reason = h.agent_row("heron")["last_failure_reason"]
        assert reason is not None and "heartbeat" in str(reason).lower()

    def test_small_clock_skew_does_not_hide_a_genuine_miss(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        assert check(h, 1050.0, WALL0 + 55) == ["heron"]  # 5s of skew is below the 15s grace

    def test_a_fresh_heartbeat_pushes_the_deadline_out(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        h.engine.record_heartbeat("heron", 1040.0, WALL0 + 40)
        assert check(h, 1070.0, WALL0 + 70) == []

    def test_only_the_stale_agent_is_failed(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        h.engine.record_heartbeat("cedar", 1040.0, WALL0 + 40)
        h.engine.record_heartbeat("flint", 1045.0, WALL0 + 45)
        assert h.engine.check_heartbeats(1050.0, WALL0 + 50) == ["heron"]
        assert (h.state("cedar"), h.state("flint")) == ("working", "working")

    def test_a_mac_sleep_wall_clock_jump_with_a_frozen_monotonic_clock_is_not_a_failure(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        assert check(h, 1003.0, WALL0 + 4 * 3600) == []
        assert h.state("heron") == "working"
        assert h.system_posts() == []

    def test_a_wall_jump_beyond_the_monotonic_delta_resets_the_deadline_instead_of_failing(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        slept = WALL0 + 4 * 3600
        assert check(h, 1060.0, slept) == []  # monotonic says 60s, wall says 4h: the machine slept
        assert check(h, 1090.0, slept + 30) == []  # 30s after the reset: still healthy
        assert h.state("heron") == "working"
        assert check(h, 1140.0, slept + 80) == ["heron"]  # ...but a genuine silence afterwards is still caught

    def test_a_backwards_wall_clock_step_is_harmless(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        assert check(h, 1010.0, WALL0 - 3600) == []
        assert h.state("heron") == "working"

    def test_an_already_failed_agent_is_not_reported_or_announced_again(self, h: Harness) -> None:
        h.begin()
        h.engine.record_heartbeat("heron", 1000.0, WALL0)
        assert check(h, 1100.0, WALL0 + 100) == ["heron"]
        assert check(h, 1200.0, WALL0 + 200) == []
        assert len(h.system_posts()) == 1
