import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowUp, BarChart3, Briefcase, Check, CircleAlert, Circle, Download, Eye, FileSearch, FileText, ListChecks, Loader2,
  PanelLeftOpen, Paperclip, Pencil, Play, Plus, RotateCcw, Square, Trash2, Upload, X,
} from "lucide-react";
import type { CoworkActivity, CoworkStep, CoworkSummary, CoworkTask, Me } from "../api";
import { api } from "../api";
import { Markdown } from "./Markdown";
import { ToolCallCard } from "./ToolCallCard";
import { Switch, errorText, useToast } from "./ui";

const EXAMPLES = [
  { icon: <FileSearch size={17} />, title: "Research and brief", text: "Research the attached documents and write a two-page briefing as a Word document, with key findings and recommendations." },
  { icon: <BarChart3 size={17} />, title: "Analyze data", text: "Analyze the attached CSV: find trends and outliers, and produce a summary report plus a cleaned CSV." },
  { icon: <ListChecks size={17} />, title: "Plan a project", text: "Draft a project plan for launching a new internal tool: milestones, owners, risks, and a timeline table." },
  { icon: <FileText size={17} />, title: "Turn notes into a report", text: "Turn my attached meeting notes into a polished report with decisions, action items and open questions." },
];

const STATUS_LABEL: Record<CoworkSummary["status"], string> = {
  planning: "Planning",
  review: "Plan ready",
  running: "Working",
  done: "Done",
  failed: "Failed",
  stopped: "Stopped",
};

const ACTIVE = new Set(["planning", "running"]);

function summaryOf(t: CoworkTask): CoworkSummary {
  const { id, title, status, steps_done, steps_total, needs_approval, created_at, updated_at } = t;
  return { id, title, status, steps_done, steps_total, needs_approval, created_at, updated_at };
}

function fmtSize(n: number) {
  return n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;
}

function StatusBadge({ t }: { t: CoworkSummary }) {
  const cls = t.needs_approval ? "warn" : t.status === "done" ? "ok" : t.status === "failed" ? "err" : ACTIVE.has(t.status) ? "accent" : "";
  return (
    <span className={`badge ${cls}`}>
      {ACTIVE.has(t.status) && !t.needs_approval && <Loader2 size={11} className="spin" />}
      {t.needs_approval ? "Needs approval" : STATUS_LABEL[t.status]}
    </span>
  );
}

function StepIcon({ s }: { s: CoworkStep }) {
  if (s.status === "done") return <Check size={15} color="var(--ok)" />;
  if (s.status === "running") return <Loader2 size={15} className="spin" color="var(--accent)" />;
  if (s.status === "failed") return <CircleAlert size={15} color="var(--danger)" />;
  return <Circle size={15} color="var(--faint)" />;
}

export function CoworkView(props: {
  me: Me;
  models: string[];
  defaultModel: string;
  sidebarOpen: boolean;
  onOpenSidebar: () => void;
}) {
  const toast = useToast();
  const [tasks, setTasks] = useState<CoworkSummary[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [task, setTask] = useState<CoworkTask | null>(null);
  const prev = useRef<Map<string, CoworkSummary>>(new Map());

  const refreshList = useCallback(() => api.coworkTasks().then((list) => {
    // Tell the user when background work finishes or needs them.
    for (const t of list) {
      const was = prev.current.get(t.id);
      if (!was) continue;
      if (ACTIVE.has(was.status) && t.status === "done") toast(`Cowork finished: ${t.title}`);
      else if (ACTIVE.has(was.status) && t.status === "review") toast(`Plan ready for review: ${t.title}`);
      else if (!was.needs_approval && t.needs_approval) toast(`Cowork needs your approval: ${t.title}`);
      else if (ACTIVE.has(was.status) && t.status === "failed") toast(`Cowork failed: ${t.title}`, true);
    }
    prev.current = new Map(list.map((t) => [t.id, t]));
    setTasks(list);
  }).catch(() => {}), [toast]);

  const refreshTask = useCallback((id: string) => api.coworkTask(id).then((t) => {
    setTask((cur) => (cur && cur.id !== id ? cur : t));
    setTasks((list) => list.map((x) => (x.id === t.id ? { ...x, ...summaryOf(t) } : x)));
  }).catch((e) => {
    toast(errorText(e), true);
    setSelected(null);
  }), [toast]);

  useEffect(() => { refreshList(); }, [refreshList]);

  const anyActive = tasks.some((t) => ACTIVE.has(t.status));
  useEffect(() => {
    const t = setInterval(refreshList, anyActive ? 2500 : 15000);
    return () => clearInterval(t);
  }, [refreshList, anyActive]);

  useEffect(() => {
    setTask(null);
    if (selected) refreshTask(selected);
  }, [selected, refreshTask]);

  const live = !!task && (task.working || ACTIVE.has(task.status));
  useEffect(() => {
    if (!selected || !live) return;
    const t = setInterval(() => refreshTask(selected), 1000);
    return () => clearInterval(t);
  }, [selected, live, refreshTask]);

  const apply = (t: CoworkTask) => {
    setTask(t);
    setTasks((list) => [summaryOf(t), ...list.filter((x) => x.id !== t.id)]);
    prev.current.set(t.id, summaryOf(t));
  };

  const act = async (fn: () => Promise<CoworkTask | unknown>) => {
    try {
      const r = await fn();
      if (r && typeof r === "object" && "activity" in (r as object)) apply(r as CoworkTask);
      else if (selected) await refreshTask(selected);
      refreshList();
    } catch (e) {
      toast(errorText(e), true);
    }
  };

  const remove = async (id: string) => {
    if (!confirm("Delete this task and all its files? This can't be undone.")) return;
    try {
      await api.deleteCowork(id);
      setTasks((l) => l.filter((t) => t.id !== id));
      if (selected === id) setSelected(null);
    } catch (e) {
      toast(errorText(e), true);
    }
  };

  return (
    <main className="main">
      <header className="topbar">
        {!props.sidebarOpen && (
          <button className="icon-btn" onClick={props.onOpenSidebar} aria-label="Open sidebar" title="Open sidebar">
            <PanelLeftOpen size={18} />
          </button>
        )}
        <div className="convo-title"><Briefcase size={16} style={{ verticalAlign: -2 }} /> Cowork</div>
        <span className="spacer" />
        {selected && (
          <button className="btn sm" onClick={() => setSelected(null)}><Plus size={14} /> New task</button>
        )}
      </header>
      <div className="cowork">
        <aside className="cowork-list scroll" aria-label="Cowork tasks">
          <button className={`cowork-item new${selected ? "" : " active"}`} onClick={() => setSelected(null)}>
            <Plus size={15} /> New task
          </button>
          {tasks.length === 0 && <div className="empty-list">Tasks you hand to Cowork show up here.</div>}
          {tasks.map((t) => (
            <button key={t.id} className={`cowork-item${t.id === selected ? " active" : ""}`} onClick={() => setSelected(t.id)}>
              <span className="title">{t.title}</span>
              <span className="meta">
                <StatusBadge t={t} />
                {t.steps_total > 0 && <span className="hint">{t.steps_done}/{t.steps_total} steps</span>}
              </span>
            </button>
          ))}
        </aside>
        <section className="cowork-main scroll">
          {!selected ? (
            <NewTask models={props.models} defaultModel={props.defaultModel}
              onCreated={(t) => { apply(t); setSelected(t.id); }} />
          ) : !task ? (
            <div className="typing" style={{ margin: 40 }}><i /><i /><i /></div>
          ) : (
            <TaskDetail task={task} me={props.me} act={act} onDelete={() => remove(task.id)} />
          )}
        </section>
      </div>
    </main>
  );
}

function NewTask(props: { models: string[]; defaultModel: string; onCreated: (t: CoworkTask) => void }) {
  const toast = useToast();
  const [goal, setGoal] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [model, setModel] = useState("");
  const [review, setReview] = useState(true);
  const [busy, setBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const boxRef = useRef<HTMLTextAreaElement>(null);

  const submit = async () => {
    if (!goal.trim() || busy) return;
    setBusy(true);
    try {
      props.onCreated(await api.createCowork(goal.trim(), files, { model, autoStart: !review }));
      setGoal("");
      setFiles([]);
    } catch (e) {
      toast(errorText(e), true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="cowork-new"
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => { e.preventDefault(); setFiles((f) => [...f, ...Array.from(e.dataTransfer.files)]); }}>
      <div className="logo lg" />
      <h1>What should we work on?</h1>
      <p className="muted">
        Describe the outcome you want. Cowork plans the steps, works through them in the background with your
        tools and files, and hands you finished files. You can leave and come back.
      </p>
      <div className="composer cowork-composer">
        {files.length > 0 && (
          <div className="pending-attachments">
            {files.map((f, i) => (
              <span key={i} className="attach-chip">
                <FileText size={14} /> {f.name}
                <button className="icon-btn sm" aria-label={`Remove ${f.name}`} onClick={() => setFiles(files.filter((_, j) => j !== i))}>
                  <X size={13} />
                </button>
              </span>
            ))}
          </div>
        )}
        <textarea ref={boxRef} rows={4} placeholder="e.g. Read the attached reports and write a one-page summary for my manager as a Word document"
          value={goal} onChange={(e) => setGoal(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) submit(); }} />
        <div className="composer-bar">
          <input ref={fileRef} type="file" multiple hidden
            onChange={(e) => { setFiles([...files, ...Array.from(e.target.files ?? [])]); e.target.value = ""; }} />
          <button className="chip" onClick={() => fileRef.current?.click()}><Paperclip size={15} /> Add files</button>
          <select className="select sm" value={model} onChange={(e) => setModel(e.target.value)} aria-label="Model">
            <option value="">{props.defaultModel ? `Default model (${props.defaultModel})` : "Default model"}</option>
            {props.models.map((m) => <option key={m} value={m}>{m}</option>)}
          </select>
          <label className="chip" title="Show the plan for you to check and edit before any work starts">
            <Switch checked={review} onChange={setReview} label="Review the plan first" /> Review plan first
          </label>
          <span className="spacer" />
          <button className="send-btn" disabled={!goal.trim() || busy} onClick={submit} aria-label="Start task" title="Start (Ctrl+Enter)">
            {busy ? <Loader2 size={17} className="spin" /> : <ArrowUp size={18} />}
          </button>
        </div>
      </div>
      <div className="suggestions">
        {EXAMPLES.map((s) => (
          <button key={s.title} className="suggestion" onClick={() => { setGoal(s.text); boxRef.current?.focus(); }}>
            <span className="s-icon">{s.icon}</span>
            <span><b>{s.title}</b><span>{s.text}</span></span>
          </button>
        ))}
      </div>
    </div>
  );
}

function TaskDetail(props: {
  task: CoworkTask;
  me: Me;
  act: (fn: () => Promise<unknown>) => Promise<void>;
  onDelete: () => void;
}) {
  const { task, act } = props;
  const [editing, setEditing] = useState<string[] | null>(null);
  const [followup, setFollowup] = useState("");
  const [preview, setPreview] = useState<{ path: string; text: string } | null>(null);
  const uploadRef = useRef<HTMLInputElement>(null);
  const toast = useToast();
  const busy = task.working || ACTIVE.has(task.status);

  useEffect(() => { setEditing(null); setPreview(null); }, [task.id]);

  const byStep = new Map<string, CoworkActivity[]>();
  for (const a of task.activity) {
    const k = a.step_id || "";
    byStep.set(k, [...(byStep.get(k) ?? []), a]);
  }
  const outputs = task.files.filter((f) => !f.path.startsWith("inputs/"));
  const inputs = task.files.filter((f) => f.path.startsWith("inputs/"));

  const decide = (callId: string, approved: boolean, always: boolean) =>
    act(() => api.approveCowork(task.id, callId, approved, always));

  const showFile = async (path: string) => {
    try {
      const r = await fetch(api.coworkFileUrl(task.id, path, true));
      if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
      setPreview({ path, text: await r.text() });
    } catch (e) {
      toast(errorText(e), true);
    }
  };

  const canPreview = (p: string) => /\.(md|txt|csv|json|log|tsv|py|ts|js|css|ya?ml|sql|xml|ini|toml)$/i.test(p);

  const renderActivity = (a: CoworkActivity) => {
    if (a.kind === "tool" && a.call) {
      return <ToolCallCard key={a.id} call={a.call} canAlwaysAllow={props.me.is_admin}
        onDecide={(ok, always) => decide(a.call!.id, ok, always)} />;
    }
    if (a.kind === "notice") return <div key={a.id} className="notice">{a.text}</div>;
    if (a.kind === "user") return <div key={a.id} className="cowork-user"><div className="bubble">{a.text}</div></div>;
    return a.text.trim() ? <div key={a.id} className="cowork-text"><Markdown text={a.text} /></div> : null;
  };

  return (
    <div className="cowork-detail">
      <div className="cowork-head">
        <div style={{ minWidth: 0, flex: 1 }}>
          <h2>{task.title || "New task"}</h2>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <StatusBadge t={task} />
            {task.model && <span className="hint">{task.model}</span>}
            <span className="hint">Started {new Date(task.created_at).toLocaleString()}</span>
          </div>
        </div>
        {busy && <button className="btn sm" onClick={() => act(() => api.stopCowork(task.id))}><Square size={13} /> Stop</button>}
        {(task.status === "stopped" || task.status === "failed") && (
          <button className="btn sm primary" onClick={() => act(() => api.startCowork(task.id))}><RotateCcw size={14} /> Resume</button>
        )}
        <button className="icon-btn" title="Delete task" aria-label="Delete task" onClick={props.onDelete}><Trash2 size={16} /></button>
      </div>

      <div className="cowork-goal">
        <div className="label">Task</div>
        <div className="goal-text">{task.goal}</div>
      </div>

      {task.error && <div className="error-banner">{task.error}</div>}

      <div className="section cowork-plan">
        <h3>
          <ListChecks size={16} /> Plan
          <span className="spacer" />
          {task.status === "review" && !editing && (
            <button className="btn sm" onClick={() => setEditing(task.steps.filter((s) => s.status !== "done").map((s) => s.title))}>
              <Pencil size={13} /> Edit
            </button>
          )}
        </h3>
        {task.status === "planning" && task.steps.filter((s) => s.status !== "done").length === 0 && (
          <div className="hint row"><Loader2 size={14} className="spin" /> Working out a plan…</div>
        )}
        {editing ? (
          <div className="plan-edit">
            {task.steps.filter((s) => s.status === "done").map((s) => (
              <div key={s.id} className="plan-step done"><StepIcon s={s} /> {s.title}</div>
            ))}
            {editing.map((t, i) => (
              <div key={i} className="row">
                <span className="hint" style={{ width: 18 }}>{i + 1}.</span>
                <input className="input" value={t} onChange={(e) => setEditing(editing.map((x, j) => (j === i ? e.target.value : x)))} />
                <button className="icon-btn sm" aria-label="Remove step" onClick={() => setEditing(editing.filter((_, j) => j !== i))}><X size={14} /></button>
              </div>
            ))}
            <div className="row">
              <button className="btn sm" onClick={() => setEditing([...editing, ""])}><Plus size={13} /> Add step</button>
              <span className="spacer" />
              <button className="btn sm" onClick={() => setEditing(null)}>Cancel</button>
              <button className="btn sm primary" disabled={!editing.some((s) => s.trim())}
                onClick={async () => { await act(() => api.editCoworkPlan(task.id, editing.filter((s) => s.trim()))); setEditing(null); }}>
                Save plan
              </button>
            </div>
          </div>
        ) : (
          <ol className="plan-steps">
            {task.steps.map((s) => (
              <li key={s.id} className={`plan-step ${s.status}`}>
                <StepIcon s={s} />
                <div style={{ minWidth: 0 }}>
                  <div>{s.title}</div>
                  {s.status === "done" && s.summary && <div className="hint step-summary">{s.summary}</div>}
                </div>
              </li>
            ))}
          </ol>
        )}
        {task.status === "review" && !editing && (
          <div className="approve-row" style={{ padding: 0 }}>
            <span className="hint">Check the plan, edit it if needed, then let Cowork start.</span>
            <button className="btn primary sm" onClick={() => act(() => api.startCowork(task.id))}><Play size={14} /> Start working</button>
          </div>
        )}
      </div>

      {task.activity.length > 0 && (
        <div className="cowork-activity">
          <div className="label">Activity</div>
          {(byStep.get("") ?? []).map(renderActivity)}
          {task.steps.filter((s) => byStep.has(s.id)).map((s) => (
            <div key={s.id} className="activity-step">
              <div className="activity-step-title"><StepIcon s={s} /> {s.title}</div>
              <div className="tools">{(byStep.get(s.id) ?? []).map(renderActivity)}</div>
            </div>
          ))}
        </div>
      )}

      {(task.result || (task.status === "running" && task.steps.length > 0 && task.steps.every((s) => s.status === "done"))) && (
        <div className="section cowork-result">
          <h3><Check size={16} color="var(--ok)" /> Result</h3>
          {task.result ? <Markdown text={task.result} streaming={busy} /> : <div className="typing"><i /><i /><i /></div>}
        </div>
      )}

      <div className="section">
        <h3>
          <FileText size={16} /> Files
          <span className="spacer" />
          <input ref={uploadRef} type="file" multiple hidden onChange={async (e) => {
            const fs = Array.from(e.target.files ?? []);
            e.target.value = "";
            if (fs.length) await act(() => api.uploadCoworkFiles(task.id, fs));
          }} />
          <button className="btn sm" onClick={() => uploadRef.current?.click()}><Upload size={13} /> Add input files</button>
        </h3>
        {task.files.length === 0 && <div className="hint">No files yet. Files Cowork creates appear here.</div>}
        {[["Created by Cowork", outputs], ["Your inputs", inputs]].map(([label, list]) =>
          (list as CoworkTask["files"]).length > 0 && (
            <div key={label as string} className="file-group">
              <div className="label">{label as string}</div>
              <div className="list">
                {(list as CoworkTask["files"]).map((f) => (
                  <div key={f.path} className="list-item">
                    <FileText size={16} color="var(--muted)" />
                    <div className="grow">
                      <div className="name" title={f.path}>{f.path}</div>
                      <div className="sub">{fmtSize(f.size)}</div>
                    </div>
                    {canPreview(f.path) && (
                      <button className="icon-btn sm" title="Preview" aria-label={`Preview ${f.path}`} onClick={() => showFile(f.path)}><Eye size={15} /></button>
                    )}
                    <a className="icon-btn sm" title="Download" aria-label={`Download ${f.path}`} href={api.coworkFileUrl(task.id, f.path)}><Download size={15} /></a>
                    {!busy && (
                      <button className="icon-btn sm" title="Delete file" aria-label={`Delete ${f.path}`}
                        onClick={() => confirm(`Delete ${f.path}?`) && act(() => api.deleteCoworkFile(task.id, f.path))}><Trash2 size={14} /></button>
                    )}
                  </div>
                ))}
              </div>
            </div>
          ))}
        {preview && (
          <div className="file-preview">
            <div className="row"><b className="mono">{preview.path}</b><span className="spacer" />
              <button className="icon-btn sm" aria-label="Close preview" onClick={() => setPreview(null)}><X size={14} /></button></div>
            {preview.path.endsWith(".md") ? <Markdown text={preview.text} /> : <pre>{preview.text}</pre>}
          </div>
        )}
      </div>

      {!busy && task.status !== "review" && (
        <div className="composer cowork-followup">
          <textarea rows={2} placeholder={task.status === "done" ? "Ask for changes or more work…" : "Give new instructions…"}
            value={followup} onChange={(e) => setFollowup(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && followup.trim()) {
                e.preventDefault();
                const text = followup.trim();
                setFollowup("");
                act(() => api.messageCowork(task.id, text, task.auto_start));
              }
            }} />
          <div className="composer-bar">
            <span className="hint">Cowork plans the extra steps{task.auto_start ? " and starts right away" : " for you to review"}.</span>
            <span className="spacer" />
            <button className="send-btn" disabled={!followup.trim()} aria-label="Send"
              onClick={() => { const text = followup.trim(); setFollowup(""); act(() => api.messageCowork(task.id, text, task.auto_start)); }}>
              <ArrowUp size={18} />
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
