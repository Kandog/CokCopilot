"""OpenAI Responses API: request conversion, streaming, retries and background calls (fake HTTP)."""

import asyncio
import json

import httpx
import pytest

from cokcopilot import llm
from cokcopilot.models import Message, Settings

TOOLS = [{"type": "function", "function": {"name": "echo__add", "description": "Add", "parameters": {"type": "object"}}}]


@pytest.fixture
def api(monkeypatch):
    """Answers requests from ``replies`` in order; records (path, payload) in ``sent``."""

    class Api:
        replies: list[httpx.Response] = []
        sent: list[tuple[str, dict]] = []

    a = Api()
    a.replies, a.sent = [], []

    def handle(request: httpx.Request) -> httpx.Response:
        a.sent.append((request.url.path, json.loads(request.content)))
        return a.replies.pop(0)

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(llm, "_RESPONSES_ACCEPTED", {})
    return a


def settings(**kw):
    return Settings(api_type="responses", default_model="gpt-x", **kw)


def sse(*events):
    return httpx.Response(200, text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events))


def refuse(param, code="unsupported_parameter"):
    return httpx.Response(400, json={"error": {"message": f"Unsupported: '{param}'", "param": param, "code": code}})


def done(kind="completed", **extra):
    return {"type": f"response.{kind}", "response": {"usage": {"input_tokens": 7, "output_tokens": 3}, **extra}}


def run(s, messages, tools=None):
    async def go():
        return [e async for e in llm.stream_completion(s, "", messages, tools)]

    return asyncio.run(go())


HI = [{"role": "user", "content": "hi"}]


def test_streams_text_tool_calls_and_usage(api):
    api.replies = [sse(
        {"type": "response.output_text.delta", "delta": "Hel"},
        {"type": "response.output_text.delta", "delta": "lo"},
        {"type": "response.output_item.done", "item": {"type": "reasoning", "id": "rs_1"}},
        {"type": "response.output_item.done", "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1",
                                                       "name": "echo__add", "arguments": '{"a":1}'}},
        done())]
    events = run(settings(), HI, TOOLS)
    assert "".join(e["text"] for e in events if e["type"] == "text") == "Hello"
    assert events[-1] == {"type": "end", "tool_calls": [{"id": "call_1", "name": "echo__add", "arguments": '{"a":1}'}],
                          "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    path, sent = api.sent[0]
    assert path == "/v1/responses" and sent["store"] is False and sent["max_output_tokens"] == 4096
    assert sent["tools"] == [{"type": "function", "name": "echo__add", "description": "Add",
                              "parameters": {"type": "object"}, "strict": False}]


def test_converts_the_whole_conversation(api):
    api.replies = [sse(done())]
    messages = llm.build_messages(settings(), "Be brief.", [
        Message("user", "look", images=["data:image/png;base64,AA"], document_texts=["doc"]),
        Message("assistant", "seen"), Message("user", "add")])
    messages += [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "2"}]
    run(settings(), messages)
    sent = api.sent[0][1]
    assert sent["instructions"] == "Be brief."
    assert sent["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "look"},
                                     {"type": "input_image", "image_url": "data:image/png;base64,AA"},
                                     {"type": "input_text", "text": "[Document content]\ndoc"}]},
        {"role": "assistant", "content": "seen"},
        {"role": "user", "content": "add"},
        {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "2"}]


def test_drops_refused_settings_and_remembers(api):
    ok = {"type": "response.output_text.delta", "delta": "ok"}
    api.replies = [refuse("temperature"), refuse("top_p"), refuse("reasoning.effort", "unsupported_value"),
                   sse(ok, done()), sse(ok, done())]
    s = settings(disable_thinking=True)
    assert run(s, HI, TOOLS)[0]["text"] == "ok"
    last = api.sent[-1][1]
    assert "temperature" not in last and "top_p" not in last and last["reasoning"] == {"effort": "minimal"}
    assert "tools" in last  # a refused setting isn't mistaken for a model without tools
    run(s, HI)
    assert len(api.sent) == 5 and api.sent[-1][1]["reasoning"] == {"effort": "minimal"}
    assert "temperature" not in api.sent[-1][1]


def test_falls_back_without_tools(api):
    api.replies = [refuse("tools"), sse(done())]
    events = run(settings(), HI, TOOLS)
    assert events[0]["type"] == "notice" and "tools" not in api.sent[1][1]


def test_errors_and_cut_off_replies(api):
    api.replies = [sse(done("failed", error={"message": "server broke"}))]
    with pytest.raises(llm.LLMError, match="server broke"):
        run(settings(), HI)
    api.replies = [sse({"type": "error", "message": "rate limited"})]
    with pytest.raises(llm.LLMError, match="rate limited"):
        run(settings(), HI)
    api.replies = [httpx.Response(404, text="Not Found")]
    with pytest.raises(llm.LLMError, match="may not support the Responses API"):
        run(settings(), HI)
    api.replies = [sse(done("incomplete", incomplete_details={"reason": "max_output_tokens"}))]
    events = run(settings(), HI)
    assert "Max tokens" in events[0]["text"] and events[-1]["usage"]["prompt_tokens"] == 7


def test_background_completion(api):
    api.replies = [refuse("temperature"), httpx.Response(200, json={
        "output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": "[]"}]}],
        "usage": {"input_tokens": 5, "output_tokens": 2}})]
    used = []
    text = asyncio.run(llm.chat_complete(settings(), "", "sys", [Message("user", "x")], 0.0, 300, 5,
                                         on_usage=lambda *a: used.append(a[0])))
    assert text == "[]" and used == [{"prompt_tokens": 5, "completion_tokens": 2}]


def test_api_type_setting():
    assert Settings.from_dict({}).api_type == "chat_completions"  # config.json from before the setting
    assert Settings.from_dict({"api_type": "responses"}).api_type == "responses"
    assert Settings.from_dict({"api_type": "bogus"}).api_type == "chat_completions"
