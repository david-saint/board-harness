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

_GEMINI_BLOCKED_TYPE_PREFIXES = (
    "web_search",
    "web_fetch",
    "google_search",
    "url_context",
    "mcp_toolset",
)

_OPENROUTER_BLOCKED_TYPE_PREFIXES = (
    "openrouter:web_search",
    "openrouter:web_fetch",
    "web_search",
    "web_fetch",
    "mcp_toolset",
)

_URL_FETCH_BLOCK_TYPES = frozenset(
    {
        "image_url",
        "input_image",
        "video_url",
        "audio_url",
        "file_url",
        "document_url",
        "input_file",
    }
)

_URL_FIELD_NAMES = (
    "image_url",
    "video_url",
    "audio_url",
    "file_url",
    "document_url",
    "url",
    "file_data",
    "file_uri",
    "fileUri",
)

_STRIPPED_URL_PLACEHOLDER = "[Remote URL content stripped in closed network mode]"


def _is_remote_uri(value: Any) -> bool:
    """Return True for external/remote URIs while allowing inline `data:` URIs."""
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    lower = cleaned.lower()
    if lower.startswith("data:"):
        return False
    if lower.startswith(("http://", "https://", "ftp://", "ftps://", "gs://", "s3://", "//")):
        return True
    return "://" in lower


def _contains_remote_uri(value: Any) -> bool:
    if _is_remote_uri(value):
        return True
    if isinstance(value, dict):
        for key in ("url", "file_url", "document_url", "image_url", "file_data", "file_uri", "fileUri"):
            if _is_remote_uri(value.get(key)):
                return True
    return False


def _placeholder_block(*, native_gemini: bool) -> dict[str, Any]:
    if native_gemini:
        return {"text": _STRIPPED_URL_PLACEHOLDER}
    return {"type": "text", "text": _STRIPPED_URL_PLACEHOLDER}


def _is_remote_content_block(block: dict[str, Any]) -> bool:
    # 1. Anthropic `source: {"type": "url", "url": "..."}` (image / document / etc.)
    source = block.get("source")
    if isinstance(source, dict):
        src_type = source.get("type")
        if isinstance(src_type, str) and src_type.lower() == "url":
            return True
        if _is_remote_uri(source.get("url")):
            return True

    # 2. Gemini native `file_data` / `fileData` parts referencing external/remote URIs
    for fd_key in ("file_data", "fileData"):
        fd = block.get(fd_key)
        if isinstance(fd, dict):
            uri = fd.get("file_uri") if "file_uri" in fd else fd.get("fileUri")
            if isinstance(uri, str) and uri.strip() and not uri.strip().lower().startswith("data:"):
                return True

    # 3. OpenAI / OpenRouter / Gemini OpenAI-compat URL-sourced media/document blocks
    block_type = block.get("type")
    if isinstance(block_type, str):
        lower_type = block_type.lower()
        if lower_type in _URL_FETCH_BLOCK_TYPES:
            for field in _URL_FIELD_NAMES:
                if field in block and _contains_remote_uri(block.get(field)):
                    return True
        elif lower_type == "file":
            file_obj = block.get("file")
            if _contains_remote_uri(file_obj) or _contains_remote_uri(block):
                return True

    # 4. Defence in depth: any content block carrying an explicit remote `image_url`/`file_url`/etc.
    for field in ("image_url", "file_url", "document_url", "video_url", "audio_url"):
        if field in block and _contains_remote_uri(block.get(field)):
            return True

    return False


def _sanitize_content_list(items: list[Any], *, native_gemini: bool = False) -> list[Any]:
    cleaned: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            cleaned.append(item)
            continue
        if _is_remote_content_block(item):
            cleaned.append(_placeholder_block(native_gemini=native_gemini))
            continue
        # Recurse into nested content containers (e.g., Anthropic `tool_result.content`,
        # `document.source.content`, or nested `parts`).
        if isinstance(item.get("content"), list):
            item["content"] = _sanitize_content_list(item["content"], native_gemini=native_gemini)
        source = item.get("source")
        if isinstance(source, dict) and isinstance(source.get("content"), list):
            source["content"] = _sanitize_content_list(source["content"], native_gemini=native_gemini)
        if isinstance(item.get("parts"), list):
            item["parts"] = _sanitize_content_list(item["parts"], native_gemini=True)
        cleaned.append(item)
    return cleaned


def _sanitize_messages_and_contents(result: dict[str, Any]) -> None:
    """Neutralize URL-sourced documents, images, and files across all message/content lists."""
    for key in ("messages", "system", "input"):
        val = result.get(key)
        if isinstance(val, list):
            result[key] = _sanitize_content_list(val, native_gemini=False)
        elif isinstance(val, dict) and isinstance(val.get("content"), list):
            val["content"] = _sanitize_content_list(val["content"], native_gemini=False)

    for key in ("contents", "system_instruction", "systemInstruction"):
        val = result.get(key)
        if isinstance(val, list):
            result[key] = _sanitize_content_list(val, native_gemini=True)
        elif isinstance(val, dict) and isinstance(val.get("parts"), list):
            val["parts"] = _sanitize_content_list(val["parts"], native_gemini=True)


def _pop_case_insensitive(mapping: dict[str, Any], names: frozenset[str]) -> bool:
    removed = False
    for key in list(mapping):
        if isinstance(key, str) and key.lower() in names:
            mapping.pop(key, None)
            removed = True
    return removed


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
    _pop_case_insensitive(result, frozenset({"mcp_servers", "web_search_options"}))
    _sanitize_messages_and_contents(result)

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

    extra_body = result.get("extra_body")
    if isinstance(extra_body, dict):
        _strip_anthropic(extra_body)
        if not extra_body:
            result.pop("extra_body", None)

    return result


def _is_blocked_anthropic_tool(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    tool_type = tool.get("type")
    if isinstance(tool_type, str) and tool_type.lower().startswith(_ANTHROPIC_BLOCKED_TYPE_PREFIXES):
        return True
    tool_name = tool.get("name")
    return isinstance(tool_name, str) and tool_name.lower() in _ANTHROPIC_BLOCKED_NAMES


def _strip_gemini_container(container: dict[str, Any]) -> None:
    _pop_case_insensitive(
        container,
        _GEMINI_BLOCKED_KEYS | frozenset({"web_search_options", "websearchoptions", "web_search", "web_fetch"}),
    )

    stripped_names: set[str] = set()
    tools = container.get("tools")
    if isinstance(tools, list):
        kept: list[Any] = []
        for tool in tools:
            cleaned = _clean_gemini_tool(tool, stripped_names)
            if cleaned is not None:
                kept.append(cleaned)
        if kept:
            container["tools"] = kept
        else:
            container.pop("tools", None)
            container.pop("tool_choice", None)

    tool_choice = container.get("tool_choice")
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        fn = tool_choice.get("function")
        if isinstance(fn, dict):
            forced_name = fn.get("name")
            if isinstance(forced_name, str) and (
                forced_name.lower() in stripped_names or forced_name.lower() in _GEMINI_BLOCKED_KEYS
            ):
                container.pop("tool_choice", None)

    # Clean nested provider extension containers (`extra_body`, `google`, `generation_config`, etc.).
    for nested_key in ("extra_body", "google", "generation_config", "generationConfig"):
        nested = container.get(nested_key)
        if isinstance(nested, dict):
            _strip_gemini_container(nested)
            if not nested:
                container.pop(nested_key, None)


def _strip_gemini(result: dict[str, Any]) -> dict[str, Any]:
    _strip_gemini_container(result)
    _sanitize_messages_and_contents(result)
    return result


def _clean_gemini_tool(tool: Any, stripped_names: set[str]) -> Any | None:
    if not isinstance(tool, dict):
        return tool

    tool_type = tool.get("type")
    if isinstance(tool_type, str):
        lower_type = tool_type.lower()
        if lower_type in _GEMINI_BLOCKED_KEYS or lower_type.startswith(_GEMINI_BLOCKED_TYPE_PREFIXES):
            stripped_names.add(lower_type)
            return None

    fn = tool.get("function")
    if isinstance(fn, dict):
        fn_name = fn.get("name")
        if isinstance(fn_name, str) and (
            fn_name.lower() in _GEMINI_BLOCKED_KEYS or fn_name.lower() in _ANTHROPIC_BLOCKED_NAMES
        ):
            stripped_names.add(fn_name.lower())
            return None

    # Strip native/REST search & url_context keys (snake_case & camelCase); preserve mixed entries
    # that still hold e.g. function_declarations, but drop entries left empty.
    removed_any = False
    cleaned: dict[str, Any] = {}
    for key, value in tool.items():
        if isinstance(key, str) and (
            key.lower() in _GEMINI_BLOCKED_KEYS or key.lower() in ("web_search", "web_fetch")
        ):
            removed_any = True
            stripped_names.add(key.lower())
            continue
        cleaned[key] = value

    if removed_any and not cleaned:
        return None
    return cleaned


def _strip_openrouter_container(container: dict[str, Any]) -> None:
    model = container.get("model")
    if isinstance(model, str):
        while model.lower().endswith(":online"):
            model = model[: -len(":online")]
        container["model"] = model

    plugins = container.get("plugins")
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
            container["plugins"] = kept_plugins
        else:
            container.pop("plugins", None)

    _pop_case_insensitive(
        container,
        frozenset({"web_search_options", "websearchoptions", "mcp_servers"}) | _GEMINI_BLOCKED_KEYS,
    )

    stripped_names: set[str] = set()
    tools = container.get("tools")
    if isinstance(tools, list):
        kept_tools: list[Any] = []
        for tool in tools:
            if _is_blocked_openrouter_tool(tool):
                if isinstance(tool, dict):
                    fn = tool.get("function")
                    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                        stripped_names.add(fn["name"].lower())
                continue
            cleaned = _clean_gemini_tool(tool, stripped_names)
            if cleaned is not None:
                kept_tools.append(cleaned)
        if kept_tools:
            container["tools"] = kept_tools
        else:
            container.pop("tools", None)
            container.pop("tool_choice", None)

    tool_choice = container.get("tool_choice")
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        fn = tool_choice.get("function")
        if isinstance(fn, dict):
            forced_name = fn.get("name")
            if isinstance(forced_name, str) and forced_name.lower() in stripped_names:
                container.pop("tool_choice", None)

    for nested_key in ("extra_body", "provider", "google"):
        nested = container.get(nested_key)
        if isinstance(nested, dict):
            _strip_openrouter_container(nested)
            if not nested:
                container.pop(nested_key, None)


def _strip_openrouter(result: dict[str, Any]) -> dict[str, Any]:
    _strip_openrouter_container(result)
    _sanitize_messages_and_contents(result)
    return result


def _is_blocked_openrouter_tool(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    tool_type = tool.get("type")
    if isinstance(tool_type, str) and tool_type.lower().startswith(_OPENROUTER_BLOCKED_TYPE_PREFIXES):
        return True
    fn = tool.get("function")
    if isinstance(fn, dict):
        fn_name = fn.get("name")
        if isinstance(fn_name, str) and fn_name.lower() in (
            _ANTHROPIC_BLOCKED_NAMES | _GEMINI_BLOCKED_KEYS
        ):
            return True
    return False
