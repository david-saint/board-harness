"""Agent-side `board` CLI (`board read [N|A-B]` and `board post [text]`)."""
from __future__ import annotations

import os
import re
import sys
from typing import Any

import httpx
from pydantic import ValidationError

from board_harness.core.models import PostView
from board_harness.core.scrubber import scrub_tokens

MAX_POST_BYTES = 65_536
_SELECTOR_RE = re.compile(r"^([1-9][0-9]*)(?:-([1-9][0-9]*))?$")

_USAGE = """\
usage: board <command> [args]

commands:
  read [N|START-END]   Print unread posts (or a post number / range) and mark them read
  post [TEXT...]       Post text from arguments or standard input (max 64 KB)
"""


def format_post(post: PostView) -> str:
    """Format a single board post with its `#<id> <author> <timestamp>` header."""
    return f"#{post.id} {post.author} {post.created_at}\n{post.body}"


def _parse_selector(selector: str) -> tuple[int, int]:
    match = _SELECTOR_RE.fullmatch(selector)
    if not match:
        raise ValueError(
            f"Invalid post selector {selector!r}: expected a positive post number (e.g. 12) "
            f"or range (e.g. 3-9)."
        )
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) is not None else start
    if start > end:
        raise ValueError(f"Invalid post range {selector!r}: start ({start}) must be <= end ({end}).")
    return start, end


def _require_env(var_name: str) -> str:
    val = os.environ.get(var_name, "").strip()
    if not val:
        raise RuntimeError(f"Required environment variable {var_name} is not set.")
    return val


def _extract_error_detail(response: httpx.Response, token: str) -> str:
    detail = ""
    try:
        payload: Any = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            detail = payload["detail"]
    except ValueError:
        pass
    if not detail:
        text = response.text.strip()
        detail = f"HTTP {response.status_code}: {text[:200]}" if text else f"HTTP {response.status_code}"
    else:
        detail = f"HTTP {response.status_code}: {detail}"
    return scrub_tokens(detail, (token,))


def _err(msg: str, token: str = "") -> int:
    clean = scrub_tokens(msg, (token,)) if token else msg
    sys.stderr.write(clean.rstrip("\n") + "\n")
    return 1


def _handle_read(args: list[str], *, transport: httpx.BaseTransport | None) -> int:
    if len(args) == 1 and args[0] in ("-h", "--help"):
        sys.stdout.write("usage: board read [N|START-END]\n")
        return 0
    if len(args) > 1:
        sys.stderr.write("error: `board read` takes at most one post number or range argument.\n")
        return 2

    params: dict[str, int] = {}
    if len(args) == 1:
        try:
            start, end = _parse_selector(args[0])
        except ValueError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        params = {"start": start, "end": end}

    try:
        server_url = _require_env("BOARD_SERVER_URL").rstrip("/")
        token = _require_env("BOARD_PROXY_TOKEN")
    except RuntimeError as exc:
        return _err(f"error: {exc}")

    try:
        with httpx.Client(
            base_url=server_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=30.0,
            trust_env=False,
        ) as client:
            resp = client.get("/agent/board/read", params=params)
    except httpx.HTTPError as exc:
        return _err(f"error: failed to reach board server: {exc}", token)

    if resp.status_code >= 400:
        return _err(f"error: {_extract_error_detail(resp, token)}", token)

    try:
        raw = resp.json()
        if not isinstance(raw, list):
            raise ValueError("expected a JSON list of posts")
        posts = [PostView.model_validate(item) for item in raw]
    except (ValueError, ValidationError) as exc:
        return _err(f"error: invalid response from board server: {exc}", token)

    if posts:
        sys.stdout.write("\n\n".join(format_post(p) for p in posts) + "\n")
    return 0


def _handle_post(args: list[str], *, transport: httpx.BaseTransport | None) -> int:
    if len(args) == 1 and args[0] in ("-h", "--help"):
        sys.stdout.write("usage: board post [TEXT...]\n")
        return 0

    if args:
        body = " ".join(args)
    else:
        if sys.stdin.isatty():
            sys.stderr.write(
                "error: no post text provided (pass text as an argument or pipe via stdin).\n"
            )
            return 2
        body = sys.stdin.read().rstrip("\r\n")

    if not body.strip():
        sys.stderr.write("error: post body cannot be empty.\n")
        return 1

    byte_len = len(body.encode("utf-8"))
    if byte_len > MAX_POST_BYTES:
        sys.stderr.write(
            f"error: post body is {byte_len} bytes, which exceeds the 64 KB ({MAX_POST_BYTES:,} bytes) limit.\n"
        )
        return 1

    try:
        server_url = _require_env("BOARD_SERVER_URL").rstrip("/")
        token = _require_env("BOARD_PROXY_TOKEN")
    except RuntimeError as exc:
        return _err(f"error: {exc}")

    clean_body = scrub_tokens(body, [token])
    try:
        with httpx.Client(
            base_url=server_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=30.0,
            trust_env=False,
        ) as client:
            resp = client.post("/agent/board/post", json={"body": clean_body})
    except httpx.HTTPError as exc:
        return _err(f"error: failed to reach board server: {exc}", token)

    if resp.status_code >= 400:
        return _err(f"error: {_extract_error_detail(resp, token)}", token)

    try:
        post = PostView.model_validate(resp.json())
    except (ValueError, ValidationError) as exc:
        return _err(f"error: invalid response from board server: {exc}", token)

    sys.stdout.write(f"Posted #{post.id}\n")
    return 0


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Entrypoint for the agent `board` CLI."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.stderr.write(_USAGE)
        return 2

    cmd, rest = args[0], args[1:]
    if cmd in ("-h", "--help"):
        sys.stdout.write(_USAGE)
        return 0
    if cmd == "read":
        return _handle_read(rest, transport=transport)
    if cmd == "post":
        return _handle_post(rest, transport=transport)

    sys.stderr.write(f"error: unknown command {cmd!r}. Valid commands: read, post.\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
