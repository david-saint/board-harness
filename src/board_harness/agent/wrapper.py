"""Freehand `BoardAgent` wrapper, session config writer, and agent poll loop."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from freehand.runtime.agent import Agent, Cancelled

from board_harness.agent.board_cli import format_post
from board_harness.agent.prompt import build_agent_prompt
from board_harness.agent.snapshot import diff_snapshots, scan_shared_tree
from board_harness.agent.status_line import combine_status_line
from board_harness.core.catalog import ResolvedAgentModel, load_catalog
from board_harness.core.models import (
    AgentPollResponse,
    CommandEndRequest,
    CommandStartRequest,
    HeartbeatRequest,
    StatusLineResponse,
    TurnEndRequest,
    TurnEndResponse,
    WakePayload,
)
from board_harness.core.scrubber import scrub_tokens

_OUTPUT_PREVIEW_BYTES = 16 * 1024


def build_freehand_config(
    model: ResolvedAgentModel,
    *,
    server_url: str,
    token: str,
    shared_dir: str | Path = "/shared",
) -> dict[str, Any]:
    """Build the Freehand `config.json` dict for a containerised agent behind the server proxy."""
    api_base = f"{server_url.rstrip('/')}/proxy/{token}"
    cfg: dict[str, Any] = {
        "provider": model.freehand_provider,
        "model": model.model_id,
        "api_base": api_base,
        "workdir": str(shared_dir),
        "context_window": model.context_window,
        "status_line": True,
        "max_turns": None,
        "max_cost_usd": None,
        "unbounded_connection_retries": False,
        "retry_budget_s": 60,
    }

    if model.provider_route == "anthropic":
        cfg["auth"] = "api_key"
        cfg["api_key_env"] = "BOARD_PROXY_TOKEN"
        cfg["reasoning_effort"] = model.reasoning_effort
    elif model.provider_route == "gemini":
        cfg["auth"] = "none"
        cfg["api_key_env"] = None
        cfg["reasoning_effort"] = model.reasoning_effort
        cfg["send_reasoning"] = "auto"
        cfg["request_extra"] = None
    elif model.provider_route == "openrouter":
        cfg["auth"] = "none"
        cfg["api_key_env"] = None
        cfg["send_reasoning"] = True
        cfg["reasoning_effort"] = None
        cfg["request_extra"] = {"reasoning": {"effort": model.reasoning_effort}}
    else:
        raise ValueError(f"Unsupported provider_route: {model.provider_route!r}")

    return cfg


def write_freehand_session(
    root: Path,
    model: ResolvedAgentModel,
    *,
    agent_name: str,
    other_names: list[str],
    server_url: str,
    token: str,
    shared_dir: str | Path = "/shared",
    base_prompt: str | None = None,
) -> None:
    """Write Freehand's `config.json` and `prompt.md` without touching `transcript.json` or `.state/`."""
    session_root = Path(root)
    session_root.mkdir(parents=True, exist_ok=True)

    cfg = build_freehand_config(model, server_url=server_url, token=token, shared_dir=shared_dir)
    prompt = build_agent_prompt(agent_name, other_names, base_prompt=base_prompt)

    cfg_tmp = session_root / "config.json.tmp"
    cfg_tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(cfg_tmp, session_root / "config.json")

    prompt_tmp = session_root / "prompt.md.tmp"
    prompt_tmp.write_text(prompt, encoding="utf-8")
    os.replace(prompt_tmp, session_root / "prompt.md")


def format_wake_message(wake: WakePayload) -> str:
    """Render a `WakePayload` into the user message text delivered into Freehand's turn."""
    parts: list[str] = []
    if wake.nudge_text:
        parts.append(wake.nudge_text)
    if wake.posts:
        parts.append("\n\n".join(format_post(p) for p in wake.posts))
    if wake.direct_messages:
        for dm in wake.direct_messages:
            parts.append(f"Direct message from user:\n{dm.body}")
    if wake.other_unread_count > 0 and not wake.nudge_text:
        noun = "post" if wake.other_unread_count == 1 else "posts"
        parts.append(f"You have {wake.other_unread_count} other unread {noun} on the board.")
    if not parts:
        parts.append("New activity on the board.")
    return "\n\n".join(parts)


def _scrub_obj(value: Any, token: str) -> Any:
    if isinstance(value, str):
        return scrub_tokens(value, (token,))
    if isinstance(value, dict):
        return {str(k): _scrub_obj(v, token) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_obj(v, token) for v in value]
    if isinstance(value, tuple):
        return [_scrub_obj(v, token) for v in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return scrub_tokens(str(value), (token,))


def _read_tail_preview(
    path_str: str | None,
    token: str,
    *,
    cmd_prefix: bytes | None = None,
) -> tuple[str, bool]:
    if not path_str:
        return "", False
    path = Path(path_str)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            body_offset = 0
            if cmd_prefix and size >= len(cmd_prefix):
                head = fh.read(len(cmd_prefix))
                if head == cmd_prefix:
                    body_offset = len(cmd_prefix)
                else:
                    fh.seek(0)
            body_size = max(size - body_offset, 0)
            if body_size == 0:
                return "", False
            if body_size > _OUTPUT_PREVIEW_BYTES:
                fh.seek(size - _OUTPUT_PREVIEW_BYTES)
                raw = fh.read(_OUTPUT_PREVIEW_BYTES)
                truncated = True
            else:
                fh.seek(body_offset)
                raw = fh.read(body_size)
                truncated = False
    except OSError:
        return "", False
    text = raw.decode("utf-8", errors="replace")
    return scrub_tokens(text, (token,)), truncated


def _is_proxy_state_gate_error(summary: str | None) -> bool:
    """Return True when a turn ended with a proxy 403 due to server-side state change (interrupt/pause/stop)."""
    if not summary:
        return False
    low = summary.lower()
    return "http 403" in low and "not in working state" in low


class BoardAgent(Agent):
    """Freehand `Agent` subclass integrating board status lines, `/shared` hooks, and token scrubbing.

    Only `status_line()` (and `log()` for token scrubbing) extend Freehand's methods; Freehand's
    ReAct loop, model calls, tool execution, cancellation, and transcript management run unmodified.
    """

    def __init__(
        self,
        root: Path,
        *,
        server_url: str,
        token: str,
        transport: httpx.BaseTransport | None = None,
        shared_dir: Path | str = Path("/shared"),
        output_poll_interval_s: float = 0.25,
    ) -> None:
        super().__init__(Path(root))
        self._server_url = server_url.rstrip("/")
        self._token = token
        self._shared_dir = Path(shared_dir)
        self._output_poll_interval_s = max(0.02, float(output_poll_interval_s))
        self._client = httpx.Client(
            base_url=self._server_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=30.0,
            trust_env=False,
        )

        # Per-turn status line suffix cache (Freehand invokes status_line() twice per model call).
        self._status_cache_turn: int | None = None
        self._status_cache_resp: StatusLineResponse | None = None
        self._last_seen_board_post_id: int | None = None

        # Pre/post bash snapshot tracking for `/shared` attribution windows and live stdout tailing.
        self._cmd_lock = threading.Lock()
        self._active_cmd_id: str | None = None
        self._active_cmd_before: dict[str, tuple[int, int]] | None = None
        self._active_cmd_output_path: str | None = None
        self._active_cmd_prefix: bytes | None = None
        self._tail_stop: threading.Event | None = None
        self._tail_thread: threading.Thread | None = None
        self._pending_cmd_desc: str = ""
        self._pending_cmd_output_path: str | None = None

        # Buffered assistant text streamed via Freehand's `stream` observer events.
        self._assistant_lock = threading.Lock()
        self._assistant_chunks: list[str] = []

        self.pre_bash_hook = self._pre_bash_hook
        self.post_bash_hook = self._post_bash_hook
        self.observer = self._on_observe

    @property
    def last_seen_board_post_id(self) -> int | None:
        return self._last_seen_board_post_id

    def scrub(self, text: str) -> str:
        return scrub_tokens(text, (self._token,))

    def log(self, msg: str) -> None:
        super().log(self.scrub(msg))

    def status_line(self) -> str:
        base = super().status_line()
        turn = int(self.meta.get("turn") or 0)
        if self._status_cache_turn == turn and self._status_cache_resp is not None:
            cached = self._status_cache_resp
            return combine_status_line(base, cached.board_segment, cached.shared_segment)

        try:
            resp = self._client.get("/agent/status-line", timeout=10.0)
            resp.raise_for_status()
            parsed = StatusLineResponse.model_validate(resp.json())
        except Exception:
            return base

        self._status_cache_turn = turn
        self._status_cache_resp = parsed
        self._last_seen_board_post_id = parsed.last_seen_board_post_id
        return combine_status_line(base, parsed.board_segment, parsed.shared_segment)

    def _clear_assistant_buffer(self) -> None:
        with self._assistant_lock:
            self._assistant_chunks.clear()

    def _flush_assistant_text(self) -> None:
        with self._assistant_lock:
            if not self._assistant_chunks:
                return
            raw = "".join(self._assistant_chunks)
            self._assistant_chunks.clear()
        text = self.scrub(raw).strip()
        if not text:
            return
        event_payload: dict[str, Any] = {
            "kind": "assistant",
            "turn": int(self.meta.get("turn") or 0),
            "text": text,
            "data": {"text": text},
        }
        with contextlib.suppress(Exception):
            self._client.post("/agent/events", json=event_payload, timeout=10.0)

    def _start_output_tailer(
        self,
        cmd_id: str,
        out_path: str,
        turn: int,
        cmd_prefix: bytes | None,
    ) -> None:
        stop_ev = threading.Event()
        with self._cmd_lock:
            prev_stop = self._tail_stop
            self._tail_stop = stop_ev
        if prev_stop is not None:
            prev_stop.set()

        def _tail() -> None:
            last_size = -1
            last_mtime_ns = -1
            last_preview = ""
            path = Path(out_path)
            while not stop_ev.wait(self._output_poll_interval_s):
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_size == last_size and st.st_mtime_ns == last_mtime_ns:
                    continue
                last_size = st.st_size
                last_mtime_ns = st.st_mtime_ns
                preview, truncated = _read_tail_preview(out_path, self._token, cmd_prefix=cmd_prefix)
                if not preview or preview == last_preview:
                    continue
                last_preview = preview
                payload: dict[str, Any] = {
                    "kind": "command_output",
                    "cmd_id": cmd_id,
                    "turn": turn,
                    "output_preview": preview,
                    "output_truncated": truncated,
                    "data": {
                        "cmd_id": cmd_id,
                        "output_preview": preview,
                        "output_truncated": truncated,
                    },
                }
                with contextlib.suppress(Exception):
                    self._client.post("/agent/events", json=payload, timeout=10.0)

        thread = threading.Thread(target=_tail, daemon=True, name=f"board-cmd-tail-{cmd_id[:8]}")
        with self._cmd_lock:
            self._tail_thread = thread
        thread.start()

    def _pre_bash_hook(self, cmd: str) -> str | None:
        cmd_id = uuid.uuid4().hex
        started_mono = time.monotonic()
        before = scan_shared_tree(self._shared_dir)
        cmd_prefix = f"$ {cmd}\n".encode()
        with self._cmd_lock:
            desc = self._pending_cmd_desc
            out_path = self._pending_cmd_output_path
            self._pending_cmd_desc = ""
            self._pending_cmd_output_path = None
            self._active_cmd_id = cmd_id
            self._active_cmd_before = before
            self._active_cmd_output_path = out_path
            self._active_cmd_prefix = cmd_prefix

        payload = CommandStartRequest(
            cmd_id=cmd_id,
            started_mono=started_mono,
            description=self.scrub(desc),
            command=self.scrub(cmd),
        )
        with contextlib.suppress(Exception):
            self._client.post("/agent/shared/cmd-start", json=payload.model_dump(mode="json"), timeout=10.0)
        if out_path:
            self._start_output_tailer(cmd_id, out_path, int(self.meta.get("turn") or 0), cmd_prefix)
        return None

    def _post_bash_hook(self, cmd: str, rc: int, dur: float) -> None:
        self.close_active_command(exit_code=rc)

    def close_active_command(self, *, exit_code: int | None = None) -> None:
        """Close any open `/shared` command attribution window (normal finish or cancelled command)."""
        with self._cmd_lock:
            cmd_id = self._active_cmd_id
            before = self._active_cmd_before
            out_path = self._active_cmd_output_path
            cmd_prefix = self._active_cmd_prefix
            tail_stop = self._tail_stop
            tail_thread = self._tail_thread
            self._active_cmd_id = None
            self._active_cmd_before = None
            self._active_cmd_output_path = None
            self._active_cmd_prefix = None
            self._tail_stop = None
            self._tail_thread = None

        if tail_stop is not None:
            tail_stop.set()
        if tail_thread is not None and tail_thread.is_alive() and tail_thread is not threading.current_thread():
            tail_thread.join(timeout=2.0)

        if cmd_id is None or before is None:
            return

        ended_mono = time.monotonic()
        after = scan_shared_tree(self._shared_dir)
        changed_paths, deleted_paths = diff_snapshots(before, after, root=self._shared_dir)
        output_preview, output_truncated = _read_tail_preview(out_path, self._token, cmd_prefix=cmd_prefix)

        payload = CommandEndRequest(
            cmd_id=cmd_id,
            ended_mono=ended_mono,
            exit_code=exit_code,
            changed_paths=changed_paths,
            deleted_paths=deleted_paths,
            output_preview=output_preview,
            output_truncated=output_truncated,
            output_full_path=out_path,
        )
        with contextlib.suppress(Exception):
            self._client.post("/agent/shared/cmd-end", json=payload.model_dump(mode="json"), timeout=10.0)

    def _on_observe(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "model_call":
            self._clear_assistant_buffer()
            return

        if kind == "stream":
            event = data.get("event")
            ev_data = data.get("data")
            if event == "response.output_text.delta" and isinstance(ev_data, dict):
                delta = ev_data.get("delta")
                if isinstance(delta, str) and delta:
                    with self._assistant_lock:
                        self._assistant_chunks.append(delta)
            elif event in ("response.output_item.done", "response.completed"):
                self._flush_assistant_text()
            return

        if kind == "retry":
            self._clear_assistant_buffer()

        if kind == "tool_start":
            self._flush_assistant_text()
            if data.get("name") == "bash":
                args = data.get("args")
                desc = str(args.get("description") or "") if isinstance(args, dict) else ""
                out_path = data.get("output")
                with self._cmd_lock:
                    self._pending_cmd_desc = desc
                    self._pending_cmd_output_path = str(out_path) if out_path else None

        if kind not in (
            "tool_start",
            "retry",
            "transport_fallback",
            "compaction_start",
            "assistant",
            "error",
            "notice",
        ):
            return

        scrubbed_data = _scrub_obj(data, self._token)
        event_payload: dict[str, Any] = {
            "kind": kind,
            "turn": int(self.meta.get("turn") or 0),
            "data": scrubbed_data,
        }
        if kind == "tool_start" and isinstance(scrubbed_data, dict):
            args_dict = scrubbed_data.get("args")
            if isinstance(args_dict, dict):
                if "description" in args_dict:
                    event_payload["description"] = args_dict["description"]
                if "command" in args_dict:
                    event_payload["command"] = args_dict["command"]
            if scrubbed_data.get("output"):
                event_payload["output_full_path"] = scrubbed_data["output"]

        with contextlib.suppress(Exception):
            self._client.post("/agent/events", json=event_payload, timeout=10.0)

    def send_heartbeat(self, mono: float, wall_ts: float) -> None:
        req = HeartbeatRequest(mono=float(mono), wall=float(wall_ts))
        with contextlib.suppress(Exception):
            self._client.post("/agent/heartbeat", json=req.model_dump(mode="json"), timeout=10.0)

    def poll_server(self) -> AgentPollResponse:
        resp = self._client.get("/agent/poll", timeout=30.0)
        resp.raise_for_status()
        return AgentPollResponse.model_validate(resp.json())

    def ack_wake(self, wake_seq: int) -> bool:
        resp = self._client.post("/agent/wake-ack", json={"wake_seq": wake_seq}, timeout=10.0)
        if resp.status_code == 409:
            return False
        resp.raise_for_status()
        return True

    def report_turn_end(self, reply_text: str) -> TurnEndResponse | None:
        req = TurnEndRequest(
            reply_text=self.scrub(reply_text),
            last_seen_post_id=self._last_seen_board_post_id,
        )
        resp = self._client.post("/agent/turn-end", json=req.model_dump(mode="json"), timeout=10.0)
        if resp.status_code == 409:
            return None
        resp.raise_for_status()
        return TurnEndResponse.model_validate(resp.json())

    def report_failed(self, reason: str, *, container_alive: bool = True) -> None:
        clean_reason = self.scrub(reason)
        with contextlib.suppress(Exception):
            self._client.post(
                "/agent/failed",
                json={"reason": clean_reason, "container_alive": container_alive},
                timeout=10.0,
            )

    def close_http(self) -> None:
        with contextlib.suppress(Exception):
            self._client.close()


def run_wrapper(
    agent: BoardAgent,
    *,
    sleep: Callable[[float], Any] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    poll_interval_s: float = 0.5,
    heartbeat_interval_s: float = 5.0,
) -> int:
    """Start *agent*, send heartbeats, and drive wakes/DMs/cancels/restarts/stops via `/agent/poll`."""
    agent.start()

    last_hb = float(monotonic())
    agent.send_heartbeat(last_hb, float(wall()))

    stop_event = threading.Event()
    failed_event = threading.Event()
    cancel_requested = threading.Event()
    turn_state_lock = threading.Lock()
    wake_lock = threading.Lock()
    claimed_wake_seq: int = -1
    turn_thread: threading.Thread | None = None

    def _run_turn_chain(initial_wake: WakePayload) -> None:
        nonlocal claimed_wake_seq
        current_wake: WakePayload | None = initial_wake
        try:
            while current_wake is not None:
                if stop_event.is_set() or cancel_requested.is_set():
                    return
                # Drain any stale queued DMs from a prior turn's final model call before acking the next wake
                # (the server resets unconsumed final-call DMs back to delivered=0 and includes them in `wake`).
                agent.take_pending()
                if not agent.ack_wake(current_wake.wake_seq):
                    return
                prompt_text = format_wake_message(current_wake)
                status, summary = agent.submit(prompt_text, clear_cancel=False)
                if status in ("replied", "done"):
                    end_resp = agent.report_turn_end(summary)
                    if end_resp is None:
                        return
                    if end_resp.action == "continue" and end_resp.wake is not None:
                        with wake_lock:
                            if end_resp.wake.wake_seq > claimed_wake_seq:
                                claimed_wake_seq = end_resp.wake.wake_seq
                        current_wake = end_resp.wake
                        continue
                    return

                with turn_state_lock:
                    was_cancelled = stop_event.is_set() or cancel_requested.is_set()
                if was_cancelled or _is_proxy_state_gate_error(summary):
                    agent._clear_assistant_buffer()
                    agent.close_active_command()
                    agent.interrupted()
                    return

                reason = agent.scrub(summary or f"turn ended with status {status}")
                agent.log(f"turn failed ({status}): {reason}")
                failed_event.set()
                agent.report_failed(reason, container_alive=True)
                return
        except Cancelled:
            agent._clear_assistant_buffer()
            agent.close_active_command()
            agent.interrupted()
            return
        except Exception as exc:
            agent._clear_assistant_buffer()
            agent.close_active_command()
            with turn_state_lock:
                was_cancelled = stop_event.is_set() or cancel_requested.is_set()
            if was_cancelled:
                agent.interrupted()
                return
            reason = agent.scrub(f"{type(exc).__name__}: {exc}")
            tb = agent.scrub(traceback.format_exc())
            agent.log(f"unexpected error during turn: {reason}\n{tb}")
            failed_event.set()
            agent.report_failed(reason, container_alive=True)
            return

    def _join_turn(*, cancel_if_running: bool) -> None:
        nonlocal turn_thread
        if turn_thread is None:
            return
        if turn_thread.is_alive():
            if cancel_if_running:
                with turn_state_lock:
                    cancel_requested.set()
                agent.cancel()
            turn_thread.join()
        turn_thread = None

    try:
        while not stop_event.is_set():
            now_mono = float(monotonic())
            if now_mono - last_hb >= heartbeat_interval_s:
                agent.send_heartbeat(now_mono, float(wall()))
                last_hb = now_mono

            try:
                poll = agent.poll_server()
            except Exception:
                sleep(poll_interval_s)
                continue

            if poll.stop:
                with turn_state_lock:
                    stop_event.set()
                    cancel_requested.set()
                _join_turn(cancel_if_running=True)
                return 0

            if poll.restart:
                _join_turn(cancel_if_running=True)
                with wake_lock:
                    claimed_wake_seq = -1
                failed_event.clear()
                with turn_state_lock:
                    cancel_requested.clear()
                agent.reset_cancel()

            if poll.cancel:
                if turn_thread is not None and turn_thread.is_alive():
                    _join_turn(cancel_if_running=True)
                else:
                    turn_thread = None

            if poll.queued_dms:
                for dm in poll.queued_dms:
                    agent.queue_message(f"Direct message from user:\n{dm.body}")

            if poll.wake is not None and not failed_event.is_set():
                if turn_thread is not None and not turn_thread.is_alive():
                    turn_thread = None
                if turn_thread is None:
                    with wake_lock:
                        already_claimed = poll.wake.wake_seq <= claimed_wake_seq
                        if not already_claimed:
                            claimed_wake_seq = poll.wake.wake_seq
                    if not already_claimed:
                        with turn_state_lock:
                            cancel_requested.clear()
                        agent.reset_cancel()
                        turn_thread = threading.Thread(
                            target=_run_turn_chain,
                            args=(poll.wake,),
                            daemon=True,
                            name="board-agent-turn",
                        )
                        turn_thread.start()

            sleep(poll_interval_s)
    finally:
        with turn_state_lock:
            stop_event.set()
            cancel_requested.set()
        _join_turn(cancel_if_running=True)
        agent.close_http()

    return 0


def main() -> int:
    """Container entrypoint (`board-harness-wrapper`) configured via `BOARD_*` environment variables."""
    server_url = os.environ["BOARD_SERVER_URL"]
    token = os.environ["BOARD_PROXY_TOKEN"]
    agent_name = os.environ["BOARD_AGENT_NAME"]
    other_raw = os.environ.get("BOARD_OTHER_AGENTS", "")
    other_names = [n.strip() for n in other_raw.split(",") if n.strip()]
    model_spec = os.environ["BOARD_MODEL"]
    root = Path(os.environ.get("FREEHAND_SESSION", "/freehand"))
    shared_dir = Path(os.environ.get("BOARD_SHARED_DIR", "/shared"))

    model = load_catalog().resolve(model_spec)
    write_freehand_session(
        root,
        model,
        agent_name=agent_name,
        other_names=other_names,
        server_url=server_url,
        token=token,
        shared_dir=shared_dir,
    )
    agent = BoardAgent(root, server_url=server_url, token=token, shared_dir=shared_dir)

    if threading.current_thread() is threading.main_thread():
        def _handle_sig(_signum: int, _frame: Any) -> None:
            agent.cancel()
            sys.exit(0)

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

    return run_wrapper(agent)


if __name__ == "__main__":
    sys.exit(main())
