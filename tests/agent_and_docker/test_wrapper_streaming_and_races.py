"""Behavioural tests for the agent wrapper's live streaming, cancel/403/409 races, and >5 MiB snapshots.

Covers:
- In-flight interrupt/pause/stop proxy 403 race does not mark an agent `failed`.
- Genuine non-state proxy 403 still marks the agent `failed`.
- Exception raised after cancel is requested does not mark the agent `failed`.
- Live streaming command output (`command_output` events) with token scrubbing.
- Streamed assistant text deltas between commands with retry buffer reset and token scrubbing.
- HTTP 409 from `POST /agent/turn-end` does not mark the agent `failed`.
- Stale queued DM drained before next wake avoids duplicate delivery.
- File growing past 5 MiB is not falsely reported as deleted.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import freehand.runtime.agent as fh_agent
import httpx
import pytest

from board_harness.agent.snapshot import diff_snapshots, scan_shared_tree
from board_harness.agent.wrapper import BoardAgent, run_wrapper, write_freehand_session
from board_harness.core.catalog import load_catalog
from board_harness.core.models import (
    AgentPollResponse,
    CommandEndRequest,
    PostView,
    StatusLineResponse,
    TurnEndResponse,
    WakePayload,
)

SERVER_URL = "http://board-server:8080"
TOKEN = "tok_review_v2_secret_987654"
POST_TS = "2026-12-05T12:00:00.000Z"


class _MiniAgentServer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.requests: list[tuple[str, str, Any]] = []
        self.polls: list[tuple[AgentPollResponse, Any]] = []
        self.transport = httpx.MockTransport(self._handle)

    def push_poll(self, *, after: Any = None, **kwargs: Any) -> None:
        with self.cond:
            self.polls.append((AgentPollResponse(**kwargs), after))
            self.cond.notify_all()

    def bodies(self, key: str) -> list[Any]:
        with self.lock:
            return [body for m, p, body in self.requests if f"{m} {p}" == key]

    def count(self, key: str) -> int:
        return len(self.bodies(key))

    def wait_for(self, key: str, n: int, timeout: float = 8.0) -> None:
        with self.cond:
            ok = self.cond.wait_for(
                lambda: sum(1 for m, p, _ in self.requests if f"{m} {p}" == key) >= n,
                timeout=timeout,
            )
        assert ok, f"timed out waiting for {n}x {key}"

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        key = f"{request.method} {request.url.path}"
        with self.cond:
            self.requests.append((request.method, request.url.path, body))
            self.cond.notify_all()

        if key == "GET /agent/status-line":
            return httpx.Response(
                200,
                json=StatusLineResponse(
                    board_segment="board: 0 unread",
                    shared_segment="",
                    last_seen_board_post_id=1,
                    last_status_shared_seq=0,
                ).model_dump(mode="json"),
            )
        if key == "GET /agent/poll":
            with self.cond:
                while not self.polls:
                    if not self.cond.wait(timeout=8.0):
                        return httpx.Response(200, json=AgentPollResponse(stop=True).model_dump(mode="json"))
                resp, after = self.polls.pop(0)
            if after is not None:
                deadline = time.monotonic() + 8.0
                while not after() and time.monotonic() < deadline:
                    with self.cond:
                        self.cond.wait(timeout=0.02)
            return httpx.Response(200, json=resp.model_dump(mode="json"))
        if key == "POST /agent/turn-end":
            return httpx.Response(200, json=TurnEndResponse(action="idle").model_dump(mode="json"))
        if request.url.path in ("/agent/shared/cmd-start", "/agent/shared/cmd-end"):
            return httpx.Response(200, json={"recorded": 1})
        return httpx.Response(200, json={"ok": True})


def _make_agent(
    tmp_path: Path, server: _MiniAgentServer, *, output_poll_interval_s: float = 0.05
) -> tuple[BoardAgent, Path]:
    root = tmp_path / "fh"
    shared = tmp_path / "shared"
    root.mkdir()
    shared.mkdir()
    model = load_catalog().resolve("gemini")
    write_freehand_session(
        root,
        model,
        agent_name="heron",
        other_names=["cedar"],
        server_url=SERVER_URL,
        token=TOKEN,
        shared_dir=shared,
    )
    agent = BoardAgent(
        root,
        server_url=SERVER_URL,
        token=TOKEN,
        transport=server.transport,
        shared_dir=shared,
        output_poll_interval_s=output_poll_interval_s,
    )
    agent.log_to_stderr = False
    return agent, shared


def _wake(seq: int, text: str = "go") -> WakePayload:
    return WakePayload(
        wake_seq=seq,
        reason="user_post",
        posts=[PostView(id=seq, author="user", body=text, created_at=POST_TS)],
    )


class TestWrapperInterruptRaceAndTranscript:
    @pytest.mark.parametrize("state_label", ["idle", "paused"])
    def test_proxy_403_non_working_state_race_does_not_mark_agent_failed(
        self, tmp_path: Path, state_label: str
    ) -> None:
        server = _MiniAgentServer()
        agent, _ = _make_agent(tmp_path, server)

        calls = 0

        def scripted_call() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Simulate the exact proxy 403 error returned when server flipped agent out of working
                # before the wrapper polled cancel=True.
                raise fh_agent.ModelError(
                    403,
                    json.dumps(
                        {
                            "error": {
                                "type": "permission_error",
                                "message": f"Agent is not in working state (current state: {state_label})",
                            }
                        }
                    ),
                )
            return {
                "output": {"role": "assistant", "content": "recovered after interrupt"},
                "usage": {"input_tokens": 10, "output_tokens": 3},
                "model": "scripted",
                "status": "completed",
            }

        agent.call_model = scripted_call  # type: ignore[method-assign]
        server.push_poll(wake=_wake(1))
        # Delay cancel poll slightly so the 403 happens strictly BEFORE the wrapper polls cancel=True.
        server.push_poll(cancel=True, after=lambda: calls >= 1)
        server.push_poll(wake=_wake(2, "next turn"))
        server.push_poll(stop=True, after=lambda: server.count("POST /agent/turn-end") >= 1)

        rc = run_wrapper(agent, sleep=lambda _s: time.sleep(0.01))
        assert rc == 0
        assert server.count("POST /agent/failed") == 0
        assert server.count("POST /agent/turn-end") == 1
        assert server.bodies("POST /agent/turn-end")[0]["reply_text"] == "recovered after interrupt"

    def test_real_non_state_403_still_reports_agent_failed(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        agent, _ = _make_agent(tmp_path, server)

        def forbidden_model() -> dict[str, Any]:
            raise fh_agent.ModelError(
                403,
                json.dumps(
                    {
                        "error": {
                            "type": "permission_error",
                            "message": "Requested model does not match assigned agent model",
                        }
                    }
                ),
            )

        agent.call_model = forbidden_model  # type: ignore[method-assign]
        server.push_poll(wake=_wake(1))
        server.push_poll(stop=True, after=lambda: server.count("POST /agent/failed") >= 1)

        rc = run_wrapper(agent, sleep=lambda _s: time.sleep(0.01))
        assert rc == 0
        assert server.count("POST /agent/failed") == 1
        assert "403" in server.bodies("POST /agent/failed")[0]["reason"]

    def test_exception_after_cancel_requested_does_not_mark_agent_failed(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        agent, _ = _make_agent(tmp_path, server)
        entered = threading.Event()
        unblock = threading.Event()

        orig_cancel = agent.cancel

        def hooked_cancel() -> None:
            orig_cancel()
            unblock.set()

        agent.cancel = hooked_cancel  # type: ignore[method-assign]

        def failing_on_cut() -> dict[str, Any]:
            entered.set()
            assert unblock.wait(5.0)
            raise ConnectionResetError("socket cut by cancel")

        agent.call_model = failing_on_cut  # type: ignore[method-assign]
        server.push_poll(wake=_wake(1))
        server.push_poll(cancel=True, after=lambda: entered.is_set())
        server.push_poll(stop=True)

        rc = run_wrapper(agent, sleep=lambda _s: time.sleep(0.01))
        assert rc == 0
        assert server.count("POST /agent/failed") == 0

    def test_live_command_output_streams_incrementally_and_scrubs_tokens(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        agent, _ = _make_agent(tmp_path, server, output_poll_interval_s=0.05)

        secret_url = f"{SERVER_URL}/proxy/{TOKEN}/chat/completions"
        cmd = f"echo first-chunk-{secret_url}; sleep 0.35; echo second-chunk"
        bash_call = {
            "id": "call-live-1",
            "type": "function",
            "function": {
                "name": "bash",
                "arguments": json.dumps({"command": cmd, "description": "Stream test output"}),
            },
        }
        steps = [
            {
                "output": {"role": "assistant", "content": "", "tool_calls": [bash_call]},
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "model": "scripted",
                "status": "completed",
            },
            {
                "output": {"role": "assistant", "content": "finished"},
                "usage": {"input_tokens": 10, "output_tokens": 3},
                "model": "scripted",
                "status": "completed",
            },
        ]
        agent.call_model = lambda: steps.pop(0)  # type: ignore[method-assign]
        agent.start()
        status, reply = agent.submit("run streaming command")
        assert (status, reply) == ("replied", "finished")

        # Find command_output events and cmd-end index in request order
        cmd_output_indices = [
            idx
            for idx, (m, p, b) in enumerate(server.requests)
            if m == "POST" and p == "/agent/events" and isinstance(b, dict) and b.get("kind") == "command_output"
        ]
        cmd_end_indices = [
            idx for idx, (m, p, _) in enumerate(server.requests) if m == "POST" and p == "/agent/shared/cmd-end"
        ]
        assert cmd_output_indices, "expected live command_output events while command was running"
        assert cmd_end_indices
        assert max(cmd_output_indices) < cmd_end_indices[0], "tailer must stop before cmd-end"

        live_events = [server.requests[i][2] for i in cmd_output_indices]
        assert any("first-chunk-" in ev["output_preview"] for ev in live_events)
        assert all(TOKEN not in json.dumps(ev) for ev in live_events)
        assert all(not ev["output_preview"].startswith("$ ") for ev in live_events)

        (end_body,) = server.bodies("POST /agent/shared/cmd-end")
        end_req = CommandEndRequest.model_validate(end_body)
        assert "first-chunk-" in end_req.output_preview
        assert "second-chunk" in end_req.output_preview
        assert TOKEN not in end_req.output_preview
        assert not end_req.output_preview.startswith("$ ")

    def test_streamed_assistant_text_between_commands_is_forwarded_and_scrubbed(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        agent, _ = _make_agent(tmp_path, server)
        agent.start()

        # Simulate a failed attempt whose partial text must be discarded on retry.
        agent.observe("model_call", turn=1)
        agent.observe("stream", event="response.output_text.delta", data={"delta": "partial junk"})
        agent.observe("retry", reason="HTTP 503", attempt=1)

        # Simulate real Freehand 0.1.2 streaming events for text between commands.
        agent.observe("stream", event="response.output_text.delta", data={"delta": "Checking files via "})
        agent.observe(
            "stream",
            event="response.output_text.delta",
            data={"delta": f"{SERVER_URL}/proxy/{TOKEN}/v1/messages now."},
        )
        agent.observe("stream", event="response.output_item.done", data={})
        agent.observe("stream", event="response.completed", data={})

        assistant_events = [
            b for b in server.bodies("POST /agent/events") if isinstance(b, dict) and b.get("kind") == "assistant"
        ]
        assert len(assistant_events) == 1
        text = assistant_events[0]["text"]
        assert "Checking files via" in text
        assert "partial junk" not in text
        assert TOKEN not in json.dumps(assistant_events[0])
        assert "/proxy/[REDACTED]/" in text

    def test_turn_end_409_does_not_mark_agent_failed(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        orig_handle = server._handle

        def handle_409(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/agent/turn-end":
                with server.cond:
                    server.requests.append((request.method, request.url.path, json.loads(request.content)))
                    server.cond.notify_all()
                return httpx.Response(409, json={"detail": "agent not in working state"})
            return orig_handle(request)

        server.transport = httpx.MockTransport(handle_409)
        agent, _ = _make_agent(tmp_path, server)
        agent.call_model = lambda: {  # type: ignore[method-assign]
            "output": {"role": "assistant", "content": "late reply"},
            "usage": {"input_tokens": 5, "output_tokens": 2},
            "model": "scripted",
            "status": "completed",
        }
        server.push_poll(wake=_wake(1))
        server.push_poll(stop=True, after=lambda: server.count("POST /agent/turn-end") >= 1)

        rc = run_wrapper(agent, sleep=lambda _s: time.sleep(0.01))
        assert rc == 0
        assert server.count("POST /agent/turn-end") == 1
        assert server.count("POST /agent/failed") == 0

    def test_stale_queued_dm_drained_before_next_wake_avoids_duplicate_delivery(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        agent, _ = _make_agent(tmp_path, server)
        # Pre-seed an unconsumed DM left in Freehand's inbox from a previous turn's final model call.
        agent.queue_message("Direct message from user:\nplease check this")

        seen_prompts: list[list[dict[str, Any]]] = []

        def capture_call() -> dict[str, Any]:
            seen_prompts.append(json.loads(json.dumps(agent.items)))
            return {
                "output": {"role": "assistant", "content": "checked"},
                "usage": {"input_tokens": 5, "output_tokens": 2},
                "model": "scripted",
                "status": "completed",
            }

        agent.call_model = capture_call  # type: ignore[method-assign]
        server.push_poll(wake=_wake(1, "please check this"))
        server.push_poll(stop=True, after=lambda: server.count("POST /agent/turn-end") >= 1)

        rc = run_wrapper(agent, sleep=lambda _s: time.sleep(0.01))
        assert rc == 0
        assert len(seen_prompts) == 1
        user_msgs = [m["content"] for m in seen_prompts[0] if m.get("role") == "user"]
        assert sum("please check this" in str(c) for c in user_msgs) == 1


class TestLargeFileNotRecordedAsDeleted:
    def test_file_growing_past_5mb_is_not_reported_as_deleted(self, tmp_path: Path) -> None:
        server = _MiniAgentServer()
        agent, shared = _make_agent(tmp_path, server)

        big = shared / "data.bin"
        gone = shared / "gone.txt"
        big.write_bytes(b"a" * 1024)
        gone.write_text("bye", encoding="utf-8")

        before = scan_shared_tree(shared)
        assert "data.bin" in before and "gone.txt" in before

        # Grow data.bin past 5 MiB and genuinely delete gone.txt.
        os.truncate(big, 5 * 1024 * 1024 + 512)
        gone.unlink()

        after = scan_shared_tree(shared)
        assert "data.bin" not in after
        changed, deleted = diff_snapshots(before, after, root=shared)
        assert changed == []
        assert deleted == ["gone.txt"]

        # Verify through the actual BoardAgent pre/post bash hooks as well.
        big2 = shared / "grow2.bin"
        big2.write_bytes(b"small")
        agent.pre_bash_hook("truncate -s 6M grow2.bin")
        os.truncate(big2, 6 * 1024 * 1024)
        agent.post_bash_hook("truncate -s 6M grow2.bin", 0, 0.1)

        (end_body,) = server.bodies("POST /agent/shared/cmd-end")
        end_req = CommandEndRequest.model_validate(end_body)
        assert "grow2.bin" not in end_req.deleted_paths
        assert end_req.deleted_paths == []
