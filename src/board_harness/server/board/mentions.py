"""Mention parser for board posts.

Strips Markdown fenced code blocks (backticks and tildes, length >= 3) and blockquote lines (`>`)
before matching `@name` case-insensitively on word boundaries.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

_QUOTE_LINE_RE = re.compile(r"^[ \t]*>")
_OPEN_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_MENTION_RE = re.compile(r"(?<![\w])@([a-zA-Z0-9_-]+)(?![\w-])")


def _strip_code_fences_and_quotes(body: str) -> str:
    """Return *body* with fenced code blocks and `>` blockquote lines removed."""
    visible: list[str] = []
    fence_char: str | None = None
    fence_len: int = 0

    for line in re.split(r"\r?\n", body):
        if fence_char is not None:
            stripped = line.lstrip(" \t").rstrip(" \t")
            if (
                len(stripped) >= fence_len
                and stripped[0] == fence_char
                and all(ch == fence_char for ch in stripped)
            ):
                fence_char = None
                fence_len = 0
            continue

        if _QUOTE_LINE_RE.match(line):
            continue

        open_match = _OPEN_FENCE_RE.match(line)
        if open_match is not None:
            marker = open_match.group(1)
            info = open_match.group(2)
            # In CommonMark, backtick fence info strings cannot contain backticks
            # (so inline code spans such as ```` ```foo``` ```` on a single line are not fences).
            if marker[0] == "`" and "`" in info:
                visible.append(line)
            else:
                fence_char = marker[0]
                fence_len = len(marker)
            continue

        visible.append(line)

    return "\n".join(visible)


def parse_mentions(body: str, valid_names: Iterable[str]) -> list[str]:
    """Parse deduplicated lowercase mention targets in order of first appearance.

    Only names in *valid_names* plus the two reserved targets ``all`` and ``user`` resolve.
    ``system`` never resolves as a mention target.
    """
    if not body:
        return []
    allowed = ({name.lower() for name in valid_names} - {"system"}) | {"all", "user"}
    cleaned = _strip_code_fences_and_quotes(body)
    found: list[str] = []
    seen: set[str] = set()
    for match in _MENTION_RE.finditer(cleaned):
        target = match.group(1).lower()
        if target in allowed and target not in seen:
            seen.add(target)
            found.append(target)
    return found
