"""Cowork: plan -> review -> background work with workspace tools -> files and a final report."""

import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from cokcopilot import config, cowork, llm
from cokcopilot.docx_writer import write_docx


@pytest.fixture
def local(tmp_path, monkeypatch):
    for name, value in {
        "DATA_DIR": tmp_path,
        "CONFIG_FILE": tmp_path / "config.json",
        "CONVERSATIONS_DIR": tmp_path / "conversations",
        "KNOWLEDGE_DIR": tmp_path / "knowledge",
        "KNOWLEDGE_INDEX_FILE": tmp_path / "knowledge_index.json",
        "MEMORY_FILE": tmp_path / "memory.json",
        "SKILLS_DIR": tmp_path / "skills",
        "MCP_FILE": tmp_path / "mcp.json",
    }.items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "default_knowledge_folder", lambda: tmp_path / "kb")
    config.write_json(tmp_path / "config.json", {"base_url": "http://127.0.0.1:9/v1", "rag_enabled": False,
                                                 "memory_enabled": False, "mcp_enabled": False})
    monkeypatch.delenv("COKCOPILOT_MODE", raising=False)

    async def fake_stream(settings, model, messages, tools=None, allow_tools=True):
        system = messages[0]["content"]
        if "Reply with JSON only" in system:
            yield {"type": "text", "text": '```json\n{"title": "Notes summary", "steps": ["Read the notes", "Write the summary"]}\n```'}
        elif tools is None:
            yield {"type": "text", "text": "All done. **Files:** output/summary.docx"}
        elif not any(m["role"] == "tool" for m in messages):
            if "step 1" in messages[-1]["content"]:
                call = {"id": "c1", "name": "workspace__read_file", "arguments": json.dumps({"path": "inputs/notes.txt"})}
            else:
                call = {"id": "c2", "name": "workspace__write_file",
                        "arguments": json.dumps({"path": "output/summary.docx", "content": "# Summary\n\n- **one**\n\n| a | b |\n|---|---|\n| 1 | 2 |"})}
            yield {"type": "end", "tool_calls": [call]}
            return
        else:
            yield {"type": "text", "text": f"Step finished: {messages[-1]['content'][:40]}"}
            yield {"type": "end", "tool_calls": []}
            return
        yield {"type": "end", "tool_calls": []}

    monkeypatch.setattr(llm, "stream_completion", fake_stream)
    from cokcopilot.app import app

    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def wait_for(c, task_id, statuses, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        t = c.get(f"/api/cowork/tasks/{task_id}").json()
        if t["status"] in statuses and not t["working"]:
            return t
        time.sleep(0.05)
    raise AssertionError(f"task stuck in {t['status']}")


def test_cowork_plan_review_run(local):
    c = local
    r = c.post("/api/cowork/tasks", data={"goal": "Summarize my notes as a Word file"},
               files=[("files", ("notes.txt", b"apples and pears", "text/plain"))])
    assert r.status_code == 200, r.text
    tid = r.json()["id"]

    t = wait_for(c, tid, ["review"])
    assert t["title"] == "Notes summary"
    assert [s["title"] for s in t["steps"]] == ["Read the notes", "Write the summary"]
    assert t["files"][0]["path"] == "inputs/notes.txt"

    # Edit the plan, then approve it.
    r = c.put(f"/api/cowork/tasks/{tid}/plan", json={"steps": ["Read the notes", "Write the summary"]})
    assert r.status_code == 200
    assert c.post(f"/api/cowork/tasks/{tid}/start").status_code == 200

    t = wait_for(c, tid, ["done", "failed"])
    assert t["status"] == "done", t["error"]
    assert all(s["status"] == "done" for s in t["steps"])
    calls = [a["call"] for a in t["activity"] if a["kind"] == "tool"]
    assert [x["tool"] for x in calls] == ["read_file", "write_file"]
    assert "apples and pears" in calls[0]["result"]
    assert t["result"].startswith("All done")
    assert {f["path"] for f in t["files"]} == {"inputs/notes.txt", "output/summary.docx"}

    r = c.get(f"/api/cowork/tasks/{tid}/file", params={"path": "output/summary.docx"})
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert "attachment" in r.headers["content-disposition"]
    assert c.get(f"/api/cowork/tasks/{tid}/file", params={"path": "../task.json"}).status_code == 400

    assert c.get("/api/cowork/tasks").json()[0]["steps_done"] == 2
    assert c.delete(f"/api/cowork/tasks/{tid}").status_code == 200
    assert c.get(f"/api/cowork/tasks/{tid}").status_code == 404


def test_cowork_auto_start_and_followup(local):
    c = local
    tid = c.post("/api/cowork/tasks", data={"goal": "Do it", "auto_start": "true"}).json()["id"]
    t = wait_for(c, tid, ["done", "failed"])
    assert t["status"] == "done", t["error"]
    r = c.post(f"/api/cowork/tasks/{tid}/message", json={"text": "Also add a chart"})
    assert r.status_code == 200
    t = wait_for(c, tid, ["done", "failed"])
    assert t["status"] == "done"
    assert t["followups"] == ["Also add a chart"]
    assert len(t["steps"]) == 4


def test_workspace_paths_are_confined(tmp_path):
    store = cowork.CoworkStore(tmp_path)
    for bad in ("../x", "a/../../x", "C:/x", "", "a//b"):
        with pytest.raises(cowork.CoworkError):
            store.resolve("t1", bad)
    assert store.resolve("t1", "out/a.md").name == "a.md"


def test_parse_plan_fallbacks():
    assert cowork.parse_plan('{"title": "T", "steps": ["a", "b"]}') == ("T", ["a", "b"])
    assert cowork.parse_plan("1. first\n2. second") == ("", ["first", "second"])
    assert cowork.parse_plan("nothing") == ("", [])


def test_docx_writer(tmp_path):
    p = tmp_path / "a.docx"
    write_docx(p, "# Title\n\n## Part\n\nSome **bold** & <text>\n\n- a\n1. b\n\n```\ncode\n```\n\n| x | y |\n|--|--|\n| 1 | 2 |")
    with zipfile.ZipFile(p) as z:
        doc = z.read("word/document.xml").decode()
    assert "&amp; &lt;text&gt;" in doc and "<w:tbl>" in doc and "Heading2" in doc
