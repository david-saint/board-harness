"""Status-line formatting helpers appended to Freehand's native status line."""
from __future__ import annotations


def _single_line(text: str) -> str:
    return " ".join(text.splitlines()).strip()


def format_board_segment(unread_count: int, authors: list[str], mentions_you: int) -> str:
    """Format the board unread summary segment for an agent's status line.

    Examples:
        - ``"board: 0 unread"``
        - ``"board: 2 unread (heron, user), 1 mentions you"``
        - ``"board: 2 unread (heron, cedar)"``
    """
    if unread_count <= 0:
        return "board: 0 unread"

    segment = f"board: {unread_count} unread"
    clean_authors = [_single_line(str(author)) for author in authors if str(author).strip()]
    if clean_authors:
        segment += f" ({', '.join(clean_authors)})"
    if mentions_you > 0:
        segment += f", {mentions_you} mentions you"
    return segment


def combine_status_line(base_line: str, board_segment: str, shared_segment: str) -> str:
    """Combine Freehand's status line with the board segment and optional shared-file segment."""
    parts = [base_line]
    if board_segment:
        parts.append(board_segment)
    if shared_segment:
        parts.append(shared_segment)
    return " | ".join(parts)
