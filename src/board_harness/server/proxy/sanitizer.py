"""Closed-mode provider-side web/search/URL/MCP tool sanitizer.

Pure and mode-agnostic: ``ModelProxy`` calls ``strip_closed_mode_tools`` whenever
``session_meta.network_mode == "closed"`` so isolated agents cannot egress via a
provider's cloud-side search, fetch, or remote MCP features.
"""
from __future__ import annotations

import copy
from typing import Any

_VALID_ROUTES = frozenset({"anthropic", "gemini", "openrouter"})

_ANTHROPIC_BLOCKED_TYPE_PREFIXES = ("web_search", "web_fetch", "mcp_toolset")
_ANTHROPIC_BLOCKED_NAMES = frozenset({"web_search", "web_fetch"})

_GEMINI_BLOCKED_KEYS = frozenset(
    {
        "google_search",
        "googlesearch",
        "google_search_retrieval",
        "googlesearchretrieval",
        "url_context",
        "urlcontext",
    }
)

_OPENROUTER_BLOCKED_TYPE_PREFIXES = (
    "openrouter:web_search",
    "openrouter:web_fetch",
    "web_search",
    "web_fetch",
)


def strip_closed_mode_tools(provider_route: str, body: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-copied request body with provider-side network tools removed."""
    if provider_route not in _VALID_ROUTES:
        raise ValueError(f"Unknown provider route: {provider_route!r}")

    result = copy.deepcopy(body)
    if provider_route == "anthropic":
        return _strip_anthropic(result)
    if provider_route == "gemini":
        return _strip_gemini(result)
    return _strip_openrouter(result)


def _strip_anthropic(result: dict[str, Any]) -> dict[str, Any]:
    # Anthropic remote MCP servers let Anthropic's cloud reach external HTTP/SSE endpoints.
    result.pop("mcp_servers", None)

    stripped_names: set[str] = set()
    tools = result.get("tools")
    if isinstance(tools, list):
        kept: list[Any] = []
        for tool in tools:
            if _is_blocked_anthropic_tool(tool):
                if isinstance(tool, dict):
                    name = tool.get("name")
                    if isinstance(name, str) and name:
                        stripped_names.add(name.lower())
                continue
            kept.append(tool)
        if kept:
            result["tools"] = kept
        else:
            result.pop("tools", None)
            result.pop("tool_choice", None)

    tool_choice = result.get("tool_choice")
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "tool":
        forced_name = tool_choice.get("name")
        if isinstance(forced_name, str) and (
            forced_name.lower() in stripped_names or forced_name.lower() in _ANTHROPIC_BLOCKED_NAMES
        ):
            result.pop("tool_choice", None)

    return result


def _is_blocked_anthropic_tool(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    tool_type = tool.get("type")
    if isinstance(tool_type, str) and tool_type.lower().startswith(_ANTHROPIC_BLOCKED_TYPE_PREFIXES):
        return True
    tool_name = tool.get("name")
    return isinstance(tool_name, str) and tool_name.lower() in _ANTHROPIC_BLOCKED_NAMES


def _strip_gemini(result: dict[str, Any]) -> dict[str, Any]:
    stripped_names: set[str] = set()
    tools = result.get("tools")
    if isinstance(tools, list):
        kept: list[Any] = []
        for tool in tools:
            cleaned = _clean_gemini_tool(tool, stripped_names)
            if cleaned is not None:
                kept.append(cleaned)
        if kept:
            result["tools"] = kept
        else:
            result.pop("tools", None)
            result.pop("tool_choice", None)

    tool_choice = result.get("tool_choice")
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        fn = tool_choice.get("function")
        if isinstance(fn, dict):
            forced_name = fn.get("name")
            if isinstance(forced_name, str) and (
                forced_name.lower() in stripped_names or forced_name.lower() in _GEMINI_BLOCKED_KEYS
            ):
                result.pop("tool_choice", None)

    return result


def _clean_gemini_tool(tool: Any, stripped_names: set[str]) -> Any | None:
    if not isinstance(tool, dict):
        return tool

    tool_type = tool.get("type")
    if isinstance(tool_type, str) and tool_type.lower() in _GEMINI_BLOCKED_KEYS:
        stripped_names.add(tool_type.lower())
        return None

    fn = tool.get("function")
    if isinstance(fn, dict):
        fn_name = fn.get("name")
        if isinstance(fn_name, str) and fn_name.lower() in _GEMINI_BLOCKED_KEYS:
            stripped_names.add(fn_name.lower())
            return None

    # Strip native/REST search & url_context keys (snake_case & camelCase); preserve mixed entries
    # that still hold e.g. function_declarations, but drop entries left empty.
    removed_any = False
    cleaned: dict[str, Any] = {}
    for key, value in tool.items():
        if isinstance(key, str) and key.lower() in _GEMINI_BLOCKED_KEYS:
            removed_any = True
            stripped_names.add(key.lower())
            continue
        cleaned[key] = value

    if removed_any and not cleaned:
        return None
    return cleaned


def _strip_openrouter(result: dict[str, Any]) -> dict[str, Any]:
    model = result.get("model")
    if isinstance(model, str):
        while model.lower().endswith(":online"):
            model = model[: -len(":online")]
        result["model"] = model

    plugins = result.get("plugins")
    if isinstance(plugins, list):
        kept_plugins = [
            item
            for item in plugins
            if not (
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and item["id"].lower() == "web"
            )
        ]
        if kept_plugins:
            result["plugins"] = kept_plugins
        else:
            result.pop("plugins", None)

    result.pop("web_search_options", None)

    tools = result.get("tools")
    if isinstance(tools, list):
        kept_tools = [tool for tool in tools if not _is_blocked_openrouter_tool(tool)]
        if kept_tools:
            result["tools"] = kept_tools
        else:
            result.pop("tools", None)
            result.pop("tool_choice", None)

    return result


def _is_blocked_openrouter_tool(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    tool_type = tool.get("type")
    return isinstance(tool_type, str) and tool_type.lower().startswith(_OPENROUTER_BLOCKED_TYPE_PREFIXES)
