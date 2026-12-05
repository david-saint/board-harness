"""Random neutral agent name pool, locked 1-to-1 to design/illustrations/*.svg (excluding folder.svg)."""
from __future__ import annotations

import random

RESERVED_AUTHORS: frozenset[str] = frozenset({"user", "all", "system"})

# Exact 49 commissioned illustration names in design/illustrations/ (sorted, lowercase, single-word,
# zero reserved-name collisions, zero prefix collisions).
AGENT_NAME_POOL: tuple[str, ...] = (
    "acorn",
    "almond",
    "anvil",
    "basalt",
    "beetle",
    "birch",
    "cedar",
    "chalk",
    "chisel",
    "clover",
    "comet",
    "compass",
    "coral",
    "ember",
    "fern",
    "fig",
    "finch",
    "flint",
    "hare",
    "heron",
    "ibex",
    "kelp",
    "kestrel",
    "kettle",
    "kiln",
    "lantern",
    "limpet",
    "loom",
    "moth",
    "newt",
    "oak",
    "otter",
    "owl",
    "puffin",
    "quartz",
    "quill",
    "quince",
    "scallop",
    "sextant",
    "slate",
    "spindle",
    "stoat",
    "tern",
    "thistle",
    "trowel",
    "vole",
    "walnut",
    "wren",
    "yew",
)

_POOL_SET: frozenset[str] = frozenset(AGENT_NAME_POOL)


def is_valid_agent_name(name: str) -> bool:
    """Return True if *name* is an allowed non-reserved lowercase agent name from the pool."""
    return name in _POOL_SET and name not in RESERVED_AUTHORS


def draw_agent_names(count: int, rng: random.Random | None = None) -> list[str]:
    """Draw *count* unique random agent names from the neutral pool (requires count >= 2)."""
    if count < 2:
        raise ValueError("A session requires at least 2 agents.")
    if count > len(AGENT_NAME_POOL):
        raise ValueError(f"Requested {count} agents, but name pool only has {len(AGENT_NAME_POOL)} names.")
    picker = rng if rng is not None else random.SystemRandom()
    return picker.sample(list(AGENT_NAME_POOL), count)
