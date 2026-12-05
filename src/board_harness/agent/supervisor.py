"""Minimal PID-1 supervisor hosting the agent wrapper subprocess inside each agent container.

Behaviour:
- Wrapper exits 0 -> supervisor exits 0 cleanly (no failure reported, no network needed).
- Wrapper crashes (non-zero exit or signal) -> reports `POST /agent/failed` once with
  `container_alive=True` and scrubbed reason, then stays parked polling `GET /agent/poll`
  for `restart` (respawns wrapper) or `stop` (exits 0 without respawning).
- Receives `SIGTERM` / `SIGINT` (e.g. `docker stop`) -> stops any running wrapper process
  group cleanly and exits 0 promptly.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import httpx

from board_harness.core.models import AgentPollResponse
from board_harness.core.scrubber import scrub_tokens

_STDERR_TAIL_LINES = 40
_STDERR_TAIL_MAX_CHARS = 2000


def _kill_process_group(proc: subprocess.Popen[str], sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.send_signal(sig)


def _format_crash_reason(returncode: int, stderr_tail: str, token: str) -> str:
    if returncode < 0:
        sig_num = -returncode
        try:
            sig_name = signal.Signals(sig_num).name
        except ValueError:
            sig_name = f"SIG{sig_num}"
        base = f"wrapper killed by signal {sig_name} ({returncode})"
    else:
        base = f"wrapper exited with code {returncode}"

    clean_tail = scrub_tokens(stderr_tail.strip(), (token,))
    if clean_tail:
        if len(clean_tail) > _STDERR_TAIL_MAX_CHARS:
            clean_tail = clean_tail[-_STDERR_TAIL_MAX_CHARS:]
        return scrub_tokens(f"{base}: {clean_tail}", (token,))
    return scrub_tokens(base, (token,))


def _terminate_child(proc: subprocess.Popen[str], grace_s: float = 3.0) -> None:
    if proc.poll() is not None:
        return
    _kill_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    _kill_process_group(proc, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2.0)


def run_supervisor(
    wrapper_argv: list[str],
    *,
    server_url: str,
    token: str,
    transport: httpx.BaseTransport | None = None,
    poll_interval_s: float = 1.0,
    sleep: Callable[[float], Any] = time.sleep,
) -> int:
    """Supervise *wrapper_argv* with crash parking, token-scrubbed failure reporting, and SIGTERM handling."""
    base_url = server_url.rstrip("/")
    stop_requested = threading.Event()
    proc_lock = threading.Lock()
    active_proc: list[subprocess.Popen[str] | None] = [None]

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_requested.set()
        with proc_lock:
            current = active_proc[0]
        if current is not None and current.poll() is None:
            _kill_process_group(current, signal.SIGTERM)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    def _wait_interval() -> None:
        if sleep is time.sleep:
            stop_requested.wait(poll_interval_s)
        else:
            sleep(poll_interval_s)

    client = httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {token}"},
        transport=transport,
        timeout=30.0,
        trust_env=False,
    )

    try:
        while not stop_requested.is_set():
            tail_lines: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
            proc = subprocess.Popen(
                list(wrapper_argv),
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            with proc_lock:
                active_proc[0] = proc

            def _drain_stderr(
                pipe: Any = proc.stderr,
                buf: deque[str] = tail_lines,
            ) -> None:
                if pipe is None:
                    return
                try:
                    for line in pipe:
                        clean = scrub_tokens(line, (token,))
                        buf.append(clean)
                        try:
                            sys.stderr.write(clean)
                            sys.stderr.flush()
                        except OSError:
                            pass
                finally:
                    with contextlib.suppress(OSError):
                        pipe.close()

            reader = threading.Thread(target=_drain_stderr, daemon=True, name="supervisor-stderr")
            reader.start()

            try:
                while proc.poll() is None:
                    if stop_requested.is_set():
                        _terminate_child(proc)
                        return 0
                    try:
                        proc.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                with proc_lock:
                    active_proc[0] = None
                reader.join(timeout=2.0)

            if stop_requested.is_set():
                return 0

            rc = proc.returncode
            if rc == 0:
                return 0

            # Wrapper crashed: report failure once, then stay parked polling for restart or stop.
            reason = _format_crash_reason(rc, "".join(tail_lines), token)
            with contextlib.suppress(Exception):
                client.post(
                    "/agent/failed",
                    json={"reason": reason, "container_alive": True},
                    timeout=10.0,
                )

            while not stop_requested.is_set():
                try:
                    resp = client.get("/agent/poll", timeout=30.0)
                    resp.raise_for_status()
                    poll = AgentPollResponse.model_validate(resp.json())
                except Exception:
                    _wait_interval()
                    continue

                if poll.stop:
                    return 0
                if poll.restart:
                    break
                _wait_interval()

        return 0
    finally:
        with proc_lock:
            remaining = active_proc[0]
        if remaining is not None:
            _terminate_child(remaining)
        with contextlib.suppress(Exception):
            client.close()


def main(argv: list[str] | None = None) -> int:
    """Container entrypoint (`board-harness-supervisor`)."""
    args = list(sys.argv[1:] if argv is None else argv)
    server_url = os.environ["BOARD_SERVER_URL"]
    token = os.environ["BOARD_PROXY_TOKEN"]
    default_wrapper = (
        ["board-harness-wrapper"]
        if shutil.which("board-harness-wrapper")
        else [sys.executable, "-m", "board_harness.agent.wrapper"]
    )
    wrapper_argv = args if args else default_wrapper
    return run_supervisor(wrapper_argv, server_url=server_url, token=token)


if __name__ == "__main__":
    sys.exit(main())
