"""Scrub per-agent proxy tokens from logs, tracebacks, and UI/SSE payloads.

CRITICAL: Never call these helpers on Freehand's `transcript.json` on disk, because Freehand tracks
edits to `transcript.json` by content hash and treats external rewrites as model edits.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

_PROXY_SEGMENT_RE = re.compile(
    r"(/proxy/)(?!\[REDACTED\](?:$|[/\s\"'`<>?#)\]},;]))([^/\s\"'`<>?#)\]},;]+)"
)


def scrub_tokens(text: str, tokens: Iterable[str] = ()) -> str:
    """Redact `/proxy/<token>/` URL segments and any explicit token strings in *text*."""
    if not text:
        return text
    cleaned = _PROXY_SEGMENT_RE.sub(r"\1[REDACTED]", text)
    # Sort longest-first so shorter tokens cannot partially mangle longer ones.
    for tok in sorted({t for t in tokens if t}, key=len, reverse=True):
        cleaned = cleaned.replace(tok, "[REDACTED]")
    return cleaned


class TokenScrubber:
    """Stateful scrubber holding active per-agent and session secrets for log/SSE redaction."""

    def __init__(self, tokens: Iterable[str] = ()) -> None:
        self._tokens: set[str] = {t for t in tokens if t}

    def add(self, token: str) -> None:
        if token:
            self._tokens.add(token)

    def scrub(self, text: str) -> str:
        return scrub_tokens(text, self._tokens)
