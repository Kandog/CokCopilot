"""Anthropic's Messages API (Claude), through the official SDK.

The rest of the app keeps its messages, tools and usage in Chat Completions form;
only ``llm.py`` calls this, when the connection's API type is "anthropic" (and loads it only then).
Temperature and top-p are never sent: the Messages API no longer accepts them.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import anthropic
from anthropic import AsyncAnthropic

from .llm import LLMError
from .models import Settings

# Message key holding Claude's own content blocks for a turn with tool calls. They go back
# unchanged with the tool results, so its thinking carries over between tool rounds.
RAW = "claude_content"
# "Disable thinking": models that can't turn it off get the lowest effort instead, and older ones neither.
NO_THINKING: tuple[dict[str, Any], ...] = (
    {"thinking": {"type": "disabled"}}, {"output_config": {"effort": "low"}}, {})
# (base URL, model) -> index into NO_THINKING that worked; reused this run.
_NO_THINKING_LEVEL: dict[tuple[str, str], int] = {}

STOP_NOTICES = {
    "max_tokens": "The reply reached the Max tokens limit in Settings, so it may be cut off.",
    "model_context_window_exceeded": "This chat has reached the model's context limit, so the reply may be cut off.",
    "refusal": "Claude declined to answer this request.",
}


def client(settings: Settings, timeout: float | None = None) -> AsyncAnthropic:
    base = settings.base_url.strip().rstrip("/").removesuffix("/v1")  # the SDK adds /v1 itself
    # Always pass a key, or the SDK would pick up whatever credentials the server's environment has.
    return AsyncAnthropic(api_key=settings.api_key or "not-set", base_url=base,
                          timeout=timeout or anthropic.Timeout(600, connect=10))


def build_request(settings: Settings, model: str, messages: list[dict[str, Any]],
                  tools: list[dict[str, Any]] | None = None, allow_tools: bool = True) -> dict[str, Any]:
    system, turns = to_messages(messages)
    req: dict[str, Any] = {"model": model or settings.default_model, "max_tokens": max(1, settings.max_tokens),
                           "messages": turns}
    if system:
        req["system"] = system
    if tools:
        req["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description") or "",
                         "input_schema": t["function"]["parameters"]} for t in tools]
        # Each tool round resends everything before it: let the API reuse that part.
        req["cache_control"] = {"type": "ephemeral"}
        if not allow_tools:
            # Earlier tool calls (and the thinking around them) are only valid with the same tool list.
            req["tool_choice"] = {"type": "none"}
    return req


def to_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """``(system, messages)``; neighbours with the same role are merged, so parallel tool results share a turn."""
    system: list[str] = []
    out: list[dict[str, Any]] = []
    for m in messages:
        role, content = m["role"], m.get("content")
        if role == "system":
            system.append(content or "")
            continue
        if role == "tool":
            role, blocks = "user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": content or ""}]
        elif m.get(RAW):
            blocks = list(m[RAW])
        else:
            parts = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
            blocks = [b for p in parts if (b := _block(p))]
            for tc in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                               "input": json.loads(tc["function"]["arguments"] or "{}")})
        if not blocks:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})
    return "\n\n".join(t for t in system if t), out


def _block(part: dict[str, Any]) -> dict[str, Any] | None:
    if part["type"] == "image_url":
        head, _, data = part["image_url"]["url"].partition(",")  # always a data: URL (llm._image_url)
        media_type = head.removeprefix("data:").split(";")[0]
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    return {"type": "text", "text": part["text"]} if part["text"].strip() else None  # the API refuses blank text


def no_thinking(settings: Settings, model: str) -> dict[str, Any]:
    if not settings.disable_thinking:
        return {}
    return NO_THINKING[_NO_THINKING_LEVEL.get((settings.base_url, model), 0)]


def lower_thinking(settings: Settings, model: str, error: anthropic.BadRequestError) -> bool:
    """After an error about the "Disable thinking" fields, move to the next option; False if it's something else."""
    level = _NO_THINKING_LEVEL.get((settings.base_url, model), 0)
    if not settings.disable_thinking or level + 1 >= len(NO_THINKING):
        return False
    text = message_of(error).lower()
    if not any(word in text for word in ("thinking", "effort", "output_config")):
        return False
    _NO_THINKING_LEVEL[(settings.base_url, model)] = level + 1
    return True


async def stream(settings: Settings, req: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    """The events ``llm.stream_completion`` describes. Raises ``anthropic.APIError``."""
    async with client(settings) as c:
        while True:
            try:
                async with c.messages.stream(**req, **no_thinking(settings, req["model"])) as s:
                    async for event in s:
                        if event.type == "text":
                            yield {"type": "text", "text": event.text}
                    msg = await s.get_final_message()
                break
            except anthropic.BadRequestError as e:  # refused before any output
                if not lower_thinking(settings, req["model"], e):
                    raise
    notice = STOP_NOTICES.get(msg.stop_reason or "")
    if notice:
        why = getattr(msg.stop_details, "explanation", None) if msg.stop_reason == "refusal" else None
        yield {"type": "notice", "text": f"{notice} {why}" if why else notice}
    calls: list[dict[str, str]] = []
    if msg.stop_reason == "tool_use":  # after any other stop a call may be incomplete, so it must not run
        calls = [{"id": b.id, "name": b.name, "arguments": json.dumps(b.input, ensure_ascii=False)}
                 for b in msg.content if b.type == "tool_use"]
    end: dict[str, Any] = {"type": "end", "tool_calls": calls, "usage": usage(msg)}
    if calls:
        end["extra"] = {RAW: [b.model_dump(mode="json", exclude_unset=True) for b in msg.content]}
    if msg.stop_reason == "max_tokens":
        end["cut_off"] = True
    yield end


async def complete(settings: Settings, req: dict[str, Any], timeout: float) -> tuple[str, dict[str, Any]]:
    """One non-streamed reply: its text and usage. Raises ``anthropic.APIError``."""
    async with client(settings, timeout) as c:
        while True:
            try:
                msg = await c.messages.create(**req, **no_thinking(settings, req["model"]))
                break
            except anthropic.BadRequestError as e:
                if not lower_thinking(settings, req["model"], e):
                    raise
    return "".join(b.text for b in msg.content if b.type == "text"), usage(msg)


async def models(settings: Settings) -> list[str]:
    async with client(settings, 10) as c:
        return [m.id async for m in c.models.list()]


def usage(msg: anthropic.types.Message) -> dict[str, Any]:
    u = msg.usage  # input_tokens leaves out what was read from or written to the cache
    return {"prompt_tokens": u.input_tokens + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0),
            "completion_tokens": u.output_tokens}


def message_of(e: anthropic.APIError) -> str:
    """The API's own explanation, without the JSON around it."""
    err = e.body.get("error") if isinstance(e.body, dict) else None
    return str((err.get("message") if isinstance(err, dict) else None) or e.message)


@contextmanager
def readable_errors(settings: Settings) -> Iterator[None]:
    try:
        yield
    except anthropic.APIError as e:
        raise LLMError(describe(e, settings)) from e


def describe(e: anthropic.APIError, settings: Settings) -> str:
    if isinstance(e, anthropic.APITimeoutError):
        return f"{settings.base_url} took too long to answer."
    if isinstance(e, anthropic.APIConnectionError):
        return f"Can't reach {settings.base_url}: {e.__cause__ or e.message}"
    if isinstance(e, anthropic.AuthenticationError):
        return f"Anthropic refused the API key. Check it in Settings.\n{message_of(e)}"
    if isinstance(e, anthropic.APIStatusError):
        return f"HTTP {e.status_code} from {settings.base_url}\n{message_of(e)}"
    return message_of(e)
