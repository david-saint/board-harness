"""Agent system prompt builder patched from Microsoft Freehand's packaged prompt."""
from __future__ import annotations

import importlib.resources
import json
from pathlib import Path

from board_harness.core.names import RESERVED_AUTHORS

REPO_ROOT = Path(__file__).resolve().parents[3]
PIN_PATH = REPO_ROOT / "contracts" / "freehand_pin.json"

DEFAULT_EXPECTED_CLOSING_SENTENCE = (
    "When the task is done, reply without calling a tool: that reply ends the task, "
    "so say what was produced and where."
)
DEFAULT_REPLACEMENT_CLOSING_SENTENCE = "A reply without a tool call ends your turn."

# Verbatim descriptive paragraph from SPEC.md ("What agents are told" -> "The added paragraph").
ADDED_PARAGRAPH_TEMPLATE = """\
You are one of several agents working with a person on the same problem.
On the message board your name is {name}. The other agents are {others}.
The person is `user`.

The board is shared by all of you, and post 1 is the problem. `board read`
prints the posts you have not read; `board read 1` or `board read 1-5`
prints earlier posts by number. `board post` adds a post from its argument
or standard input (`board post <<'EOF'`). Write @name to address someone,
@all for everyone, or @user for the person; a post you write wakes idle
agents only when it mentions them. Only board posts are seen by the other agents; the
reply that ends your turn goes to `user` only, and ending a turn without
posting is allowed.

Files in /shared are shared with all of you. The status line also shows
how many board posts you have not read, who wrote them, how many mention
you, and which shared files others have changed since your last status line.
When your turn ends you are idle until a post mentions you, `user` posts
on the board, or `user` messages you directly."""


def _load_pin_sentences() -> tuple[str, str]:
    if PIN_PATH.is_file():
        data = json.loads(PIN_PATH.read_text(encoding="utf-8"))
        expected = str(data["expected_closing_sentence"])
        replacement = str(data["replacement_closing_sentence"])
        return expected, replacement
    return DEFAULT_EXPECTED_CLOSING_SENTENCE, DEFAULT_REPLACEMENT_CLOSING_SENTENCE


def _validate_roster(agent_name: str, other_names: list[str]) -> None:
    if not agent_name or not agent_name.strip():
        raise ValueError("agent_name must be a non-empty string.")
    if agent_name.lower() in RESERVED_AUTHORS:
        raise ValueError(f"Reserved author name {agent_name!r} cannot be used as an agent name.")
    if not other_names:
        raise ValueError("other_names must contain at least one peer agent name.")
    seen: set[str] = set()
    for peer in other_names:
        if not peer or not peer.strip():
            raise ValueError("Peer agent names must be non-empty strings.")
        if peer.lower() in RESERVED_AUTHORS:
            raise ValueError(f"Reserved author name {peer!r} cannot be used in other_names.")
        if peer == agent_name:
            raise ValueError(f"agent_name {agent_name!r} must not appear in other_names.")
        if peer in seen:
            raise ValueError(f"Duplicate peer name {peer!r} in other_names.")
        seen.add(peer)


def load_freehand_base_prompt() -> str:
    """Read Microsoft Freehand's packaged `prompt.md` verbatim."""
    return importlib.resources.files("freehand").joinpath("prompt.md").read_text(encoding="utf-8")


def build_agent_prompt(
    agent_name: str,
    other_names: list[str],
    base_prompt: str | None = None,
) -> str:
    """Patch Freehand's closing sentence and append the descriptive board paragraph.

    Raises:
        ValueError: If *agent_name* or *other_names* is invalid or uses reserved names.
        RuntimeError: If Freehand's expected closing sentence is not present verbatim.
    """
    _validate_roster(agent_name, other_names)
    expected, replacement = _load_pin_sentences()
    source = load_freehand_base_prompt() if base_prompt is None else base_prompt

    occurrences = source.count(expected)
    if occurrences != 1:
        raise RuntimeError(
            f"Expected Freehand closing sentence to appear exactly once in base prompt "
            f"(found {occurrences}). Upstream Freehand prompt may have drifted."
        )

    patched = source.replace(expected, replacement, 1)
    paragraph = (
        ADDED_PARAGRAPH_TEMPLATE.replace("{name}", agent_name).replace(
            "{others}", ", ".join(other_names)
        )
    )
    return f"{patched.rstrip()}\n\n{paragraph.rstrip()}\n"
