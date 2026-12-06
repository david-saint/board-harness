"""Engine wake delivery, pause/cancel/restart state guards, failure notices, and shared attribution guards.

Covers:
- Missed-wake prevention during final model calls (board posts and polled DMs)
- Direct messages delivered to paused agents (queued during one-off turns or pause-while-wake-in-flight)
- Turn-end and restart state guards (`InvalidAgentStateError`)
- Model-agnostic board failure notices and `failed` session state / interrupt stall nudge
- Shared-folder attribution guards (>cap deletion guard, immediate active-overlap ambiguity,
  matching-digest overlap, and evicted/orphaned active-command cleanup)
- Slim `agent_state` SSE payloads and in-place `command_output` updates
- Session-paused DM rejection (`SessionPausedError`) and stop/cancel failure-report guards
- Output-path validation, agent event filtering, and heartbeat/restart lifecycle invariants
- Lock order between the engine and the shared-folder service (no deadlock with the poller or command-end)
"""
from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from board_harness.core.db import Database
from board_harness.core.models import CommandEndRequest, CommandStartRequest, utc_now_iso
from board_harness.core.scrubber import TokenScrubber
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import (
    InvalidAgentStateError,
    SessionEngine,
    SessionPausedError,
)


def _setup(
    tmp_path: Path,
    *,
    agents: tuple[str, ...] = ("heron", "cedar", "flint"),
    max_file_bytes: int = 5_242_880,
    sse_stdout_ring_bytes: int = 16_384,
) -> tuple[Database, BoardService, SharedFolderService, SSEBus, SessionEngine]:
    shared_root = tmp_path / "shared"
    store_dir = tmp_path / "store"
    shared_root.mkdir(parents=True)
    store_dir.mkdir(parents=True)

    db = Database(tmp_path / "state.db")
    db.init_schema()
    now = utc_now_iso()
    tokens = [f"tok_{name}_secret_12345" for name in agents]
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO session_meta (id, session_id, title, network_mode, status, created_at, updated_at) "
            "VALUES (1, 'engtest', 'Engine State Guards', 'open', 'active', ?, ?)",
            (now, now),
        )
        for name, tok in zip(agents, tokens, strict=True):
            conn.execute(
                "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, "
                "model_id, reasoning_effort, context_window, state, container_id, container_alive, "
                "token_hash, openrouter_session_uuid, created_at) "
                "VALUES (?, 'opus', 'Claude Opus 5.5', 'anthropic', 'anthropic', 'claude-opus-5-5', "
                "'high', 200000, 'idle', '', 1, ?, ?, ?)",
                (name, hashlib.sha256(tok.encode()).hexdigest(), f"uuid-{name}", now),
            )
    board = BoardService(db)
    shared = SharedFolderService(db, shared_root, store_dir, max_file_bytes=max_file_bytes)
    sse = SSEBus(db, scrubber=TokenScrubber(["session_secret_abc", *tokens]))
    engine = SessionEngine(db, board, shared, sse, sse_stdout_ring_bytes=sse_stdout_ring_bytes)
    return db, board, shared, sse, engine


def _begin_all(engine: SessionEngine, agents: tuple[str, ...] = ("heron", "cedar", "flint")) -> None:
    engine.post_from_user("Solve the problem")
    for name in agents:
        poll = engine.poll_agent(name)
        assert poll.wake is not None
        assert engine.ack_wake(name, poll.wake.wake_seq) is True


def _sse_events(db: Database, event_type: str | None = None) -> list[tuple[int, str, dict[str, object]]]:
    if event_type is None:
        rows = db.query_all("SELECT id, event_type, payload_json FROM sse_events ORDER BY id ASC")
    else:
        rows = db.query_all(
            "SELECT id, event_type, payload_json FROM sse_events WHERE event_type = ? ORDER BY id ASC",
            (event_type,),
        )
    return [(int(r["id"]), str(r["event_type"]), json.loads(str(r["payload_json"]))) for r in rows]


# ---------------------------------------------------------------------------
# Final model-call wake delivery (board posts and polled DMs)
# ---------------------------------------------------------------------------
class TestFinalModelCallWakeDelivery:
    def test_post_arriving_during_single_final_model_call_is_not_missed(self, tmp_path: Path) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.complete_turn("cedar", "")
            engine.complete_turn("flint", "")

            # Model call 1 starts (heron only saw post #1 from ack_wake).
            engine.on_model_call_started("heron")
            # Post #2 arrives WHILE model call 1 is in flight.
            late_post = engine.post_from_user("Urgent correction")
            # Model call 1 finishes with a final reply; Freehand calls status_line() AFTER call 1.
            status = engine.fetch_status_line("heron")
            assert status.last_seen_board_post_id == late_post.id

            # Wrapper reports turn-end with that unseen post-reply status cursor.
            resp = engine.complete_turn("heron", "My reply", last_seen_post_id=status.last_seen_board_post_id)
            assert resp.action == "continue"
            assert resp.wake is not None
            assert resp.wake.reason == "user_post"
            assert [p.id for p in resp.wake.posts] == [late_post.id]
            assert engine.get_agent_view("heron").internal_state == "wake_in_flight"
        finally:
            db.close()

    def test_two_call_turn_respects_shown_status_line_but_catches_final_call_post(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.complete_turn("cedar", "")
            engine.complete_turn("flint", "")

            # Call 1 starts -> post #2 arrives -> status_line #1 is shown BEFORE call 2.
            engine.on_model_call_started("heron")
            shown_post = engine.post_from_user("Seen before call 2")
            st1 = engine.fetch_status_line("heron")
            assert st1.last_seen_board_post_id == shown_post.id

            # Call 2 starts (via model_call observer event too) -> promotes st1 to confirmed.
            engine.record_agent_event("heron", {"kind": "model_call", "data": {"turn": 2}})
            # Post #3 arrives DURING final call 2 -> only appears in unseen status_line #2.
            unseen_post = engine.post_from_agent("cedar", "@heron wait check this too")
            st2 = engine.fetch_status_line("heron")
            assert st2.last_seen_board_post_id == unseen_post.id

            resp = engine.complete_turn("heron", "Done", last_seen_post_id=st2.last_seen_board_post_id)
            assert resp.action == "continue"
            assert resp.wake is not None
            # Post #2 was shown to the model before call 2; only unseen post #3 triggers the wake.
            assert [p.id for p in resp.wake.posts] == [unseen_post.id]
        finally:
            db.close()

    def test_dm_polled_during_final_model_call_is_not_dropped_and_does_not_false_notify(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.on_model_call_started("heron")

            # DM arrives while final model call is running, and poll loop grabs it mid-call.
            dm = engine.send_dm_from_user("heron", "Please also verify edge case Z")
            poll = engine.poll_agent("heron")
            assert [d.id for d in poll.queued_dms] == [dm.id]

            # Final model call ends without a second model call ever taking pending DMs.
            engine.fetch_status_line("heron")
            resp = engine.complete_turn("heron", "Initial answer")
            assert resp.action == "continue"
            assert resp.wake is not None
            assert resp.wake.reason == "dm"
            assert [d.id for d in resp.wake.direct_messages] == [dm.id]

            # Turn 1 must NOT have emitted a false dm_reply notification for the unseen DM.
            dm_notifs = [p for _, _, p in _sse_events(db, "notification") if p.get("kind") == "dm_reply"]
            assert dm_notifs == []

            # Turn 2 acks and handles the DM -> now dm_reply notification fires.
            assert engine.ack_wake("heron", resp.wake.wake_seq) is True
            engine.on_model_call_started("heron")
            end2 = engine.complete_turn("heron", "Verified edge case Z")
            assert end2.action == "idle"
            dm_notifs = [p for _, _, p in _sse_events(db, "notification") if p.get("kind") == "dm_reply"]
            assert len(dm_notifs) == 1
        finally:
            db.close()

    def test_dm_polled_before_second_model_call_is_confirmed_delivered(self, tmp_path: Path) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.on_model_call_started("heron")
            dm = engine.send_dm_from_user("heron", "Add tests")
            assert [d.id for d in engine.poll_agent("heron").queued_dms] == [dm.id]

            # Call 1 runs a tool, status_line runs, then Call 2 starts (Freehand take_pending ran).
            engine.fetch_status_line("heron")
            engine.on_model_call_started("heron")
            engine.fetch_status_line("heron")

            resp = engine.complete_turn("heron", "Added tests")
            assert resp.action == "idle"
            dm_notifs = [p for _, _, p in _sse_events(db, "notification") if p.get("kind") == "dm_reply"]
            assert len(dm_notifs) == 1
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Direct messages to paused agents
# ---------------------------------------------------------------------------
class TestPausedAgentDirectMessages:
    def test_second_dm_during_paused_agents_one_off_turn_is_delivered_before_repausing(
        self, tmp_path: Path
    ) -> None:
        db, board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.complete_turn("cedar", "")
            engine.pause_agent("cedar")

            dm1 = engine.send_dm_from_user("cedar", "first question")
            p1 = engine.poll_agent("cedar")
            assert p1.wake is not None and [d.id for d in p1.wake.direct_messages] == [dm1.id]
            assert engine.ack_wake("cedar", p1.wake.wake_seq) is True

            # Both a board mention and a second DM arrive during cedar's 1-off DM turn.
            board_post = engine.post_from_agent("heron", "@cedar board ping while paused")
            dm2 = engine.send_dm_from_user("cedar", "second question")

            # Turn 1 ends -> must continue ONLY for dm2 (not the board post) and stay pause-after-turn.
            end1 = engine.complete_turn("cedar", "answer 1")
            assert end1.action == "continue"
            assert end1.wake is not None
            assert end1.wake.reason == "dm"
            assert end1.wake.posts == []
            assert [d.id for d in end1.wake.direct_messages] == [dm2.id]

            assert engine.ack_wake("cedar", end1.wake.wake_seq) is True
            end2 = engine.complete_turn("cedar", "answer 2")
            assert end2.action == "paused"
            assert engine.get_agent_view("cedar").state == "paused"
            assert board_post.id in [p.id for p in board.read_unread("cedar", mark_read=False)]
        finally:
            db.close()

    def test_pausing_while_dm_wake_is_in_flight_preserves_dm_and_settles_paused(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            dm = engine.send_dm_from_user("cedar", "quick check")
            seq_before = engine.poll_agent("cedar").wake
            assert seq_before is not None

            # Pause cedar while its DM wake is still in flight.
            view = engine.pause_agent("cedar")
            assert view.internal_state == "wake_in_flight"
            poll = engine.poll_agent("cedar")
            assert poll.wake is not None
            assert poll.wake.wake_seq == seq_before.wake_seq
            assert [d.id for d in poll.wake.direct_messages] == [dm.id]

            assert engine.ack_wake("cedar", poll.wake.wake_seq) is True
            end = engine.complete_turn("cedar", "checked")
            assert end.action == "paused"
            assert engine.get_agent_view("cedar").state == "paused"
        finally:
            db.close()

    def test_pausing_while_board_wake_in_flight_with_queued_dm_strips_board_and_delivers_dm(
        self, tmp_path: Path
    ) -> None:
        db, board, _shared, _sse, engine = _setup(tmp_path)
        try:
            post = engine.post_from_user("board announcement")
            assert engine.get_agent_view("cedar").internal_state == "wake_in_flight"
            dm = engine.send_dm_from_user("cedar", "private task")

            # Pausing strips the board post from the in-flight wake but preserves the DM.
            view = engine.pause_agent("cedar")
            assert view.internal_state == "wake_in_flight"
            poll = engine.poll_agent("cedar")
            assert poll.wake is not None
            assert poll.wake.reason == "dm"
            assert poll.wake.posts == []
            assert [d.id for d in poll.wake.direct_messages] == [dm.id]

            assert engine.ack_wake("cedar", poll.wake.wake_seq) is True
            assert post.id in [p.id for p in board.read_unread("cedar", mark_read=False)]
            end = engine.complete_turn("cedar", "done private task")
            assert end.action == "paused"
            assert engine.get_agent_view("cedar").state == "paused"
        finally:
            db.close()

    def test_pausing_while_pure_board_wake_in_flight_cancels_wake_immediately(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            engine.post_from_user("board announcement")
            assert engine.get_agent_view("cedar").internal_state == "wake_in_flight"
            view = engine.pause_agent("cedar")
            assert view.state == "paused"
            assert engine.poll_agent("cedar").wake is None
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Turn-end and restart state guards
# ---------------------------------------------------------------------------
class TestTurnEndAndRestartStateGuards:
    def test_paused_failed_idle_or_wake_in_flight_agent_cannot_complete_turn(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            # idle
            with pytest.raises(InvalidAgentStateError):
                engine.complete_turn("heron", "hijack")
            assert engine.get_agent_view("heron").state == "idle"

            # paused
            engine.pause_agent("heron")
            with pytest.raises(InvalidAgentStateError):
                engine.complete_turn("heron", "unpause myself")
            assert engine.get_agent_view("heron").state == "paused"

            # failed
            engine.mark_agent_failed("cedar", "provider error")
            with pytest.raises(InvalidAgentStateError):
                engine.complete_turn("cedar", "unfail myself")
            assert engine.get_agent_view("cedar").state == "failed"

            # wake_in_flight
            engine.post_from_user("wake flint")
            assert engine.get_agent_view("flint").internal_state == "wake_in_flight"
            with pytest.raises(InvalidAgentStateError):
                engine.complete_turn("flint", "early end")
            assert engine.get_agent_view("flint").internal_state == "wake_in_flight"
        finally:
            db.close()

    def test_restart_rejects_non_failed_agents_and_posts_no_notice(self, tmp_path: Path) -> None:
        db, board, _shared, _sse, engine = _setup(tmp_path)
        try:
            # idle
            with pytest.raises(InvalidAgentStateError):
                engine.restart_agent("heron")
            assert board.list_posts() == []
            assert engine.poll_agent("heron").restart is False

            # wake_in_flight
            engine.post_from_user("start")
            with pytest.raises(InvalidAgentStateError):
                engine.restart_agent("heron")

            # working
            p = engine.poll_agent("heron")
            assert p.wake is not None
            engine.ack_wake("heron", p.wake.wake_seq)
            with pytest.raises(InvalidAgentStateError):
                engine.restart_agent("heron")
            assert engine.get_agent_view("heron").state == "working"

            # paused
            engine.pause_agent("cedar")
            with pytest.raises(InvalidAgentStateError):
                engine.restart_agent("cedar")
            assert engine.get_agent_view("cedar").state == "paused"

            # Only post on board is the user post; zero false "back online" notices.
            assert [p.author for p in board.list_posts()] == ["user"]
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Model-agnostic failure notice & session `failed`/stall state transitions
# ---------------------------------------------------------------------------
class TestFailureNoticesAndSessionState:
    def test_board_failure_notice_hides_raw_error_while_agent_view_keeps_it(
        self, tmp_path: Path
    ) -> None:
        db, board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            raw_err = "Anthropic API 529 overloaded for model claude-opus-5-5 at api.anthropic.com"
            view = engine.mark_agent_failed("heron", raw_err)
            assert view.last_failure_reason == raw_err

            sys_posts = [p for p in board.list_posts() if p.author == "system"]
            assert len(sys_posts) == 1
            body = sys_posts[0].body
            assert "heron" in body
            assert "claude-opus-5-5" not in body
            assert "Anthropic" not in body
            assert "api.anthropic.com" not in body
        finally:
            db.close()

    def test_session_transitions_to_failed_when_no_active_agents_remain_and_recovers(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            _begin_all(engine, ("heron", "cedar"))
            engine.mark_agent_failed("heron", "err 1")
            assert engine.get_snapshot().session.status == "active"

            engine.mark_agent_failed("cedar", "err 2")
            assert engine.get_snapshot().session.status == "failed"
            session_events = [p for _, _, p in _sse_events(db, "session_state")]
            assert session_events[-1]["status"] == "failed"

            # Restarting a failed agent recovers session status from `failed`.
            engine.restart_agent("heron")
            assert engine.get_snapshot().session.status == "active"
            session_events = [p for _, _, p in _sse_events(db, "session_state")]
            assert session_events[-1]["status"] == "active"
        finally:
            db.close()

    def test_session_transitions_to_failed_when_only_non_paused_agent_fails_and_unpause_recovers(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            _begin_all(engine, ("heron", "cedar"))
            engine.complete_turn("heron", "")
            engine.pause_agent("heron")
            engine.mark_agent_failed("cedar", "boom")
            assert engine.get_snapshot().session.status == "failed"

            engine.unpause_agent("heron")
            assert engine.get_snapshot().session.status == "active"
        finally:
            db.close()

    def test_interrupting_last_working_agent_nudges_unread_peers_instead_of_jumping_to_stalled(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.post_from_agent("heron", "FYI lexer done (no mentions)")
            engine.complete_turn("cedar", "")
            engine.complete_turn("flint", "")

            # Interrupting the last working agent (heron) must run the single stall nudge for unread peers.
            view = engine.interrupt_agent("heron")
            assert view.state == "idle"
            assert engine.get_snapshot().session.status == "active"
            cedar_poll = engine.poll_agent("cedar")
            flint_poll = engine.poll_agent("flint")
            assert cedar_poll.wake is not None and cedar_poll.wake.reason == "stall_nudge"
            assert flint_poll.wake is not None and flint_poll.wake.reason == "stall_nudge"

            # After the nudge is spent and peers still leave unread posts, interrupting settles stalled.
            assert engine.ack_wake("cedar", cedar_poll.wake.wake_seq) is True
            assert engine.ack_wake("flint", flint_poll.wake.wake_seq) is True
            engine.complete_turn("cedar", "")
            engine.interrupt_agent("flint")
            assert engine.get_snapshot().session.status == "stalled"
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Shared-folder attribution guards
# ---------------------------------------------------------------------------
class TestSharedAttributionGuards:
    def test_file_growing_past_cap_is_not_recorded_as_deleted(self, tmp_path: Path) -> None:
        db, _board, shared, _sse, _engine = _setup(tmp_path, max_file_bytes=64)
        try:
            target = tmp_path / "shared" / "big.log"
            shared.command_started("heron", "c1", 1.0)
            target.write_bytes(b"a" * 32)
            v1 = shared.command_finished("heron", "c1", 2.0, ["big.log"], [])
            assert len(v1) == 1 and v1[0].event_type == "created"

            # File grows beyond 64-byte cap; even if reported in deleted_paths, must not record deletion.
            shared.command_started("heron", "c2", 3.0)
            target.write_bytes(b"b" * 128)
            v2 = shared.command_finished("heron", "c2", 4.0, [], ["big.log"])
            assert v2 == []
            assert [v.event_type for v in shared.get_history("big.log")] == ["created"]

            # Actual deletion is still recorded normally.
            shared.command_started("heron", "c3", 5.0)
            target.unlink()
            v3 = shared.command_finished("heron", "c3", 6.0, [], ["big.log"])
            assert len(v3) == 1 and v3[0].event_type == "deleted"
        finally:
            db.close()

    def test_overlapping_command_matching_digest_marks_prior_ambiguous(self, tmp_path: Path) -> None:
        db, _board, shared, _sse, _engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            # Active peer overlap marks v1 ambiguous immediately without waiting for cedar to finish.
            shared.command_started("heron", "c1", 10.0)
            shared.command_started("cedar", "c2", 11.0)
            (tmp_path / "shared" / "foo.txt").write_text("written by cedar", encoding="utf-8")
            v1 = shared.command_finished("heron", "c1", 12.0, ["foo.txt"], [])
            assert len(v1) == 1 and v1[0].ambiguous is True
            # cedar finishes second with matching digest -> no duplicate version, remains ambiguous.
            v2 = shared.command_finished("cedar", "c2", 13.0, ["foo.txt"], [])
            assert v2 == []
            hist = shared.get_history("foo.txt")
            assert len(hist) == 1
            assert hist[0].ambiguous is True

            # Even if cedar's start arrived after heron finished (out-of-order HTTP), retroactive
            # same-file matching-digest overlap still marks the prior version ambiguous.
            shared.command_started("heron", "c3", 20.0)
            (tmp_path / "shared" / "bar.txt").write_text("out of order", encoding="utf-8")
            b1 = shared.command_finished("heron", "c3", 22.0, ["bar.txt"], [])
            assert len(b1) == 1 and b1[0].ambiguous is False
            shared.command_started("cedar", "c4", 21.0)
            b2 = shared.command_finished("cedar", "c4", 23.0, ["bar.txt"], [])
            assert b2 == []
            bar_hist = shared.get_history("bar.txt")
            assert len(bar_hist) == 1 and bar_hist[0].ambiguous is True
        finally:
            db.close()

    def test_evicted_overlapping_active_command_retroactively_marks_prior_ambiguous(
        self, tmp_path: Path
    ) -> None:
        db, _board, shared, _sse, engine = _setup(tmp_path)
        try:
            # Non-overlapping prior command stays unambiguous.
            shared.command_started("heron", "c0", 1.0)
            (tmp_path / "shared" / "early.txt").write_text("early", encoding="utf-8")
            shared.command_finished("heron", "c0", 2.0, ["early.txt"], [])

            # Overlapping active command by cedar marks race.txt ambiguous immediately and stays so on crash.
            shared.command_started("heron", "c1", 10.0)
            shared.command_started("cedar", "c2", 11.0)
            (tmp_path / "shared" / "race.txt").write_text("written during overlap", encoding="utf-8")
            v_race = shared.command_finished("heron", "c1", 12.0, ["race.txt"], [])
            assert len(v_race) == 1 and v_race[0].ambiguous is True

            # Also verify retroactive marking if a peer's start arrives out-of-order after heron finishes.
            engine.mark_agent_failed("cedar", "crashed", container_alive=False)
            assert shared.get_history("race.txt")[0].ambiguous is True
            assert shared.get_history("early.txt")[0].ambiguous is False

            shared.command_started("heron", "c3", 20.0)
            (tmp_path / "shared" / "retro.txt").write_text("retroactive", encoding="utf-8")
            v_retro = shared.command_finished("heron", "c3", 22.0, ["retro.txt"], [])
            assert len(v_retro) == 1 and v_retro[0].ambiguous is False
            shared.command_started("flint", "c4", 21.0)
            engine.mark_agent_failed("flint", "crashed", container_alive=False)
            assert shared.get_history("retro.txt")[0].ambiguous is True
            assert shared.get_history("early.txt")[0].ambiguous is False
        finally:
            db.close()

    def test_orphaned_overlapping_active_command_retroactively_marks_prior_ambiguous(
        self, tmp_path: Path
    ) -> None:
        db, _board, shared, _sse, _engine = _setup(tmp_path)
        try:
            shared.command_started("heron", "c1", 10.0)
            (tmp_path / "shared" / "race.txt").write_text("overlap", encoding="utf-8")
            v1 = shared.command_finished("heron", "c1", 12.0, ["race.txt"], [])
            assert len(v1) == 1 and v1[0].ambiguous is False

            # Cedar's overlapping command c2 starts out-of-order and is orphaned when c3 starts.
            shared.command_started("cedar", "c2", 11.0)
            shared.command_started("cedar", "c3", 15.0)
            assert shared.get_history("race.txt")[0].ambiguous is True
        finally:
            db.close()

    def test_crashed_agent_clears_active_commands_so_poller_recovers(self, tmp_path: Path) -> None:
        db, _board, shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            engine.record_command_start("heron", CommandStartRequest(cmd_id="c1", started_mono=1.0, command="sleep 99"))
            (tmp_path / "shared" / "drop.txt").write_text("from mac", encoding="utf-8")
            # While command is active, out-of-command poller skips.
            assert shared.poll_out_of_command() == []
            # Agent crashes mid-command -> clears leaked interval -> poller picks up drop.txt.
            engine.mark_agent_failed("heron", "oom", container_alive=False)
            found = shared.poll_out_of_command()
            assert [v.path for v in found] == ["drop.txt"]
            assert found[0].author is None
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Slim `agent_state` SSE events & live `command_output` updates
# ---------------------------------------------------------------------------
class TestSlimStateEventsAndLiveOutput:
    def test_agent_state_sse_events_omit_recent_steps_and_direct_messages(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.record_command_start(
                "heron",
                CommandStartRequest(cmd_id="c1", started_mono=1.0, description="Run tests", command="pytest"),
            )
            engine.send_dm_from_user("heron", "a direct message")
            engine.complete_turn("heron", "a reply")
            engine.pause_agent("heron")
            engine.unpause_agent("heron")
            engine.mark_agent_failed("heron", "boom")
            engine.restart_agent("heron")

            state_events = _sse_events(db, "agent_state")
            assert len(state_events) >= 5
            for _ev_id, _ev_type, payload in state_events:
                assert "recent_steps" not in payload
                assert "direct_messages" not in payload
                assert "name" in payload
                assert "state" in payload
                assert "spend" in payload

            # REST view / snapshot still return full steps and direct messages.
            view = engine.get_agent_view("heron")
            assert len(view.recent_steps) == 1
            assert len(view.direct_messages) == 2
        finally:
            db.close()

    def test_command_output_event_updates_running_step_in_place_and_emits_sse(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, sse_stdout_ring_bytes=10)
        try:
            _begin_all(engine)
            engine.record_command_start(
                "heron",
                CommandStartRequest(cmd_id="cmd-live", started_mono=1.0, description="Build", command="make"),
            )
            engine.record_agent_event(
                "heron",
                {
                    "kind": "command_output",
                    "cmd_id": "cmd-live",
                    "output_preview": "0123456789ABCDEF",
                    "output_truncated": False,
                },
            )
            steps = engine.get_agent_transcript("heron")
            assert len(steps) == 1
            assert steps[0].cmd_id == "cmd-live"
            assert steps[0].output_preview == "6789ABCDEF"
            assert steps[0].output_truncated is True

            out_events = _sse_events(db, "command_output")
            assert len(out_events) == 1
            assert out_events[0][2] == {
                "agent_name": "heron",
                "cmd_id": "cmd-live",
                "output_preview": "6789ABCDEF",
                "output_truncated": True,
            }
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Session pause, cancel, failure-report, and engine lifecycle guards
# ---------------------------------------------------------------------------
class TestSessionPauseAndLifecycleGuards:
    def test_dm_rejected_while_whole_session_is_paused_and_allowed_after_unpause(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            engine.pause_session()
            assert engine.get_snapshot().session.status == "paused"

            with pytest.raises(SessionPausedError):
                engine.send_dm_from_user("heron", "wake up while session paused")
            assert engine.get_agent_view("heron").direct_messages == []
            assert engine.get_agent_view("heron").internal_state == "idle"

            engine.unpause_session()
            dm = engine.send_dm_from_user("heron", "now unpaused")
            assert dm.body == "now unpaused"
            assert engine.get_agent_view("heron").internal_state == "wake_in_flight"
        finally:
            db.close()

    def test_mark_agent_failed_ignored_during_stop_or_pending_cancel(self, tmp_path: Path) -> None:
        db, board, _shared, _sse, engine = _setup(tmp_path)
        try:
            _begin_all(engine)
            # Interrupt sets _pending_cancel; spurious wrapper failure with container_alive=True is ignored.
            engine.interrupt_agent("heron")
            view = engine.mark_agent_failed("heron", "HTTP 403 Agent is not in working state", container_alive=True)
            assert view.state == "idle"
            assert [p for p in board.list_posts() if p.author == "system"] == []

            # Stop sets _stopping; spurious wrapper failure is ignored.
            engine.request_stop()
            view2 = engine.mark_agent_failed("cedar", "HTTP 403 Agent is not in working state", container_alive=True)
            assert view2.state != "failed"
            assert [p for p in board.list_posts() if p.author == "system"] == []
        finally:
            db.close()

    def test_validate_output_path_translates_docker_freehand_mount_and_blocks_escape(
        self, tmp_path: Path
    ) -> None:
        out = tmp_path / "transcripts" / "heron" / "log" / "outputs" / "t001_c1.txt"
        out.parent.mkdir(parents=True)
        out.write_text("full output", encoding="utf-8")

        mapped = SessionEngine._validate_output_path("heron", "/freehand/log/outputs/t001_c1.txt", tmp_path)
        assert mapped == str(out.resolve())
        # Traversal and symlinks must be rejected.
        assert SessionEngine._validate_output_path("heron", "/freehand/../../state.db", tmp_path) is None
        link = tmp_path / "transcripts" / "heron" / "evil.txt"
        link.symlink_to(tmp_path / "state.db")
        assert SessionEngine._validate_output_path("heron", "/freehand/evil.txt", tmp_path) is None

    def test_record_agent_event_ignores_internal_lifecycle_and_dedups_tool_start(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            engine.record_agent_event("heron", {"kind": "model_call", "data": {"turn": 1}})
            engine.record_agent_event("heron", {"kind": "tool_end", "data": {"name": "bash"}})
            engine.record_agent_event("heron", {"kind": "log", "data": {"message": "debug"}})
            engine.record_agent_event(
                "heron",
                {"kind": "tool_start", "description": "Run tests", "command": "pytest"},
            )
            assert engine.get_agent_transcript("heron") == []
            view = engine.get_agent_view("heron")
            assert view.current_activity_desc == "Run tests"
            assert view.current_activity_cmd == "pytest"

            engine.record_agent_event("heron", {"kind": "retry", "data": {"reason": "503", "attempt": 2}})
            steps = engine.get_agent_transcript("heron")
            assert len(steps) == 1
            assert steps[0].step_kind == "notice"
            assert "503" in steps[0].description
        finally:
            db.close()

    def test_interrupt_and_stop_preserve_pause_after_turn_and_keep_pending_cancel(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            engine.pause_agent("heron")
            engine.send_dm_from_user("heron", "quick check")
            poll1 = engine.poll_agent("heron")
            assert poll1.wake is not None
            assert engine.ack_wake("heron", poll1.wake.wake_seq) is True

            # Interrupting a paused agent's 1-turn DM must return it to paused (not idle).
            view = engine.interrupt_agent("heron")
            assert view.state == "paused"

            # Scheduling a follow-up wake before the wrapper polls must NOT drop cancel=True.
            engine.send_dm_from_user("heron", "follow-up")
            poll2 = engine.poll_agent("heron")
            assert poll2.cancel is True
            assert poll2.wake is not None
        finally:
            db.close()

    def test_missed_heartbeat_marks_container_dead_and_restart_clears_stale_heartbeat(
        self, tmp_path: Path
    ) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            engine.record_heartbeat("heron", 100.0, 1_700_000_000.0)
            failed = engine.check_heartbeats(200.0, 1_700_000_100.0)
            assert failed == ["heron"]
            assert engine.get_agent_view("heron").container_alive is False

            # Restarting clears stale heartbeat so next heartbeat tick does not immediately re-fail it.
            engine.restart_agent("heron", container_alive=True)
            assert engine.check_heartbeats(250.0, 1_700_000_150.0) == []
            assert engine.get_agent_view("heron").state == "idle"
        finally:
            db.close()

    def test_command_end_scrubs_output_preview(self, tmp_path: Path) -> None:
        db, _board, _shared, _sse, engine = _setup(tmp_path, agents=("heron", "cedar"))
        try:
            engine.record_command_start("heron", CommandStartRequest(cmd_id="c1", started_mono=1.0))
            engine.record_command_end(
                "heron",
                CommandEndRequest(cmd_id="c1", ended_mono=2.0, exit_code=0, output_preview="ok"),
                session_dir=tmp_path,
            )
            steps = engine.get_agent_transcript("heron")
            assert len(steps) == 1 and steps[0].output_preview == "ok"
        finally:
            db.close()


# --------------------------------------------------------------------------------------------------
# Lock order: shared-folder lock first, database second
# --------------------------------------------------------------------------------------------------
def _control_complete_turn(engine: SessionEngine) -> None:
    _begin_all(engine)
    engine.complete_turn("heron", "done")


def _control_interrupt(engine: SessionEngine) -> None:
    _begin_all(engine)
    engine.interrupt_agent("heron")


def _control_pause(engine: SessionEngine) -> None:
    _begin_all(engine)
    engine.pause_session()


def _control_restart(engine: SessionEngine) -> None:
    engine.mark_agent_failed("heron", "boom")
    engine.restart_agent("heron")


_ENGINE_CONTROLS: dict[str, Callable[[SessionEngine], None]] = {
    "complete_turn": _control_complete_turn,
    "interrupt_agent": _control_interrupt,
    "pause_session": _control_pause,
    "request_stop": lambda engine: engine.request_stop(),
    "mark_agent_failed": lambda engine: engine.mark_agent_failed("heron", "boom"),
    "restart_agent": _control_restart,
    "resume_session": lambda engine: engine.resume_session(),
}


class TestEngineAndSharedFolderLockOrder:
    """The poller and command-end hold the shared-folder lock and then need the database.

    Every engine control that clears an agent's active commands must therefore do so only after its
    own database transaction has committed; otherwise the two sides wait on each other forever.
    """

    @pytest.mark.parametrize("control", sorted(_ENGINE_CONTROLS))
    @pytest.mark.parametrize(
        ("store_op", "pause_in"),
        [
            ("poll", "safe_walk"),
            ("poll", "safe_read_bytes"),
            ("command_finished", "safe_read_bytes"),
        ],
    )
    def test_engine_control_during_shared_folder_work_does_not_deadlock(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        control: str,
        store_op: str,
        pause_in: str,
    ) -> None:
        import board_harness.server.shared.attribution as attr_mod

        db, _board, shared, _sse, engine = _setup(tmp_path)
        (tmp_path / "shared" / "f.txt").write_text("new content", encoding="utf-8")

        store_paused = threading.Event()
        release_store = threading.Event()
        engine_at_clear = threading.Event()
        arm = threading.Event()
        errors: list[BaseException] = []

        orig_fs = getattr(attr_mod, pause_in)

        def paused_fs(*args: object, **kwargs: object) -> object:
            if arm.is_set() and threading.current_thread() is store_thread:
                store_paused.set()
                release_store.wait(10.0)
            return orig_fs(*args, **kwargs)

        orig_clear = shared.clear_active_commands

        def observed_clear(agent_name: str | None = None) -> None:
            if arm.is_set() and threading.current_thread() is engine_thread:
                engine_at_clear.set()
            orig_clear(agent_name)

        monkeypatch.setattr(attr_mod, pause_in, paused_fs)
        monkeypatch.setattr(shared, "clear_active_commands", observed_clear)

        def store_side() -> None:
            try:
                if store_op == "poll":
                    shared.poll_out_of_command()
                else:
                    shared.command_finished("ghost", "c9", 2.0, ["f.txt"], [])
            except BaseException as exc:  # pragma: no cover - only on failure
                errors.append(exc)

        def engine_side() -> None:
            try:
                _ENGINE_CONTROLS[control](engine)
            except BaseException as exc:  # pragma: no cover - only on failure
                errors.append(exc)

        store_thread = threading.Thread(target=store_side, daemon=True)
        engine_thread = threading.Thread(target=engine_side, daemon=True)

        arm.set()
        store_thread.start()
        assert store_paused.wait(5.0), "shared-folder side never reached the filesystem step"
        engine_thread.start()
        assert engine_at_clear.wait(5.0), f"{control} never asked to clear active commands"
        release_store.set()
        store_thread.join(5.0)
        engine_thread.join(5.0)

        if store_thread.is_alive() or engine_thread.is_alive():
            # Both threads are stuck holding locks; closing the database here would hang as well.
            pytest.fail(f"deadlock: {control} waited for the shared-folder lock inside a transaction")
        assert not errors
        db.close()

