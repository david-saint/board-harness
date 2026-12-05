"""Regression tests covering verified findings fixed during Step 6 code review."""
from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

from board_harness.core.config import HarnessConfig
from board_harness.core.db import Database
from board_harness.core.models import CommandEndRequest, CommandStartRequest, utc_now_iso
from board_harness.core.scrubber import TokenScrubber
from board_harness.launcher.helper import plan_delete, plan_restart, plan_resume, plan_start
from board_harness.server.api.app import create_app
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import SessionEngine


def _make_engine(tmp_path: Path) -> tuple[Database, BoardService, SharedFolderService, SSEBus, SessionEngine, str, str]:
    shared_root = tmp_path / "shared"
    store_dir = tmp_path / "store"
    shared_root.mkdir(parents=True)
    store_dir.mkdir(parents=True)
    db = Database(tmp_path / "state.db")
    db.init_schema()
    heron_tok = "tok_heron_secret_987654321"
    cedar_tok = "tok_cedar_secret_123456789"
    now = utc_now_iso()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO session_meta (id, session_id, title, network_mode, status, created_at, updated_at) "
            "VALUES (1, 'regtest', 'Regression Test', 'open', 'active', ?, ?)",
            (now, now),
        )
        for name, tok in (("heron", heron_tok), ("cedar", cedar_tok)):
            conn.execute(
                "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, "
                "model_id, reasoning_effort, context_window, state, container_id, container_alive, "
                "token_hash, openrouter_session_uuid, created_at) "
                "VALUES (?, 'opus', 'Claude Opus 5.5', 'anthropic', 'anthropic', 'claude-opus-5-5', "
                "'high', 200000, 'idle', '', 1, ?, ?, ?)",
                (name, hashlib.sha256(tok.encode()).hexdigest(), f"uuid-{name}", now),
            )
    board = BoardService(db)
    shared = SharedFolderService(db, shared_root, store_dir)
    scrubber = TokenScrubber(["session_secret_abc", heron_tok, cedar_tok])
    sse = SSEBus(db, scrubber=scrubber)
    engine = SessionEngine(db, board, shared, sse)
    return db, board, shared, sse, engine, heron_tok, cedar_tok


def test_overlapping_command_matching_digest_marks_prior_ambiguous(tmp_path: Path) -> None:
    db, _board, shared, _sse, _engine, _ht, _ct = _make_engine(tmp_path)
    try:
        shared.command_started("heron", "c1", 10.0)
        shared.command_started("cedar", "c2", 11.0)
        (tmp_path / "shared" / "foo.txt").write_text("written by cedar", encoding="utf-8")
        # heron finishes first and reports foo.txt from its whole-tree diff
        v1 = shared.command_finished("heron", "c1", 12.0, ["foo.txt"], [])
        assert len(v1) == 1 and v1[0].ambiguous is False
        # cedar finishes second with matching digest -> must retroactively mark v1 ambiguous
        v2 = shared.command_finished("cedar", "c2", 13.0, ["foo.txt"], [])
        assert v2 == []
        hist = shared.get_history("foo.txt")
        assert len(hist) == 1
        assert hist[0].ambiguous is True
    finally:
        db.close()


def test_crashed_agent_clears_active_commands_so_poller_recovers(tmp_path: Path) -> None:
    db, _board, shared, _sse, engine, _ht, _ct = _make_engine(tmp_path)
    try:
        engine.record_command_start("heron", CommandStartRequest(cmd_id="c1", started_mono=1.0, command="sleep 99"))
        (tmp_path / "shared" / "drop.txt").write_text("from mac", encoding="utf-8")
        # While command is active, out-of-command poller skips
        assert shared.poll_out_of_command() == []
        # Agent crashes mid-command -> clears leaked interval -> poller picks up drop.txt
        engine.mark_agent_failed("heron", "oom", container_alive=False)
        found = shared.poll_out_of_command()
        assert [v.path for v in found] == ["drop.txt"]
        assert found[0].author is None
    finally:
        db.close()


def test_validate_output_path_translates_docker_freehand_mount_and_blocks_escape(tmp_path: Path) -> None:
    out = tmp_path / "transcripts" / "heron" / "log" / "outputs" / "t001_c1.txt"
    out.parent.mkdir(parents=True)
    out.write_text("full output", encoding="utf-8")

    mapped = SessionEngine._validate_output_path("heron", "/freehand/log/outputs/t001_c1.txt", tmp_path)
    assert mapped == str(out.resolve())
    # Traversal and symlinks must be rejected
    assert SessionEngine._validate_output_path("heron", "/freehand/../../state.db", tmp_path) is None
    link = tmp_path / "transcripts" / "heron" / "evil.txt"
    link.symlink_to(tmp_path / "state.db")
    assert SessionEngine._validate_output_path("heron", "/freehand/evil.txt", tmp_path) is None


def test_record_agent_event_ignores_internal_lifecycle_and_dedups_tool_start(tmp_path: Path) -> None:
    db, _board, _shared, _sse, engine, _ht, _ct = _make_engine(tmp_path)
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


def test_interrupt_and_stop_preserve_pause_after_turn_and_keep_pending_cancel(tmp_path: Path) -> None:
    db, _board, _shared, _sse, engine, _ht, _ct = _make_engine(tmp_path)
    try:
        engine.pause_agent("heron")
        engine.send_dm_from_user("heron", "quick check")
        poll1 = engine.poll_agent("heron")
        assert poll1.wake is not None
        assert engine.ack_wake("heron", poll1.wake.wake_seq) is True

        # Interrupting a paused agent's 1-turn DM must return it to paused (not idle)
        view = engine.interrupt_agent("heron")
        assert view.state == "paused"

        # Scheduling a follow-up wake before the wrapper polls must NOT drop cancel=True
        engine.send_dm_from_user("heron", "follow-up")
        poll2 = engine.poll_agent("heron")
        assert poll2.cancel is True
        assert poll2.wake is not None
    finally:
        db.close()


def test_missed_heartbeat_marks_container_dead_and_restart_clears_stale_heartbeat(tmp_path: Path) -> None:
    db, _board, _shared, _sse, engine, _ht, _ct = _make_engine(tmp_path)
    try:
        engine.record_heartbeat("heron", 100.0, 1_700_000_000.0)
        failed = engine.check_heartbeats(200.0, 1_700_000_100.0)
        assert failed == ["heron"]
        assert engine.get_agent_view("heron").container_alive is False

        # Restarting clears stale heartbeat so next heartbeat tick does not immediately re-fail it
        engine.restart_agent("heron", container_alive=True)
        assert engine.check_heartbeats(250.0, 1_700_000_150.0) == []
        assert engine.get_agent_view("heron").state == "idle"
    finally:
        db.close()


@pytest.mark.anyio
async def test_api_token_scrubbing_and_launcher_restart_flag(tmp_path: Path) -> None:
    db, board, shared, sse, engine, heron_tok, cedar_tok = _make_engine(tmp_path)
    secret = "session_secret_abc"
    app = create_app(
        db=db,
        engine=engine,
        board=board,
        shared=shared,
        sse=sse,
        vault=None,
        proxy=None,
        session_secret=secret,
        agent_tokens={"heron": heron_tok, "cedar": cedar_tok},
        session_dir=tmp_path,
        testing=True,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # Agent posts a body containing its raw proxy URL/token -> scrubbed before persistence
            post_resp = await client.post(
                "/agent/board/post",
                headers={"Authorization": f"Bearer {heron_tok}"},
                json={"body": f"leaked http://board-server:8080/proxy/{heron_tok}/v1/messages and {heron_tok}"},
            )
            assert post_resp.status_code == 201
            assert heron_tok not in post_resp.text

            snap = await client.get("/api/snapshot", headers={"Authorization": f"Bearer {secret}"})
            assert snap.status_code == 200
            assert heron_tok not in snap.text

            # Dead container restart: browser (no flag) gets 409; launcher Bearer + container_started=true succeeds
            engine.mark_agent_failed("cedar", "killed", container_alive=False)
            r_browser = await client.post(
                "/api/agents/cedar/restart",
                headers={"Cookie": f"bh_session={secret}"},
            )
            assert r_browser.status_code == 409
            r_cookie_flag = await client.post(
                "/api/agents/cedar/restart?container_started=true",
                headers={"Cookie": f"bh_session={secret}"},
            )
            assert r_cookie_flag.status_code == 409
            r_launcher = await client.post(
                "/api/agents/cedar/restart?container_started=true",
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert r_launcher.status_code == 200
            assert r_launcher.json()["state"] == "idle"
            assert r_launcher.json()["container_alive"] is True
    finally:
        db.close()


def test_helper_persists_server_config_and_retargets_host_dir_safely(tmp_path: Path) -> None:
    cfg = HarnessConfig(spend_alert_step_usd=12.5, heartbeat_timeout_s=90.0)
    plan = plan_start(
        session_dir=tmp_path / "sess",
        session_id="cfgtest",
        models=["gemini@low", "gpt-6.1@low"],
        problem_text="hello",
        env={"GEMINI_API_KEY": "k", "OPENROUTER_API_KEY": "k2"},
        config=cfg,
    )
    joined = "\n".join(plan.commands)
    assert ".harness-config.toml" in joined
    assert "BOARD_HARNESS_CONFIG=/session/.harness-config.toml" in joined
    assert "spend_alert_step_usd = 12.5" in joined

    # Seed manifest in /work-session-like dir, retarget to host dir ALSO containing '/work-session' and quotes
    src_dir = tmp_path / "work-session"
    src_dir.mkdir()
    (src_dir / ".launcher.json").write_text(
        '{"session_id":"cfgtest","network_mode":"open","agents":[{"name":"heron","model_alias":"gemini","reasoning_effort":"low","key_env":"GEMINI_API_KEY"}]}',
        encoding="utf-8",
    )
    tricky_host = "/Users/alice/work-session/bob's run"
    r_plan = plan_resume(
        session_dir=src_dir,
        host_session_dir=tricky_host,
        env={"GEMINI_API_KEY": "k"},
        config=cfg,
    )
    assert r_plan.session_dir == tricky_host
    assert all(str(src_dir) not in cmd for cmd in r_plan.commands)

    d_plan = plan_delete(session_dir=src_dir, host_session_dir=tricky_host, remove_folder=True)
    assert d_plan.session_dir == tricky_host
    assert any("rm -rf" in cmd and "bob" in cmd for cmd in d_plan.commands)

    rst_plan = plan_restart(session_dir=src_dir, agent_name="heron")
    assert any("--container-started" in cmd and "|| true" not in cmd for cmd in rst_plan.commands)


def test_command_end_scrubs_output_preview(tmp_path: Path) -> None:
    db, _board, _shared, _sse, engine, _ht, _ct = _make_engine(tmp_path)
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
