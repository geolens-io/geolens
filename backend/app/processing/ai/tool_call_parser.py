"""Parse XML-like tool calls from LLM text output.

Some OpenAI-compatible providers (Ollama, LM Studio, vLLM) emit tool calls
as XML-like text instead of using the structured function-calling API.
This module detects and parses those patterns so they can be executed
through the existing tool pipeline.

Known formats:
  - Qwen:   <tool_call><function=name>...</function></tool_call>
  - Llama:  <|tool_call|><function=name>...</function><|/tool_call|>
  - Others: <tool-call>...<function=name>...</function></tool-call>
"""

import re

_FUNCTION_RE = re.compile(r"<function=(\w+)>(.*?)</function>", re.DOTALL)
_PARAMETER_RE = re.compile(r"<parameter=(\w+)>(.*?)</parameter>", re.DOTALL)


def _wrapper_tags(slash: str) -> tuple[str, ...]:
    return tuple(
        f"<{left}{slash}tool{separator}call{right}>"
        for left in ("", "|")
        for separator in ("_", "-")
        for right in ("", "|")
    )


_OPEN_WRAPPERS = _wrapper_tags("")
_TOOL_CALL_WRAPPER_RE = re.compile(
    "|".join(map(re.escape, _OPEN_WRAPPERS + _wrapper_tags("/"))), re.IGNORECASE
)


def strip_clipped_tool_marker(text: str) -> str:
    """Drop a token-limited opening tag while preserving ordinary comparisons."""
    prefix, bracket, tail = text.rpartition("<")
    suffix = bracket + tail.lower()
    if bracket and any(
        marker.startswith(suffix) for marker in ("<function=", *_OPEN_WRAPPERS)
    ):
        return prefix.rstrip()
    return text


def _coerce_value(value: str) -> int | float | bool | str:
    """Coerce a string value to int, float, bool, or leave as str."""
    v = value.strip()

    if v.lower() == "true":
        return True
    if v.lower() == "false":
        return False

    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    return v


def _outside_wrappers(text: str) -> str:
    """Omit entire tool wrappers, even when the closing tag never arrived."""
    parts = []
    depth = start = 0
    for tag in _TOOL_CALL_WRAPPER_RE.finditer(text):
        if not depth:
            parts.append(text[start : tag.start()])
        if "/" in tag.group():
            depth = max(0, depth - 1)
        else:
            depth += 1
        start = tag.end()
    if not depth:
        parts.append(text[start:])
    return "".join(parts)


def parse_xml_tool_calls(
    text: str, *, hide_wrapped_content: bool = False
) -> tuple[list[tuple[str, dict]], str]:
    """Parse XML-like tool calls from LLM text output.

    Returns (tool_calls, cleaned_text) where:
    - tool_calls: list of (tool_name, tool_input_dict) tuples
    - cleaned_text: original text with XML tool blocks removed, trimmed
    """
    if "<" not in text:
        return [], text.strip()

    tool_calls: list[tuple[str, dict]] = []

    for fn_match in _FUNCTION_RE.finditer(text):
        fn_name = fn_match.group(1)
        fn_body = fn_match.group(2)

        params: dict = {}
        for param_match in _PARAMETER_RE.finditer(fn_body):
            param_name = param_match.group(1)
            param_value = param_match.group(2)
            params[param_name] = _coerce_value(param_value)

        tool_calls.append((fn_name, params))

    # Literal wrapper tags in an argument must not change the visibility
    # of adjacent prose or other tool payloads.
    visible = _FUNCTION_RE.sub("", text)
    if hide_wrapped_content:
        visible = _outside_wrappers(visible)
    else:
        visible = _TOOL_CALL_WRAPPER_RE.sub("", visible)
    return tool_calls, visible.strip()
