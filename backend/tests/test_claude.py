"""Anthropic Messages API: request conversion, streaming, tool rounds and errors (fake HTTP under the real SDK)."""

import asyncio
import json
import subprocess
import sys

import anthropic
import httpx2
import pytest

from cokcopilot import claude, llm
from cokcopilot.knowledge import METHOD_API, METHOD_LOCAL, KnowledgeBase
from cokcopilot.models import Message, Settings

TOOLS = [{"type": "function", "function": {"name": "echo__add", "description": "Add", "parameters": {"type": "object"}}}]
HI = [{"role": "user", "content": "hi"}]


@pytest.fixture
def api(monkeypatch):
    """Answers requests from ``replies`` in order; records requests in ``sent``."""

    class Api:
        def __init__(self):
            self.replies, self.sent, self.requests = [], [], []

    a = Api()

    def handle(request):
        a.requests.append(request)
        a.sent.append(json.loads(request.content) if request.content else None)
        return a.replies.pop(0)

    def fake_client(**kw):
        return anthropic.AsyncAnthropic(
            http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handle)), **kw)

    monkeypatch.setattr(claude, "AsyncAnthropic", fake_client)
    monkeypatch.setattr(claude, "_NO_THINKING_LEVEL", {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-the-environment")
    return a


def settings(**kw):
    return Settings(**{"api_type": "anthropic", "base_url": "https://api.anthropic.com", "api_key": "sk-test",
                       "default_model": "claude-opus-5-6", **kw})


def sse(blocks, stop="end_turn", **delta):
    """A streamed reply made of (content block, its deltas)."""
    events = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 1, "cache_read_input_tokens": 100,
                  "cache_creation_input_tokens": 20}}}]
    for i, (block, deltas) in enumerate(blocks):
        events.append({"type": "content_block_start", "index": i, "content_block": block})
        events += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        events.append({"type": "content_block_stop", "index": i})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None, **delta},
                   "usage": {"output_tokens": 9}})
    events.append({"type": "message_stop"})
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events))


def text(*chunks):
    return {"type": "text", "text": ""}, [{"type": "text_delta", "text": c} for c in chunks]


def tool(json_text='{"a": 1}'):
    return ({"type": "tool_use", "id": "toolu_1", "name": "echo__add", "input": {}},
            [{"type": "input_json_delta", "partial_json": json_text}])


THINKING = ({"type": "thinking", "thinking": "", "signature": ""}, [{"type": "signature_delta", "signature": "sig"}])


def refuse(message, status=400, kind="invalid_request_error"):
    return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": message}})


def run(s, messages, tools=None, **kw):
    async def go():
        return [e async for e in llm.stream_completion(s, "", messages, tools, **kw)]

    return asyncio.run(go())


def test_streams_text_and_counts_cached_tokens(api):
    api.replies = [sse([text("Hel", "lo")])]
    events = run(settings(base_url="https://api.anthropic.com/v1/"), HI)
    assert [e["text"] for e in events[:-1]] == ["Hel", "lo"]
    assert events[-1] == {"type": "end", "tool_calls": [], "usage": {"prompt_tokens": 125, "completion_tokens": 9}}
    r = api.requests[0]
    assert str(r.url) == "https://api.anthropic.com/v1/messages"
    assert r.headers["authorization"] == "Bearer sk-test"
    assert not {"temperature", "top_p", "thinking", "tools"} & set(api.sent[0])


def test_environment_credentials_are_never_used(api):
    api.replies = [sse([text("ok")])]
    run(settings(api_key=""), HI)
    assert api.requests[0].headers["authorization"] == "Bearer not-set"


def test_sdk_loads_only_when_needed():
    # It takes seconds to import, so other providers shouldn't pay for it at startup.
    code = "import sys, cokcopilot.app; sys.exit('anthropic' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], timeout=60).returncode == 0


def test_converts_the_conversation(api):
    api.replies = [sse([text("ok")])]
    messages = llm.build_messages(settings(), "Be brief.", [
        Message("user", "look", images=["data:image/png;base64,AA"], document_texts=["doc"]),
        Message("assistant", ""),  # a reply that was only tool calls
        Message("user", "again")])
    run(settings(), messages)
    assert api.sent[0]["system"] == "Be brief."
    assert api.sent[0]["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}},
        {"type": "text", "text": "[Document content]\ndoc"},
        {"type": "text", "text": "again"}]}]


def test_tool_round_sends_thinking_back_unchanged(api):
    api.replies = [sse([THINKING, text("Adding."), tool()], "tool_use"), sse([text("1")])]
    end = run(settings(), HI, TOOLS)[-1]
    assert end["tool_calls"] == [{"id": "toolu_1", "name": "echo__add", "arguments": '{"a": 1}'}]
    assert api.sent[0]["tools"] == [{"name": "echo__add", "description": "Add", "input_schema": {"type": "object"}}]
    json.dumps(end)  # the reply loops put it in messages they serialize

    messages = HI + [
        {"role": "assistant", "content": "Adding.", "tool_calls": [], **end["extra"]},
        {"role": "tool", "tool_call_id": "toolu_1", "content": "1"},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "2"},
        {"role": "user", "content": "Summarize."}]
    run(settings(), messages, TOOLS, allow_tools=False)
    sent = api.sent[1]
    assert sent["tools"] == api.sent[0]["tools"] and sent["tool_choice"] == {"type": "none"}
    assert sent["messages"][1] == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "Adding."},
        {"type": "tool_use", "id": "toolu_1", "name": "echo__add", "input": {"a": 1}}]}
    assert [b["type"] for b in sent["messages"][2]["content"]] == ["tool_result", "tool_result", "text"]


def test_cut_off_or_refused_replies_run_no_tools(api):
    api.replies = [sse([tool('{"a": ')], "max_tokens"), sse([text("I")], "refusal")]
    events = run(settings(), HI, TOOLS)
    assert "Max tokens" in events[0]["text"] and events[-1]["tool_calls"] == []
    assert "declined" in run(settings(), HI)[1]["text"]


def test_disable_thinking_falls_back_and_remembers(api):
    api.replies = [refuse("thinking.type: disabled is not supported"), sse([text("ok")]), sse([text("ok")])]
    s = settings(disable_thinking=True)
    run(s, HI)
    run(s, HI)
    assert api.sent[0]["thinking"] == {"type": "disabled"}
    assert all(p["output_config"] == {"effort": "low"} and "thinking" not in p for p in api.sent[1:])


def test_errors_are_readable(api):
    api.replies = [refuse("invalid x-api-key", 401, "authentication_error"), refuse("model: nope", 404, "not_found_error")]
    with pytest.raises(llm.LLMError, match="refused the API key"):
        run(settings(), HI)
    with pytest.raises(llm.LLMError, match="HTTP 404(.|\n)*model: nope"):
        run(settings(), HI)


def test_background_completion_and_models(api):
    message = {"id": "m", "type": "message", "role": "assistant", "model": "x", "stop_reason": "end_turn",
               "stop_sequence": None, "content": [{"type": "text", "text": "[]"}],
               "usage": {"input_tokens": 5, "output_tokens": 2}}
    api.replies = [httpx2.Response(200, json=message),
                   httpx2.Response(200, json={"data": [{"type": "model", "id": "claude-b"}, {"type": "model", "id": "claude-a"}],
                                              "has_more": False, "first_id": None, "last_id": None})]
    used = []
    out = asyncio.run(llm.chat_complete(settings(), "", "sys", [Message("user", "x")], 0.0, 300, 5,
                                        on_usage=lambda *a: used.append(a[0])))
    assert out == "[]" and used == [{"prompt_tokens": 5, "completion_tokens": 2}]
    assert asyncio.run(llm.fetch_models(settings())) == ["claude-a", "claude-b"]


def test_knowledge_base_switches_to_local_vectors(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("The launch date for Project Falcon is March 3.", encoding="utf-8")

    async def fake_embed(s, texts):
        return None if s.api_type == "anthropic" else [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(llm, "embed_texts", fake_embed)

    async def go():
        kb = KnowledgeBase(tmp_path / "docs", tmp_path / "index.json", tmp_path / "chunks")
        await kb.sync(Settings())
        assert kb.embedding_method == METHOD_API
        hits = await kb.retrieve("When is the launch date for Project Falcon?", settings(), 5, 0.3)
        assert kb.embedding_method == METHOD_LOCAL and [h.rel_path for h in hits] == ["a.md"]

    asyncio.run(go())
