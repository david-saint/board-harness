"""In-session command CLI (`read`, `post`, `message`, `status`, `interrupt`, `pause`, `unpause`, `open`)."""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

_RANGE_RE = re.compile(r"^(\d+)(?:-(\d+))?$")
_CONTAINER_SECRET_PATH = Path("/run/board-harness/session_secret")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="board-harness",
        description="In-session command CLI for board-harness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_read = sub.add_parser("read", help="Read board posts.")
    p_read.add_argument("range", nargs="?", help="Optional post number (12) or range (3-9).")
    p_read.add_argument("--author", default=None, help="Filter by author.")
    p_read.add_argument("--search", default=None, help="Filter by substring in body.")

    p_post = sub.add_parser("post", help="Add a post to the board as user.")
    p_post.add_argument("text", nargs="*", help="Post text (reads stdin if omitted).")

    p_msg = sub.add_parser("message", help="Send a direct message to one agent.")
    p_msg.add_argument("agent", help="Target agent name.")
    p_msg.add_argument("text", nargs="+", help="Direct message body.")

    sub.add_parser("status", help="Show session status, agents, and spend.")

    p_int = sub.add_parser("interrupt", help="Interrupt one agent's current turn.")
    p_int.add_argument("agent", help="Target agent name.")

    p_pause = sub.add_parser("pause", help="Pause one agent or the whole session.")
    p_pause.add_argument("agent", nargs="?", help="Optional target agent name.")

    p_unpause = sub.add_parser("unpause", help="Unpause one agent or the whole session.")
    p_unpause.add_argument("agent", nargs="?", help="Optional target agent name.")

    p_restart = sub.add_parser("restart", help="Restart a failed agent.")
    p_restart.add_argument("agent", help="Target agent name.")
    p_restart.add_argument(
        "--container-started",
        action="store_true",
        help="Confirm the launcher already started the dead container.",
    )

    sub.add_parser("open", help="Mint a fresh single-use web UI link.")
    sub.add_parser("stop", help="Stop the running session cleanly.")
    return parser


def _scrub(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _error_detail(resp: httpx.Response, secret: str) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and "detail" in data:
            return _scrub(str(data["detail"]), secret)
    except ValueError:
        pass
    return _scrub(resp.text.strip() or f"HTTP {resp.status_code}", secret)


def _parse_range(raw: str) -> tuple[int, int]:
    match = _RANGE_RE.fullmatch(raw.strip())
    if match is None:
        raise ValueError(f"Invalid post range {raw!r}; expected N or N-M.")
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) is not None else start
    return start, end


def _format_post(post: dict[str, Any]) -> str:
    return f"#{post['id']} {post['author']} {post['created_at']}\n{post['body']}"


def _format_status(snapshot: dict[str, Any]) -> str:
    session = snapshot["session"]
    agents = snapshot["agents"]
    lines = [
        f"Session: {session['title']} [{session['status']}] | "
        f"network: {session['network_mode']} | total spend: ${float(session['spend_usd']):.2f}",
    ]
    for agent in agents:
        spend = agent["spend"]
        if spend.get("cost_known", True):
            spend_str = f"${float(spend.get('cost_usd', 0.0)):.2f}"
        else:
            total_tokens = (
                int(spend.get("input_tokens", 0))
                + int(spend.get("cached_input_tokens", 0))
                + int(spend.get("cache_write_tokens", 0))
                + int(spend.get("output_tokens", 0))
            )
            spend_str = f"{total_tokens} tokens (cost unknown)"
        lines.append(
            f"  {agent['name']:<10}  {agent['display_name']:<18}  {agent['state']:<8}  {spend_str}"
        )
    return "\n".join(lines)


def _run_command(
    args: argparse.Namespace,
    http: httpx.Client,
    headers: dict[str, str],
    secret: str,
) -> int:
    cmd: str = args.command

    if cmd == "read":
        bounds: tuple[int, int] | None = None
        if args.range is not None:
            try:
                bounds = _parse_range(args.range)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        params: dict[str, str] = {}
        if args.author:
            params["author"] = args.author
        if args.search:
            params["search"] = args.search
        resp = http.get("/api/posts", params=params, headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        posts = resp.json()
        if bounds is not None:
            start, end = bounds
            posts = [p for p in posts if start <= int(p["id"]) <= end]
        if posts:
            print("\n\n".join(_format_post(p) for p in posts))
        return 0

    if cmd == "post":
        body = " ".join(args.text) if args.text else sys.stdin.read()
        if not body.strip():
            print("Error: Post body cannot be empty.", file=sys.stderr)
            return 1
        resp = http.post("/api/posts", json={"body": body}, headers=headers)
        if resp.status_code != 201:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        post = resp.json()
        print(f"Posted #{post['id']}")
        return 0

    if cmd == "message":
        body = " ".join(args.text)
        if not body.strip():
            print("Error: Direct message body cannot be empty.", file=sys.stderr)
            return 1
        resp = http.post(f"/api/agents/{args.agent}/messages", json={"body": body}, headers=headers)
        if resp.status_code != 201:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print(f"Messaged {args.agent}")
        return 0

    if cmd == "status":
        resp = http.get("/api/snapshot", headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print(_format_status(resp.json()))
        return 0

    if cmd == "interrupt":
        resp = http.post(f"/api/agents/{args.agent}/interrupt", headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print(f"Interrupted {args.agent}")
        return 0

    if cmd == "pause":
        if args.agent:
            resp = http.post(f"/api/agents/{args.agent}/pause", headers=headers)
        else:
            resp = http.post("/api/session/pause", headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print(f"Paused {args.agent}" if args.agent else "Paused session")
        return 0

    if cmd == "unpause":
        if args.agent:
            resp = http.post(f"/api/agents/{args.agent}/unpause", headers=headers)
        else:
            resp = http.post("/api/session/unpause", headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print(f"Unpaused {args.agent}" if args.agent else "Unpaused session")
        return 0

    if cmd == "restart":
        restart_params = {"container_started": "true"} if getattr(args, "container_started", False) else None
        resp = http.post(f"/api/agents/{args.agent}/restart", params=restart_params, headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print(f"Restarted {args.agent}")
        return 0

    if cmd == "open":
        resp = http.post("/api/auth/nonce", headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        data = resp.json()
        print(data["url"])
        return 0

    if cmd == "stop":
        resp = http.post("/api/session/stop", headers=headers)
        if resp.status_code != 200:
            print(f"Error: {_error_detail(resp, secret)}", file=sys.stderr)
            return 1
        print("Stopping session")
        return 0

    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 2


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    environ = os.environ if env is None else env
    secret = environ.get("BOARD_HARNESS_SESSION_SECRET", "").strip()
    if not secret and env is None and _CONTAINER_SECRET_PATH.is_file():
        secret = _CONTAINER_SECRET_PATH.read_text(encoding="utf-8").strip()
    if not secret:
        print(
            "Error: BOARD_HARNESS_SESSION_SECRET is not set in the environment.",
            file=sys.stderr,
        )
        return 1

    base_url = environ.get("BOARD_HARNESS_URL", "http://localhost:8080").rstrip("/")
    headers = {"Authorization": f"Bearer {secret}"}

    try:
        if client is not None:
            return _run_command(args, client, headers, secret)
        with httpx.Client(base_url=base_url, timeout=30.0) as owned:
            return _run_command(args, owned, headers, secret)
    except httpx.HTTPError as exc:
        print(f"Request error: {_scrub(str(exc), secret)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
