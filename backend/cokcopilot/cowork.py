"""Cowork: hand the assistant a multi-step task and let it work on it in the background.

You describe the outcome you want (and attach any input files). Cowork:

1. **Plans** the work as a short checklist of steps, which you can review and edit;
2. **Works** through the steps one by one in the background, using MCP tools (with your
   approval, like chat) and its own private **workspace** of files;
3. **Delivers** files (Markdown, Word, CSV, HTML, ...) and a final report.

You can leave and come back: a task keeps running on the server, its progress is saved, and
the UI just polls it. Follow-up instructions add more steps to a finished task.

Each task lives in ``<cowork dir>/<task id>/``: ``task.json`` plus ``files/`` (the workspace).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config, llm, parsers
from .docx_writer import write_docx
from .models import ToolCallRecord, new_id, now_iso
from .office_writer import write_pptx, write_xlsx
from .usage import Usage

if TYPE_CHECKING:
    from .state import AppState, UserCtx

# Task states.
PLANNING, REVIEW, RUNNING, DONE, FAILED, STOPPED = "planning", "review", "running", "done", "failed", "stopped"
ACTIVE = (PLANNING, RUNNING)

MAX_STEPS = 8
MAX_ROUNDS_PER_STEP = 40
MAX_CUT_OFFS = 4  # replies in a row that hit the Max tokens limit before the task fails
MAX_RUNNING_PER_USER = 3
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_WORKSPACE_BYTES = 200 * 1024 * 1024
MAX_TOOL_RESULT_CHARS = 30_000
MAX_READ_CHARS = 28_000  # per read_file call; leaves room for its "more to read" note within the limit above
MAX_UI_RESULT_CHARS = 4000
WRITE_EXTENSIONS = {"md", "txt", "csv", "json", "html", "htm", "xml", "py", "js", "ts", "css", "yaml", "yml",
                    "sql", "svg", "docx", "xlsx", "pptx", "tsv", "log", "ini", "toml", "ps1", "sh", "bat"}
# Made from Markdown (or CSV, for Excel) rather than saved as they are.
OFFICE_WRITERS = {"docx": write_docx, "xlsx": write_xlsx, "pptx": write_pptx}
BUILTIN = "workspace"  # shown as the tool's "server" in the UI
CHECK_STEP = "Check that every file the task asks for has been saved, and create any that are missing"

COWORK_INTRO = (
    "You are CokCopilot Cowork, an assistant that carries out multi-step work for the user on its own. "
    "You work step by step through a plan, using the tools you have, and you save your work as files in "
    "a private workspace so the user can download them. Be thorough but efficient, never invent facts or "
    "pretend you used a tool you didn't, and say plainly when something could not be done."
)


class CoworkError(Exception):
    pass


@dataclass
class Step:
    title: str
    id: str = field(default_factory=new_id)
    status: str = "pending"  # pending | running | done | failed | skipped
    summary: str = ""


@dataclass
class CoworkTask:
    goal: str
    title: str = ""
    id: str = field(default_factory=new_id)
    model: str = ""
    status: str = PLANNING
    auto_start: bool = False
    steps: list[Step] = field(default_factory=list)
    # The work log: {"id", "step_id", "kind": "text"|"tool"|"notice"|"user", "text", "call"}.
    activity: list[dict[str, Any]] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    result: str = ""
    error: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CoworkTask:
        t = cls(goal=d.get("goal") or "")
        for k in ("title", "id", "model", "status", "result", "error", "created_at", "updated_at"):
            if d.get(k) is not None:
                setattr(t, k, str(d[k]))
        t.auto_start = bool(d.get("auto_start"))
        t.steps = [Step(**{k: s[k] for k in ("title", "id", "status", "summary") if k in s})
                   for s in d.get("steps") or [] if isinstance(s, dict)]
        t.activity = [a for a in d.get("activity") or [] if isinstance(a, dict)]
        t.followups = [str(x) for x in d.get("followups") or []]
        return t

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> dict[str, Any]:
        done = sum(1 for s in self.steps if s.status == "done")
        waiting = any(a.get("kind") == "tool" and (a.get("call") or {}).get("status") == "awaiting_approval"
                      for a in self.activity)
        return {"id": self.id, "title": self.title or self.goal[:60], "status": self.status,
                "steps_done": done, "steps_total": len(self.steps), "needs_approval": waiting,
                "created_at": self.created_at, "updated_at": self.updated_at}


# -- storage -------------------------------------------------------------------------


def _safe_id(task_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id or ""):
        raise CoworkError("invalid task id")
    return task_id


class CoworkStore:
    """One user's Cowork tasks on disk."""

    def __init__(self, root: Path):
        self.root = root

    def dir(self, task_id: str) -> Path:
        return self.root / _safe_id(task_id)

    def workspace(self, task_id: str) -> Path:
        return self.dir(task_id) / "files"

    def load(self, task_id: str) -> CoworkTask | None:
        try:
            data = config.read_json(self.dir(task_id) / "task.json")
        except CoworkError:
            return None
        return CoworkTask.from_dict(data) if isinstance(data, dict) else None

    def save(self, task: CoworkTask) -> None:
        task.updated_at = now_iso()
        d = self.dir(task.id)
        (d / "files").mkdir(parents=True, exist_ok=True)
        config.write_json(d / "task.json", task.to_dict())

    def list(self) -> list[CoworkTask]:
        if not self.root.is_dir():
            return []
        out = []
        for p in self.root.iterdir():
            if p.is_dir() and (t := self.load(p.name)):
                out.append(t)
        return sorted(out, key=lambda t: t.updated_at, reverse=True)

    def delete(self, task_id: str) -> None:
        shutil.rmtree(self.dir(task_id), ignore_errors=True)

    # -- workspace files --

    def resolve(self, task_id: str, rel: str) -> Path:
        """``rel`` inside the task's workspace; raises CoworkError for anything outside it."""
        root = self.workspace(task_id).resolve()
        rel = (rel or "").replace("\\", "/").strip().lstrip("/")
        if not rel or any(part in ("", ".", "..") for part in rel.split("/")) or ":" in rel:
            raise CoworkError(f"invalid file path: {rel or '(empty)'}")
        p = (root / rel).resolve()
        if not p.is_relative_to(root):
            raise CoworkError(f"invalid file path: {rel}")
        return p

    def files(self, task_id: str) -> list[dict[str, Any]]:
        root = self.workspace(task_id)
        if not root.is_dir():
            return []
        out = []
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.is_symlink():
                st = p.stat()
                out.append({"path": p.relative_to(root).as_posix(), "size": st.st_size,
                            "modified": st.st_mtime})
        return out

    def used_bytes(self, task_id: str) -> int:
        return sum(f["size"] for f in self.files(task_id))

    def add_file(self, task_id: str, name: str, data: bytes) -> str:
        name = Path(name or "file").name.strip() or "file"
        if len(data) > MAX_FILE_BYTES:
            raise CoworkError(f"{name}: larger than 25 MB")
        if self.used_bytes(task_id) + len(data) > MAX_WORKSPACE_BYTES:
            raise CoworkError("the task's workspace is full (200 MB)")
        p = self.resolve(task_id, f"inputs/{name}")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p.relative_to(self.workspace(task_id).resolve()).as_posix()


# -- the built-in workspace tools ---------------------------------------------------------


def builtin_tools(with_knowledge: bool) -> list[dict[str, Any]]:
    def fn(name: str, desc: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": f"{BUILTIN}__{name}", "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required}}}

    tools = [
        fn("list_files", "List the files in this task's workspace (the user's input files are under inputs/).", {}, []),
        fn("read_file", "Read a file from the workspace. Word, Excel and PowerPoint files are returned as Markdown (headings, "
           "lists, tables, sheets, slides); PDF, RTF and text files as text. "
           "Long files come in parts: call again with the offset given at the end of each part.",
           {"path": {"type": "string", "description": "Path relative to the workspace, e.g. inputs/report.pdf"},
            "offset": {"type": "integer", "description": "Character to start from (default 0)"}},
           ["path"]),
        fn("write_file",
           "Create or overwrite a file in the workspace; use this for every deliverable. Write the full content. "
           "Write long text files in parts: the first part normally, then the rest in order with append=true. "
           "Office files are made from Markdown content. .docx: headings, lists, bold, tables. "
           ".xlsx: each '## Name' heading starts a sheet and the table under it fills it from A1 (header in row 1), "
           "or give CSV for a single sheet; numbers, 12.5%, $1,200.00 and YYYY-MM-DD dates become real values, and a cell "
           "starting with = is a formula such as =SUM(B2:B9). "
           ".pptx: '# Title' starts a title or section slide, '## Title' a content slide with short bullets or a table, "
           "and a 'Notes:' line starts its speaker notes. "
           "For a long Office file, write a .md file in parts, then use convert_file. "
           "Use .md or .docx for reports, .xlsx or .csv for tables/spreadsheets, .pptx for presentations, .html for web pages.",
           {"path": {"type": "string", "description": "e.g. output/summary.docx"},
            "content": {"type": "string", "description": "The complete file content, or the next part of it"},
            "append": {"type": "boolean", "description": "Add to the end of the file instead of replacing it "
                                                         "(not for .docx, .xlsx or .pptx)"}},
           ["path", "content"]),
        fn("convert_file",
           "Make one workspace file from another without retyping it: a .md or .csv file into .docx, .xlsx or .pptx "
           "(content rules as in write_file), or any readable document (Word, Excel, PowerPoint, PDF, ...) into .md or .txt.",
           {"source": {"type": "string", "description": "e.g. output/report.md or inputs/guide.docx"},
            "path": {"type": "string", "description": "The file to create, e.g. output/report.docx"}},
           ["source", "path"]),
    ]
    if with_knowledge:
        tools.append(fn("search_knowledge", "Search the user's knowledge base (their documents) for passages.",
                        {"query": {"type": "string"}}, ["query"]))
    return tools


async def _save_file(store: CoworkStore, task_id: str, p: Path, content: str, append: bool = False) -> tuple[str, bool]:
    """Save ``content`` at ``p``, as the kind of file its extension says; returns a tool result."""
    size = len(content.encode("utf-8", errors="replace"))
    old = p.stat().st_size if p.is_file() else 0
    if append:
        size += old
    if size > MAX_FILE_BYTES or store.used_bytes(task_id) - old + size > MAX_WORKSPACE_BYTES:
        return "The file is too large for the workspace.", True
    p.parent.mkdir(parents=True, exist_ok=True)
    rel = p.relative_to(store.workspace(task_id).resolve()).as_posix()
    warnings: list[str] = []
    writer = OFFICE_WRITERS.get(parsers.extension(p))
    if writer:
        try:
            warnings = await asyncio.to_thread(writer, p, content) or []
        except OSError:
            raise
        except Exception as e:  # noqa: BLE001 - let the model correct its content
            return f"Couldn't make {rel}: {str(e) or type(e).__name__}", True
    else:
        with p.open("a" if append else "w", encoding="utf-8", errors="replace") as f:
            f.write(content)
    result = f"Saved {rel} ({p.stat().st_size:,} bytes)."
    if warnings:
        result += "\nCheck these:\n" + "\n".join(f"- {w}" for w in warnings[:20])
        if len(warnings) > 20:
            result += f"\n- and {len(warnings) - 20} more"
    return result, False


async def run_builtin(state: AppState, ctx: UserCtx, store: CoworkStore, task: CoworkTask,
                      name: str, args: dict[str, Any]) -> tuple[str, bool]:
    try:
        if name == "list_files":
            files = store.files(task.id)
            if not files:
                return "The workspace is empty.", False
            return "\n".join(f"{f['path']} ({f['size']:,} bytes)" for f in files), False
        if name == "read_file":
            p = store.resolve(task.id, str(args.get("path") or ""))
            if not p.is_file():
                return f"No such file: {args.get('path')}. Call list_files to see what exists.", True
            if parsers.is_image(p):
                return "This is an image; its content can't be read as text.", True
            try:
                text = await asyncio.to_thread(parsers.extract_document_text, p)
            except OSError:
                raise
            except Exception as e:  # noqa: BLE001 - a damaged document must not end the whole task
                return f"Can't read {args.get('path')}: {str(e) or type(e).__name__}", True
            try:
                offset = max(0, int(args.get("offset") or 0))
            except (TypeError, ValueError):
                return "offset must be a whole number", True
            if not text.strip():
                scanned = "; its pages may be scanned images" if parsers.extension(p) == "pdf" else ""
                return f"(no text found in the file{scanned})", False
            if offset >= len(text):
                return f"Nothing left to read: the file has {len(text)} characters.", False
            end = offset + MAX_READ_CHARS
            part = text[offset:end]
            if end < len(text):
                part += f"\n\n[... more to read: the file has {len(text)} characters; continue with offset={end}]"
            return part, False
        if name == "convert_file":
            source = store.resolve(task.id, str(args.get("source") or ""))
            p = store.resolve(task.id, str(args.get("path") or ""))
            if not source.is_file():
                return f"No such file: {args.get('source')}. Call list_files to see what exists.", True
            if source == p:
                return "source and path must be different files", True
            if parsers.extension(p) not in (*OFFICE_WRITERS, "md", "txt"):
                return "convert_file can only make .docx, .xlsx, .pptx, .md or .txt files.", True
            if parsers.is_image(source):
                return "This is an image; its content can't be read as text.", True
            try:
                text = await asyncio.to_thread(parsers.extract_document_text, source)
            except OSError:
                raise
            except Exception as e:  # noqa: BLE001 - a damaged document must not end the whole task
                return f"Can't read {args.get('source')}: {str(e) or type(e).__name__}", True
            if not text.strip():
                return f"No text was found in {args.get('source')}, so nothing was saved.", True
            return await _save_file(store, task.id, p, text)
        if name == "write_file":
            rel = str(args.get("path") or "")
            content = args.get("content")
            if not isinstance(content, str):
                return "content must be a string", True
            p = store.resolve(task.id, rel)
            ext = parsers.extension(p)
            if ext not in WRITE_EXTENSIONS:
                return f"Can't write .{ext} files. Use one of: " + ", ".join(sorted(WRITE_EXTENSIONS)), True
            append = args.get("append") is True
            if append and ext in OFFICE_WRITERS:
                return f"append doesn't work for .{ext} files: write a .md file in parts, then use convert_file.", True
            return await _save_file(store, task.id, p, content, append)
        if name == "search_knowledge":
            from .chat import search_knowledge

            hits, error = await search_knowledge(state, ctx, str(args.get("query") or ""))
            if not hits:
                return f"No matching passages ({error})." if error else "No matching passages.", False
            return "\n\n".join(f"[{h.rel_path}] (score {h.score:.2f})\n{h.text}" for h in hits), False
    except CoworkError as e:
        return str(e), True
    except OSError as e:
        return f"File error: {e.strerror or e}", True
    return f"Unknown workspace tool {name}", True


# -- planning -------------------------------------------------------------------------------


PLAN_PROMPT = (
    "You plan work for an autonomous assistant. Break the user's task into 2 to {max} concrete, "
    "sequential steps the assistant can carry out with its tools ({tools}). Each step is one short "
    "imperative sentence. The last step should normally produce the deliverable file(s). "
    "Text read from files is not carried from one step to the next, so never plan a step that only reads "
    "or extracts: read a file in the same step that uses it. "
    "Reply with JSON only, no prose: {{\"title\": \"<short task title, max 6 words>\", \"steps\": [\"...\", \"...\"]}}"
)


def parse_plan(text: str) -> tuple[str, list[str]]:
    text = llm.strip_think_tags(text or "")
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            steps = [str(s).strip() for s in data.get("steps") or [] if str(s).strip()]
            if steps:
                return str(data.get("title") or "").strip()[:80], steps[:MAX_STEPS]
        except (ValueError, AttributeError):
            pass
    # Fall back to a numbered / bulleted list.
    steps = [re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", line).strip()
             for line in text.splitlines() if re.match(r"^\s*(?:\d+[.)]|[-*•])\s+", line)]
    return "", [s for s in steps if s][:MAX_STEPS]


# -- running ---------------------------------------------------------------------------------


@dataclass
class Run:
    task: CoworkTask
    user_id: str
    store: CoworkStore
    job: asyncio.Task | None = None
    approvals: dict[str, asyncio.Future] = field(default_factory=dict)


class CoworkManager:
    """Background runs for every user's Cowork tasks."""

    def __init__(self) -> None:
        self.runs: dict[str, Run] = {}

    def store(self, state: AppState, ctx: UserCtx) -> CoworkStore:
        return CoworkStore(state.user_dir(ctx.user) / "cowork")

    def running(self, task_id: str, user_id: str) -> Run | None:
        r = self.runs.get(task_id)
        return r if r and r.user_id == user_id else None

    def get(self, store: CoworkStore, task_id: str, user_id: str) -> CoworkTask | None:
        run = self.running(task_id, user_id)
        if run:
            return run.task
        task = store.load(task_id)
        if task and task.status in ACTIVE:
            # Left over from before a restart: nothing is working on it any more.
            task.status = STOPPED
            task.error = task.error or "Stopped because the server restarted. Use Resume to continue."
            store.save(task)
        return task

    def list(self, store: CoworkStore, user_id: str) -> list[CoworkTask]:
        return [self.get(store, t.id, user_id) or t for t in store.list()]

    # -- control --

    def start(self, state: AppState, ctx: UserCtx, store: CoworkStore, task: CoworkTask, phase: str) -> None:
        """Run ``phase`` ("plan" or "work") for ``task`` in the background."""
        if self.running(task.id, ctx.user.id):
            raise CoworkError("this task is already working")
        busy = sum(1 for r in self.runs.values() if r.user_id == ctx.user.id)
        if busy >= MAX_RUNNING_PER_USER:
            raise CoworkError(f"You already have {busy} tasks working. Wait for one to finish or stop it.")
        task.status = PLANNING if phase == "plan" else RUNNING
        task.error = ""
        store.save(task)
        run = Run(task, ctx.user.id, store)
        self.runs[task.id] = run

        async def go() -> None:
            try:
                if phase == "plan":
                    await self._plan(state, ctx, run)
                    if task.status == REVIEW and task.auto_start:
                        task.status = RUNNING
                        store.save(task)
                        await self._work(state, ctx, run)
                else:
                    await self._work(state, ctx, run)
            except asyncio.CancelledError:
                task.status = STOPPED
                self._note(run, "Stopped.")
            except llm.LLMError as e:
                task.status, task.error = FAILED, str(e)
            except Exception as e:  # noqa: BLE001 - surface anything in the UI rather than hang
                task.status, task.error = FAILED, f"{type(e).__name__}: {e}"
            finally:
                for fut in run.approvals.values():
                    if not fut.done():
                        fut.cancel()
                for a in task.activity:
                    call = a.get("call")
                    if call and call.get("status") in ("pending", "awaiting_approval", "running"):
                        call["status"], call["result"] = "error", call.get("result") or "Stopped before the tool finished."
                for s in task.steps:
                    if s.status == "running":
                        s.status = "failed" if task.status == FAILED else "pending"
                self.runs.pop(task.id, None)
                store.save(task)

        run.job = state.spawn(go())

    def stop(self, task_id: str, user_id: str) -> bool:
        run = self.running(task_id, user_id)
        if run and run.job and not run.job.done():
            run.job.cancel()
            return True
        return False

    def approve(self, task_id: str, user_id: str, call_id: str, approved: bool, always: bool) -> bool:
        run = self.running(task_id, user_id)
        fut = run.approvals.get(call_id) if run else None
        if not fut or fut.done():
            return False
        fut.set_result({"approved": approved, "always": always})
        return True

    async def shutdown(self) -> None:
        jobs = [r.job for r in self.runs.values() if r.job and not r.job.done()]
        for j in jobs:
            j.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    # -- helpers --

    @staticmethod
    def _log(run: Run, kind: str, step_id: str = "", **extra: Any) -> dict[str, Any]:
        item = {"id": new_id(), "step_id": step_id, "kind": kind, "text": "", **extra}
        run.task.activity.append(item)
        return item

    def _note(self, run: Run, text: str, step_id: str = "") -> None:
        self._log(run, "notice", step_id, text=text)

    @staticmethod
    def _model(ctx: UserCtx, task: CoworkTask) -> str:
        return task.model or ctx.settings.default_model

    async def _complete(self, state: AppState, ctx: UserCtx, run: Run, messages: list[dict[str, Any]],
                        tools: list[dict[str, Any]] | None, on_text, usage: Usage,
                        allow_tools: bool = True) -> tuple[str, list[dict[str, str]], dict[str, Any], bool]:
        """One streamed model call: its text, tool calls, extra keys for the assistant message, and if it was cut off."""
        extra: dict[str, Any] = {}
        parts: list[str] = []
        calls: list[dict[str, str]] = []
        reported = None
        started = cut_off = False
        try:
            async for ev in llm.stream_completion(ctx.settings, self._model(ctx, run.task), messages, tools,
                                                  allow_tools=allow_tools):
                started = True
                if ev["type"] == "text":
                    parts.append(ev["text"])
                    if on_text:
                        on_text(ev["text"])
                elif ev["type"] == "notice":
                    self._note(run, ev["text"])
                elif ev["type"] == "end":
                    calls, reported, extra = ev["tool_calls"], ev.get("usage"), ev.get("extra") or {}
                    cut_off = bool(ev.get("cut_off"))
        finally:
            if started:
                usage.add(reported, json.dumps(messages, ensure_ascii=False),
                          "".join(parts) + "".join(c["arguments"] for c in calls))
        return "".join(parts), calls, extra, cut_off

    def _record_usage(self, state: AppState, ctx: UserCtx, run: Run, usage: Usage, tool_calls: int, error: bool) -> None:
        state.usage.record(ctx.user.id, ctx.user.name, self._model(ctx, run.task), usage,
                           tool_calls=tool_calls, error=error)

    def _context_block(self, ctx: UserCtx, task: CoworkTask, store: CoworkStore) -> str:
        files = store.files(task.id)
        lines = [f"## The user's task\n{task.goal}"]
        if task.followups:
            lines.append("## Later instructions from the user (newest last)\n" + "\n".join(f"- {f}" for f in task.followups))
        if files:
            lines.append("## Files in the workspace\n" + "\n".join(f"- {f['path']} ({f['size']:,} bytes)" for f in files[:200]))
        if ctx.settings.memory_enabled:
            mem = ctx.memory.as_system_prompt_block()
            if mem:
                lines.append(mem)
        return "\n\n".join(lines)

    def _tools(self, state: AppState, ctx: UserCtx) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str]]]:
        mcp_tools, mapping = state.mcp.openai_tools() if ctx.settings.mcp_enabled else ([], {})
        has_kb = bool(ctx.kb and ctx.kb.files) or bool(state.kb.files)
        return builtin_tools(has_kb) + mcp_tools, mapping

    # -- phase 1: plan --

    async def _plan(self, state: AppState, ctx: UserCtx, run: Run) -> None:
        task, store = run.task, run.store
        tools, mapping = self._tools(state, ctx)
        names = sorted({mapping.get(t["function"]["name"], (BUILTIN, ""))[0] for t in tools})
        system = PLAN_PROMPT.format(max=MAX_STEPS, tools="; ".join(names) or "workspace files")
        done = [s for s in task.steps if s.status == "done"]
        user = self._context_block(ctx, task, store)
        if done:
            user += ("\n\n## Steps already completed\n" + "\n".join(f"- {s.title}: {s.summary[:400]}" for s in done)
                     + "\n\nPlan only the NEW steps needed for the latest instruction.")
        usage = Usage()
        error = True
        try:
            text, *_ = await self._complete(state, ctx, run, [{"role": "system", "content": system},
                                                              {"role": "user", "content": user}], None, None, usage)
            error = False
        finally:
            self._record_usage(state, ctx, run, usage, 0, error)
        title, steps = parse_plan(text)
        if not steps:
            steps = [task.followups[-1] if task.followups else task.goal]
        if title and not task.title:
            task.title = title
        task.steps.extend(Step(s[:300]) for s in steps)
        task.status = REVIEW
        store.save(task)

    # -- phase 2: work --

    async def _work(self, state: AppState, ctx: UserCtx, run: Run) -> None:
        task, store = run.task, run.store
        tools, mapping = self._tools(state, ctx)
        instructions = state.mcp.instructions() if ctx.settings.mcp_enabled else ""
        usage = Usage()
        n_calls = [0]
        wrote = [0]  # files saved in this run
        failed = False
        try:
            idx = -1
            while True:
                idx += 1
                if idx == len(task.steps):
                    if wrote[0] or not task.steps or task.steps[-1].title == CHECK_STEP:
                        break
                    # Nothing was saved. The report can't call tools, so this is the last chance to do it.
                    task.steps.append(Step(CHECK_STEP))
                step = task.steps[idx]
                if step.status in ("done", "skipped"):
                    continue
                step.status = "running"
                store.save(task)
                await self._run_step(state, ctx, run, idx, tools, mapping, instructions, usage, n_calls, wrote)
                step.status = "done"
                store.save(task)
            await self._report(state, ctx, run, usage)
            task.status = DONE
        except asyncio.CancelledError:
            raise
        except Exception:
            failed = True
            raise
        finally:
            self._record_usage(state, ctx, run, usage, n_calls[0], failed)

    def _plan_text(self, task: CoworkTask, current: int) -> str:
        out = []
        for i, s in enumerate(task.steps):
            mark = "done" if s.status == "done" else ("CURRENT" if i == current else s.status)
            line = f"{i + 1}. [{mark}] {s.title}"
            if s.status == "done" and s.summary:
                line += f"\n   Outcome: {s.summary[:1200]}"
            out.append(line)
        return "\n".join(out)

    async def _run_step(self, state: AppState, ctx: UserCtx, run: Run, idx: int, tools: list[dict[str, Any]],
                        mapping: dict[str, tuple[str, str]], instructions: str, usage: Usage,
                        n_calls: list[int], wrote: list[int]) -> None:
        task, store = run.task, run.store
        step = task.steps[idx]
        system = "\n\n".join(p for p in [
            COWORK_INTRO,
            self._context_block(ctx, task, store),
            f"## The plan\n{self._plan_text(task, idx)}",
            f"## Your job now\nCarry out step {idx + 1} only: {step.title}\n"
            "Use tools as needed. From earlier steps you only have the outcomes above, not the text of files they read: "
            "read any file you need again with workspace__read_file. "
            "Save deliverables with workspace__write_file (complete content, never placeholders), long ones in parts. "
            "If the task doesn't call for a file, don't create one. "
            "When this step is finished, reply WITHOUT calling a tool, with a short summary (2-5 sentences) "
            "of what you did and found, naming any files you saved.",
            instructions,
        ] if p)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system},
                                          {"role": "user", "content": f"Do step {idx + 1}: {step.title}"}]
        last_text = ""
        cut_offs = 0
        for round_no in range(MAX_ROUNDS_PER_STEP + 1):
            allow_tools = round_no < MAX_ROUNDS_PER_STEP
            if not allow_tools:
                messages.append({"role": "user", "content": "You have used all tool calls for this step. "
                                                            "Summarize what you did and found."})
            item = self._log(run, "text", step.id)

            def on_text(t: str, item=item) -> None:
                item["text"] += t

            text, calls, extra, cut_off = await self._complete(state, ctx, run, messages, tools, on_text, usage, allow_tools)
            text = text.strip()
            if not item["text"].strip():
                task.activity.remove(item)
            if text:
                last_text = text
            if cut_off and allow_tools:
                # The reply hit the token limit, perhaps halfway through a tool call: run nothing from it.
                cut_offs += 1
                if cut_offs >= MAX_CUT_OFFS:
                    raise llm.LLMError("The model's replies keep reaching the Max tokens limit, so this step can't be "
                                       "finished. Raise Max tokens in Settings, then use Resume.")
                if text:
                    messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": (
                    "Your reply reached the output limit and was cut off, so no tool call in it was run. Continue the "
                    "step with much shorter replies: save long files in small parts using workspace__write_file, "
                    "with append=true after the first part. For a Word, Excel or PowerPoint file, build a .md file that way, "
                    "then make the Office file from it with workspace__convert_file.")})
                continue
            cut_offs = 0
            if not calls:
                break
            for c in calls:
                c["id"] = c["id"] or f"call_{new_id()}"
            messages.append({"role": "assistant", "content": text or None, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                for c in calls], **extra})
            for c in calls:
                n_calls[0] += 1
                result = await self._tool(state, ctx, run, step.id, c, mapping)
                if c["name"] in (f"{BUILTIN}__write_file", f"{BUILTIN}__convert_file") and result.startswith("Saved "):
                    wrote[0] += 1
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            store.save(task)
        step.summary = last_text or "Done."

    async def _tool(self, state: AppState, ctx: UserCtx, run: Run, step_id: str, call: dict[str, str],
                    mapping: dict[str, tuple[str, str]]) -> str:
        task, store = run.task, run.store
        name = call["name"]
        builtin = name.startswith(f"{BUILTIN}__")
        server, tool = (BUILTIN, name.split("__", 1)[1]) if builtin else mapping.get(name, ("", name))
        rec = ToolCallRecord(call["id"], server, tool, {}, "", "pending")
        item = self._log(run, "tool", step_id, call=asdict(rec))

        def update(status: str, result: str | None = None) -> None:
            rec.status = status
            if result is not None:
                rec.result = result[:MAX_UI_RESULT_CHARS] + ("…" if len(result) > MAX_UI_RESULT_CHARS else "")
            shown = asdict(rec)
            if builtin and tool == "write_file" and isinstance(shown["arguments"].get("content"), str):
                c = shown["arguments"]["content"]
                if len(c) > 1500:
                    shown["arguments"]["content"] = c[:1500] + f"… ({len(c):,} characters)"
            item["call"] = shown

        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as e:
            update("error", f"Invalid arguments from the model: {e}")
            return rec.result
        rec.arguments = args
        if not server:
            update("error", f"Unknown tool {name}")
            return rec.result

        if not builtin and not (state.settings.mcp_auto_approve or state.mcp.is_auto_approved(server, tool)):
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            run.approvals[rec.id] = fut
            update("awaiting_approval")
            store.save(task)
            try:
                decision = await fut
            finally:
                run.approvals.pop(rec.id, None)
            if decision.get("always") and ctx.user.is_admin:
                state.mcp.set_tool_flags(server, tool, auto_approve=True)
            if not decision.get("approved"):
                update("denied", "The user declined this tool call.")
                return rec.result + " Do not retry it; continue without it."

        update("running")
        if builtin:
            result, is_error = await run_builtin(state, ctx, store, task, tool, args)
        else:
            result, is_error = await state.mcp.call_tool(server, tool, args)
        update("error" if is_error else "done", result)
        if len(result) > MAX_TOOL_RESULT_CHARS:
            result = result[:MAX_TOOL_RESULT_CHARS] + "\n[... truncated]"
        return result

    async def _report(self, state: AppState, ctx: UserCtx, run: Run, usage: Usage) -> None:
        task, store = run.task, run.store
        files = store.files(task.id)
        system = (COWORK_INTRO + "\n\nThe work is finished. Write the final report for the user in Markdown: "
                  "a one-paragraph summary of the outcome, the key results or findings, any problems or open "
                  "questions, and a 'Files' list naming each deliverable you created (not the user's inputs). "
                  "Be concise. Report only what the steps did: this message is written without tools, "
                  "so don't offer to do more work in it or give the lack of tools as a reason for anything.")
        user = (self._context_block(ctx, task, store) + f"\n\n## The plan and outcomes\n{self._plan_text(task, -1)}"
                + ("\n\n## Files now in the workspace\n" + "\n".join(f"- {f['path']}" for f in files) if files else ""))
        task.result = ""

        def on_text(t: str) -> None:
            task.result += t

        text, *_ = await self._complete(state, ctx, run, [{"role": "system", "content": system},
                                                          {"role": "user", "content": user}], None, on_text, usage)
        task.result = text.strip()


def safe_download_name(name: str) -> str:
    base = os.path.basename(name) or "file"
    return "".join(ch if ch.isalnum() or ch in " .-_()" else "_" for ch in base)
