"""OpenAI Responses API: converting requests and replies to and from the Chat Completions shapes.

The rest of the app keeps its messages, tools and usage in Chat Completions form;
only ``llm.py`` calls these, when the connection's API type is "responses".
"""

from __future__ import annotations

import json
from typing import Any

from .models import Settings

# "Disable thinking" asks for the lowest reasoning effort. Models differ in which they accept.
LOW_EFFORTS = ("none", "minimal", "low")
# The API refuses a smaller max_output_tokens.
MIN_OUTPUT_TOKENS = 16
# Settings some models refuse (reasoning models take no temperature / top_p); dropped when that happens.
OPTIONAL_PARAMS = ("temperature", "top_p", "reasoning")


def build_payload(settings: Settings, model: str, messages: list[dict[str, Any]], stream: bool,
                  tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    instructions, items = to_input(messages)
    p: dict[str, Any] = {
        "model": model or settings.default_model,
        "input": items,
        "stream": stream,
        "store": False,  # chats are kept locally, and each request carries the whole conversation
        "temperature": settings.temperature,
        "top_p": settings.top_p,
        "max_output_tokens": max(MIN_OUTPUT_TOKENS, settings.max_tokens),
    }
    if instructions:
        p["instructions"] = instructions
    if tools:
        p["tools"] = to_tools(tools)
    if settings.disable_thinking:
        p["reasoning"] = {"effort": LOW_EFFORTS[0]}
    return p


def to_input(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """``(instructions, input items)`` from Chat Completions messages."""
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for m in messages:
        role, content = m["role"], m.get("content")
        if role == "system":
            instructions.append(content or "")
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": content or ""})
        else:
            if content:  # an assistant turn may hold only tool calls
                items.append({"role": role, "content": _content(role, content)})
            for tc in m.get("tool_calls") or []:
                fn = tc["function"]
                items.append({"type": "function_call", "call_id": tc["id"], "name": fn["name"],
                              "arguments": fn["arguments"]})
    return "\n\n".join(t for t in instructions if t), items


def _content(role: str, content: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    out: list[dict[str, Any]] = []
    for part in content:
        if part["type"] == "image_url":
            out.append({"type": "input_image", "image_url": part["image_url"]["url"]})
        else:
            out.append({"type": "output_text" if role == "assistant" else "input_text", "text": part["text"]})
    return out


def to_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # strict must be off explicitly: this API turns it on by default, and MCP schemas rarely qualify.
    return [{"type": "function", **t["function"], "strict": False} for t in tools]


def adjust(payload: dict[str, Any], body: str) -> dict[str, Any] | None:
    """The payload without the optional setting that error ``body`` complains about; None if it's something else."""
    try:
        err = json.loads(body).get("error")
    except (ValueError, AttributeError):
        err = None
    err = err if isinstance(err, dict) else {}
    named = str(err.get("param") or "").split(".")[0]
    text = str(err.get("message") or body)
    for key in OPTIONAL_PARAMS:
        if key not in payload or (named != key if named else key not in text):
            continue
        if key == "reasoning" and err.get("code") != "unsupported_parameter":
            tried = LOW_EFFORTS.index(payload[key]["effort"])
            if tried + 1 < len(LOW_EFFORTS):
                return {**payload, key: {"effort": LOW_EFFORTS[tried + 1]}}
        return {k: v for k, v in payload.items() if k != key}
    return None


def usage(response: dict[str, Any]) -> dict[str, Any] | None:
    u = response.get("usage")
    if not isinstance(u, dict):
        return None
    return {"prompt_tokens": u.get("input_tokens"), "completion_tokens": u.get("output_tokens")}


def output_text(response: dict[str, Any]) -> str:
    return "".join(part.get("text") or "" for item in response.get("output") or [] if item.get("type") == "message"
                   for part in item.get("content") or [] if part.get("type") == "output_text")


def tool_call(item: dict[str, Any]) -> dict[str, str] | None:
    if item.get("type") != "function_call" or not item.get("name"):
        return None
    return {"id": item.get("call_id") or "", "name": item["name"], "arguments": item.get("arguments") or ""}
