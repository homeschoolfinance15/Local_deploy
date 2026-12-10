// Training data (SPEC §9.4): every call apps made through the box, grouped
// App → Model → Sessions. Review (👍/👎, corrections, tags) and export.
import { useEffect, useRef, useState } from "react";
import {
  api,
  isTruncated,
  type ChatMessage,
  type SessionDetail,
  type TraceCall,
  type TraceFilter,
  type TraceSession,
  type TraceStats,
  type TreeApp,
  type TruncatedBody,
} from "../api";
import { ErrorBoundary, ErrorNote, Link, bytes, errorText, navigate, useAction, useLocation } from "../ui";

const PERIODS: { label: string; seconds: number | null }[] = [
  { label: "Any time", seconds: null },
  { label: "Last 24 hours", seconds: 86400 },
  { label: "Last 7 days", seconds: 7 * 86400 },
  { label: "Last 30 days", seconds: 30 * 86400 },
];

export function Training() {
  const location = useLocation();
  const sessionId = location.searchParams.get("session");
  const [filter, setFilter] = useState<TraceFilter>({});
  const [period, setPeriod] = useState<number | null>(null);

  // "since" is computed when the filter is used, so "last 24 hours" stays current.
  const effective: TraceFilter = { ...filter, since: period ? Date.now() / 1000 - period : undefined };

  return sessionId ? (
    <SessionView id={sessionId} />
  ) : (
    <>
      <h1>Training data</h1>
      <p className="muted">
        Every call apps make through this box is recorded here, grouped by app, model and session.
        Review the answers, then export them to fine-tune a model. Turn recording off or limit how
        long it's kept per app in <Link to="/settings">Settings</Link>.
      </p>
      <div className="training">
        <Tree filter={effective} onPick={(pick) => setFilter({ ...filter, ...pick })} selected={filter} />
        <div className="training-main">
          <Filters filter={filter} period={period} setFilter={setFilter} setPeriod={setPeriod} />
          <Stats filter={effective} />
          <SessionList filter={effective} />
        </div>
      </div>
    </>
  );
}

// ── tree ─────────────────────────────────────────────────────────────────────
type TreePick = Pick<TraceFilter, "app_id" | "model" | "agent">;

function Tree({ filter, selected, onPick }: { filter: TraceFilter; selected: TraceFilter; onPick: (p: TreePick) => void }) {
  const [tree, setTree] = useState<TreeApp[] | null>(null);
  const key = JSON.stringify({ ...filter, since: filter.since && Math.floor(filter.since / 60) });
  useEffect(() => {
    let stale = false; // a slower response for an older filter must not win
    api.traceTree(filter).then(
      (t) => stale || setTree(t),
      () => stale || setTree([]),
    );
    return () => {
      stale = true;
    };
  }, [key]);
  if (!tree) return <nav className="tree" />;

  const total = tree.reduce((n, a) => n + a.sessions, 0);
  const is = (p: TreePick) =>
    selected.app_id === p.app_id && selected.model === p.model && selected.agent === p.agent;
  const item = (p: TreePick, label: string, count: number, depth: number) => (
    <button
      type="button"
      key={`${p.app_id}/${p.model}/${p.agent}`}
      className={`tree-item d${depth}${is(p) ? " active" : ""}`}
      onClick={() => onPick(p)}
    >
      <span>{label}</span>
      <span className="muted">{count}</span>
    </button>
  );
  const none = { app_id: undefined, model: undefined, agent: undefined };
  return (
    <nav className="tree" aria-label="Apps and models">
      {item(none, "All apps", total, 0)}
      {tree.map((app) => (
        <div key={app.app_id}>
          {item({ ...none, app_id: app.app_id }, app.app_name, app.sessions, 0)}
          {app.models.map((m) => (
            <div key={m.model}>
              {item({ app_id: app.app_id, model: m.model, agent: undefined }, m.model, m.sessions, 1)}
              {m.agents.map((a) =>
                item({ app_id: app.app_id, model: m.model, agent: a.agent }, a.agent, a.sessions, 2),
              )}
              {m.embedding_calls > 0 && (
                <div className="tree-note muted">{m.embedding_calls} embedding calls</div>
              )}
            </div>
          ))}
        </div>
      ))}
      {tree.length === 0 && <p className="muted small-text">Nothing recorded yet.</p>}
    </nav>
  );
}

// ── filters, stats, export ───────────────────────────────────────────────────
function Filters({
  filter,
  period,
  setFilter,
  setPeriod,
}: {
  filter: TraceFilter;
  period: number | null;
  setFilter: (f: TraceFilter) => void;
  setPeriod: (p: number | null) => void;
}) {
  const [tags, setTags] = useState<string[]>([]);
  const [q, setQ] = useState(filter.q ?? "");
  useEffect(() => {
    api.traceTags().then(setTags, () => undefined);
  }, []);
  useEffect(() => {
    const t = setTimeout(() => {
      if ((filter.q ?? "") !== q) setFilter({ ...filter, q: q || undefined });
    }, 300);
    return () => clearTimeout(t);
  }, [q, filter, setFilter]);

  return (
    <div className="filters">
      <input type="search" placeholder="Search first messages" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search" />
      <select value={period ?? ""} onChange={(e) => setPeriod(e.target.value ? Number(e.target.value) : null)} aria-label="Date">
        {PERIODS.map((p) => (
          <option key={p.label} value={p.seconds ?? ""}>
            {p.label}
          </option>
        ))}
      </select>
      <select
        value={filter.rating ?? ""}
        onChange={(e) => setFilter({ ...filter, rating: (e.target.value || undefined) as TraceFilter["rating"] })}
        aria-label="Rating"
      >
        <option value="">Any rating</option>
        <option value="good">👍 Good</option>
        <option value="bad">👎 Bad</option>
        <option value="reviewed">Reviewed</option>
        <option value="unrated">Not rated</option>
      </select>
      {tags.length > 0 && (
        <select value={filter.tag ?? ""} onChange={(e) => setFilter({ ...filter, tag: e.target.value || undefined })} aria-label="Tag">
          <option value="">Any tag</option>
          {tags.map((t) => (
            <option key={t}>{t}</option>
          ))}
        </select>
      )}
      <label className="check">
        <input
          type="checkbox"
          checked={filter.background === "include"}
          onChange={(e) => setFilter({ ...filter, background: e.target.checked ? "include" : undefined })}
        />
        Show Chat background tasks
      </label>
    </div>
  );
}

function Stats({ filter }: { filter: TraceFilter }) {
  const [stats, setStats] = useState<TraceStats | null>(null);
  const key = JSON.stringify({ ...filter, since: filter.since && Math.floor(filter.since / 60) });
  useEffect(() => {
    let stale = false;
    api.traceStats(filter).then((st) => stale || setStats(st), () => undefined);
    return () => {
      stale = true;
    };
  }, [key]);
  if (!stats) return null;
  return (
    <div className="stats">
      <div>
        <b>{stats.sessions}</b> sessions
      </div>
      <div>
        <b>{stats.reviewed}</b> reviewed
      </div>
      <div>
        <b className="ok">{stats.good}</b> marked good
      </div>
      <div>
        <b className="bad">{stats.bad}</b> marked bad
      </div>
      <div className="export">
        <a className="button small" href={api.exportUrl(filter, "finetune")} download>
          Export for fine-tuning
        </a>
        <a className="button small" href={api.exportUrl(filter, "raw")} download>
          Export raw
        </a>
      </div>
    </div>
  );
}

// ── session list ─────────────────────────────────────────────────────────────
function when(t: number): string {
  const d = new Date(t * 1000);
  const today = new Date().toDateString() === d.toDateString();
  return today ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
}

function Rating({ value }: { value: 1 | -1 | null }) {
  if (value === 1) return <span title="Marked good">👍</span>;
  if (value === -1) return <span title="Marked bad">👎</span>;
  return null;
}

function SessionList({ filter }: { filter: TraceFilter }) {
  const [rows, setRows] = useState<TraceSession[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const key = JSON.stringify({ ...filter, since: filter.since && Math.floor(filter.since / 60) });
  // The filter the rows belong to: responses for any other filter are dropped.
  const current = useRef(key);

  useEffect(() => {
    current.current = key;
    let stale = false;
    setLoaded(false);
    setBusy(true);
    setError(null);
    api
      .traceSessions(filter)
      .then(
        (page) => {
          if (stale) return;
          setRows(page.sessions);
          setCursor(page.next_cursor);
          setLoaded(true);
        },
        (e) => stale || setError(errorText(e)),
      )
      .finally(() => stale || setBusy(false));
    return () => {
      stale = true;
    };
  }, [key]);

  const more = async () => {
    if (!cursor) return;
    const forKey = key;
    setBusy(true);
    setError(null);
    try {
      const page = await api.traceSessions(filter, cursor);
      if (current.current !== forKey) return;
      setRows((r) => [...r, ...page.sessions]);
      setCursor(page.next_cursor);
    } catch (e) {
      if (current.current === forKey) setError(errorText(e));
    } finally {
      if (current.current === forKey) setBusy(false);
    }
  };

  return (
    <>
      <ErrorNote error={error} />
      {loaded && rows.length === 0 && <p className="muted">No sessions match.</p>}
      <ul className="sessions">
        {rows.map((s) => (
          <li key={s.id}>
            <Link to={`/training?session=${encodeURIComponent(s.id)}`}>
              <span className="session-preview">
                {s.background && <span className="badge plain">background</span>}
                {s.preview || <span className="muted">(no text)</span>}
              </span>
              <span className="session-meta muted small-text">
                {s.model}
                {s.agent && ` · ${s.agent}`}
                {s.end_user && ` · ${s.end_user}`} · {s.call_count} {s.call_count === 1 ? "call" : "calls"} · {when(s.last_at)}
                {s.tags.map((t) => (
                  <span key={t} className="badge plain">
                    {t}
                  </span>
                ))}
              </span>
              <span className="session-rating">
                <Rating value={s.rating} />
              </span>
            </Link>
          </li>
        ))}
      </ul>
      {cursor && (
        <button type="button" onClick={more} disabled={busy}>
          Load more
        </button>
      )}
    </>
  );
}

// ── session detail ───────────────────────────────────────────────────────────
const STEPS_PAGE = 50;

function SessionView({ id }: { id: string }) {
  const [s, setS] = useState<SessionDetail | null>(null);
  // Steps load a page at a time (long agent sessions can have thousands of calls).
  const [calls, setCalls] = useState<TraceCall[]>([]);
  const [total, setTotal] = useState(0);
  const [tagText, setTagText] = useState("");
  const [loadError, setLoadError] = useState<string | null>(null);
  const [more, setMore] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null });
  const { busy, error, run } = useAction();
  // Bumped on every (re)load: a response that belongs to an earlier load is dropped.
  const generation = useRef(0);

  useEffect(() => {
    const mine = ++generation.current;
    setS(null);
    setCalls([]);
    setTotal(0);
    setLoadError(null);
    setMore({ busy: false, error: null });
    api.traceSession(id, 0, STEPS_PAGE).then(
      (d) => {
        if (generation.current !== mine) return;
        const page = Array.isArray(d.calls) ? d.calls : [];
        setS(d);
        setCalls(page);
        setTotal(typeof d.calls_total === "number" ? d.calls_total : page.length);
        setTagText(Array.isArray(d.tags) ? d.tags.join(", ") : "");
      },
      (e) => {
        if (generation.current === mine) setLoadError(errorText(e));
      },
    );
  }, [id]);

  if (!s) {
    return (
      <>
        <Link to="/training">← Training data</Link>
        {!loadError && <p className="muted">Loading…</p>}
        <ErrorNote error={loadError} />
      </>
    );
  }

  const loadMore = async () => {
    const mine = generation.current;
    const offset = calls.length;
    setMore({ busy: true, error: null });
    try {
      const d = await api.traceSession(id, offset, STEPS_PAGE);
      if (generation.current !== mine) return;
      const page = Array.isArray(d.calls) ? d.calls : [];
      setCalls((prev) => {
        if (prev.length !== offset) return prev; // another page landed first
        const seen = new Set(prev.map((c) => c.id));
        return [...prev, ...page.filter((c) => !seen.has(c.id))];
      });
      // An empty page means the rest is gone (retention or a delete): stop offering more.
      if (page.length === 0) setTotal(offset);
      else if (typeof d.calls_total === "number") setTotal(d.calls_total);
      setMore({ busy: false, error: null });
    } catch (e) {
      if (generation.current === mine) setMore({ busy: false, error: errorText(e) });
    }
  };

  // Corrections change one call: patch it in place so the loaded pages stay as they are.
  const setCorrection = (callId: string, correction: ChatMessage | null) =>
    setCalls((prev) => prev.map((c) => (c.id === callId ? { ...c, correction } : c)));

  const byId = new Map(calls.map((c) => [c.id, c]));
  const rate = async (rating: 1 | -1 | null) => {
    const r = await run(() => api.updateTraceSession(s.id, { rating }));
    if (r) setS({ ...s, rating: r.rating });
  };
  const saveTags = async () => {
    const tags = tagText.split(",").map((t) => t.trim()).filter(Boolean);
    const r = await run(() => api.updateTraceSession(s.id, { tags }));
    if (r) {
      setS({ ...s, tags: r.tags });
      setTagText(r.tags.join(", "));
    }
  };

  return (
    <>
      <Link to="/training">← Training data</Link>
      <ErrorBoundary fallback={(e) => <p className="note bad">The session details can't be shown: {e.message}</p>}>
        <h1 className="session-title">{s.preview || "Session"}</h1>
        <dl className="facts small-text">
          <dt>App</dt>
          <dd>
            {s.app_name}
            {s.agent && ` · ${s.agent}`}
          </dd>
          <dt>Model</dt>
          <dd>{s.model}</dd>
          {s.end_user && (
            <>
              <dt>Chat user</dt>
              <dd>{s.end_user}</dd>
            </>
          )}
          <dt>When</dt>
          <dd>
            {when(s.started_at)} – {when(s.last_at)} · {s.call_count} {s.call_count === 1 ? "call" : "calls"}
          </dd>
          {s.external_id && (
            <>
              <dt>Session id</dt>
              <dd>
                <code>{s.external_id}</code>
              </dd>
            </>
          )}
        </dl>
      </ErrorBoundary>
      <div className="review-bar">
        <span>Is this a good example?</span>
        <button type="button" className={s.rating === 1 ? "active" : ""} disabled={busy} onClick={() => rate(s.rating === 1 ? null : 1)}>
          👍 Good
        </button>
        <button type="button" className={s.rating === -1 ? "active" : ""} disabled={busy} onClick={() => rate(s.rating === -1 ? null : -1)}>
          👎 Bad
        </button>
        <form
          className="tags-form"
          onSubmit={(e) => {
            e.preventDefault();
            saveTags();
          }}
        >
          <input value={tagText} onChange={(e) => setTagText(e.target.value)} placeholder="tags, comma separated" aria-label="Tags" />
          <button type="submit" className="small" disabled={busy}>
            Save tags
          </button>
        </form>
        <button
          type="button"
          className="small danger"
          onClick={async () => {
            if (!confirm("Delete this session from the training data? This can't be undone.")) return;
            // Stay on the page (showing the error) if the delete failed.
            const deleted = await run(() => api.deleteTraceSession(s.id).then(() => true));
            if (deleted) navigate("/training");
          }}
        >
          Delete
        </button>
      </div>
      <ErrorNote error={error} />
      {calls.length < total && (
        <p className="muted small-text">
          Showing {calls.length} of {total} steps.
        </p>
      )}
      <ol className="steps">
        {calls.map((c, i) => (
          // One malformed step shows an inline error; the rest of the page keeps working.
          <ErrorBoundary
            key={c.id}
            fallback={(e) => (
              <li className="step">
                <p className="note bad">
                  Step {i + 1} can't be shown: {e.message}
                </p>
              </li>
            )}
          >
            <Step n={i + 1} call={c} parent={c.parent_id ? byId.get(c.parent_id) : undefined} onCorrection={setCorrection} />
          </ErrorBoundary>
        ))}
      </ol>
      {calls.length < total && (
        <div className="row">
          <span className="muted">
            Showing {calls.length} of {total} steps
          </span>
          <button type="button" onClick={loadMore} disabled={more.busy}>
            {more.busy ? "Loading…" : "Load more steps"}
          </button>
        </div>
      )}
      <ErrorNote error={more.error} />
    </>
  );
}

// Recorded bodies come from apps and are not guaranteed to follow the OpenAI shapes:
// everything below normalizes defensively so a malformed call can't break the page.
function isObject(v: unknown): v is Record<string, any> {
  return !!v && typeof v === "object" && !Array.isArray(v);
}

function jsonText(v: unknown): string {
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v, null, 2) ?? String(v);
  } catch {
    return String(v);
  }
}

function messagesOf(request: unknown): unknown[] | null {
  return isObject(request) && !isTruncated(request) && Array.isArray(request.messages) ? request.messages : null;
}

function newMessages(call: TraceCall, parent?: TraceCall): unknown[] {
  const msgs = messagesOf(call.request) ?? [];
  const parentMsgs = parent ? messagesOf(parent.request) : null;
  if (!parentMsgs) return msgs;
  // The parent's messages and its answer are repeated at the start: show only what's new.
  return msgs.slice(parentMsgs.length + 1);
}

function firstChoice(response: unknown): Record<string, any> | null {
  if (!isObject(response) || isTruncated(response)) return null;
  const choices = response.choices;
  return Array.isArray(choices) && isObject(choices[0]) ? choices[0] : null;
}

export function Step({
  n,
  call,
  parent,
  onCorrection,
}: {
  n: number;
  call: TraceCall;
  parent?: TraceCall;
  onCorrection: (callId: string, correction: ChatMessage | null) => void;
}) {
  const [editing, setEditing] = useState(false);
  const choice = firstChoice(call.response);
  const reply = choice && isObject(choice.message) ? (choice.message as ChatMessage) : null;
  const completionText: string | undefined = choice && typeof choice.text === "string" ? choice.text : undefined;
  const answerText = reply ? textOf(reply.content) : (completionText ?? "");
  const correction = isObject(call.correction) ? call.correction : null;
  const [draft, setDraft] = useState(correction ? textOf(correction.content) : answerText);
  const { busy, error, run } = useAction();
  const requestCut = isTruncated(call.request) ? call.request : null;
  const responseCut = isTruncated(call.response) ? call.response : null;
  const messages = call.kind === "completion" || requestCut ? [] : newMessages(call, parent);
  // A truncated answer can't be corrected: its tool calls couldn't be kept.
  const correctable = (call.kind === "chat" || call.kind === "completion") && call.status === "ok" && !responseCut;
  const replyToolCalls = Array.isArray(reply?.tool_calls) ? reply.tool_calls : [];

  const original = responseCut ? (
    <Truncated what="Answer" body={responseCut} />
  ) : reply ? (
    <Msg m={reply} />
  ) : completionText !== undefined ? (
    <Msg m={{ role: "assistant", content: completionText }} />
  ) : null;

  const head = (
    <div className="step-head small-text">
      <b>Step {n}</b>
      {call.kind === "background" && <span className="badge plain">Chat background task</span>}
      {call.status !== "ok" && <span className={`badge ${call.status === "error" ? "fit-wont_fit" : "fit-tight"}`}>{call.status === "error" ? "failed" : "cancelled"}</span>}
      <span className="muted">
        {new Date(call.started_at * 1000).toLocaleTimeString()} · {(Number(call.latency_ms) / 1000).toFixed(1)} s
        {call.prompt_tokens != null && ` · ${call.prompt_tokens} → ${call.completion_tokens} tokens`}
        {call.alias !== call.model && ` · ${call.alias} → ${call.model}`}
      </span>
    </div>
  );

  const body = (
    <>
      {requestCut && <Truncated what="Request" body={requestCut} />}
      {!requestCut && call.kind === "completion" && (
        <Msg m={{ role: "prompt", content: isObject(call.request) ? call.request.prompt : undefined }} />
      )}
      {messages.map((m, i) => (
        <Msg key={i} m={m} />
      ))}
      {call.error && <p className="note bad">{jsonText(call.error)}</p>}
      {correction && !editing && (
        <div className="corrected">
          <span className="badge good">corrected answer</span>
          <Msg m={correction} />
          <details>
            <summary className="muted small-text">Original answer</summary>
            {original ?? <pre className="msg-text">{answerText}</pre>}
          </details>
        </div>
      )}
      {!correction && !editing && original}
      {editing && (
        <form
          className="stack"
          onSubmit={async (e) => {
            e.preventDefault();
            const kept = correction?.tool_calls ?? reply?.tool_calls;
            const tool_calls = Array.isArray(kept) ? kept : undefined;
            const r = await run(() => api.correct(call.id, { content: draft, tool_calls }));
            if (r) {
              setEditing(false);
              onCorrection(call.id, r.correction ?? { role: "assistant", content: draft, tool_calls });
            }
          }}
        >
          <label>
            Corrected answer
            <textarea rows={Math.min(16, Math.max(4, draft.split("\n").length + 1))} value={draft} onChange={(e) => setDraft(e.target.value)} />
          </label>
          {replyToolCalls.length > 0 && <p className="muted small-text">The tool calls of the answer are kept as they are.</p>}
          <div className="row">
            <button type="submit" className="primary" disabled={busy}>
              Save correction
            </button>
            <button type="button" onClick={() => setEditing(false)}>
              Cancel
            </button>
          </div>
        </form>
      )}
      {correctable && !editing && (
        <div className="row">
          <button
            type="button"
            className="small"
            onClick={() => {
              setDraft(correction ? textOf(correction.content) : answerText);
              setEditing(true);
            }}
          >
            {correction ? "Edit correction" : "Correct this answer"}
          </button>
          {correction && (
            <button
              type="button"
              className="small"
              disabled={busy}
              onClick={async () => {
                const removed = await run(() => api.removeCorrection(call.id).then(() => true));
                if (removed) onCorrection(call.id, null);
              }}
            >
              Remove correction
            </button>
          )}
        </div>
      )}
      <ErrorNote error={error} />
    </>
  );

  return (
    <li className={`step ${call.kind}`}>
      {call.kind === "background" ? (
        <details>
          <summary>{head}</summary>
          {body}
        </details>
      ) : (
        <>
          {head}
          {body}
        </>
      )}
    </li>
  );
}

/** A body boxd stored only in part because it was too large. */
function Truncated({ what, body }: { what: string; body: TruncatedBody }) {
  const size = typeof body.bytes === "number" ? ` (${bytes(body.bytes)})` : "";
  return (
    <div className="note warn truncated">
      <div className="small-text">
        <b>{what}:</b> too large to store in full{size}. Preview:
      </div>
      <pre className="msg-text">{jsonText(body.preview ?? "")}</pre>
    </div>
  );
}

function partText(p: unknown): string {
  if (typeof p === "string") return p;
  if (isObject(p)) {
    if (typeof p.text === "string") return p.text;
    if (p.type === "image_url" || p.type === "image" || "image_url" in p) return "[image]";
  }
  return jsonText(p);
}

function textOf(content: unknown): string {
  if (content == null) return "";
  if (typeof content === "string") return content;
  if (Array.isArray(content)) return content.map(partText).join("\n");
  return jsonText(content);
}

function prettyArgs(args: unknown): string {
  if (args == null) return "";
  if (typeof args !== "string") return jsonText(args); // some clients send an object
  try {
    return JSON.stringify(JSON.parse(args), null, 2);
  } catch {
    return args;
  }
}

const ROLE_LABELS: Record<string, string> = {
  system: "System",
  user: "User",
  assistant: "Answer",
  tool: "Tool result",
  prompt: "Prompt",
};

type ShownMessage = {
  role: string;
  text: string;
  reasoning: string;
  name: string;
  toolCalls: { name: string; args: string }[];
};

/** Any recorded message (or junk in its place) → plain strings that are safe to render. */
export function normalizeMessage(raw: unknown): ShownMessage {
  if (!isObject(raw)) {
    return { role: "unknown", text: raw == null ? "(empty message)" : jsonText(raw), reasoning: "", name: "", toolCalls: [] };
  }
  const role = typeof raw.role === "string" ? raw.role : raw.role == null ? "unknown" : jsonText(raw.role);
  let toolCalls: ShownMessage["toolCalls"] = [];
  if (Array.isArray(raw.tool_calls)) {
    toolCalls = raw.tool_calls.map((t: unknown) => {
      const fn = isObject(t) && isObject(t.function) ? t.function : null;
      if (!fn) return { name: "(unreadable tool call)", args: jsonText(t) };
      return { name: typeof fn.name === "string" ? fn.name : "(unnamed tool)", args: prettyArgs(fn.arguments) };
    });
  } else if (raw.tool_calls != null) {
    toolCalls = [{ name: "(unreadable tool calls)", args: jsonText(raw.tool_calls) }];
  }
  return {
    role,
    text: textOf(raw.content),
    reasoning: raw.reasoning == null ? "" : jsonText(raw.reasoning),
    name: raw.name == null ? "" : jsonText(raw.name),
    toolCalls,
  };
}

export function Msg({ m }: { m: unknown }) {
  const msg = normalizeMessage(m);
  const known = Object.hasOwn(ROLE_LABELS, msg.role);
  const label = known ? ROLE_LABELS[msg.role] : msg.role;
  const inner = (
    <>
      {msg.reasoning && (
        <details>
          <summary className="muted small-text">Thinking</summary>
          <pre className="msg-text muted">{msg.reasoning}</pre>
        </details>
      )}
      {msg.text && <pre className="msg-text">{msg.text}</pre>}
      {msg.toolCalls.map((t, i) => (
        <div key={i} className="tool-call">
          <span className="muted small-text">Calls tool</span> <code>{t.name}</code>
          <pre className="msg-text">{t.args}</pre>
        </div>
      ))}
    </>
  );
  return (
    <div className={`msg ${known ? msg.role : "other"}`}>
      {msg.role === "system" ? (
        <details>
          <summary className="msg-role">{label}</summary>
          {inner}
        </details>
      ) : (
        <>
          <div className="msg-role">
            {label}
            {msg.name && <span className="muted"> · {msg.name}</span>}
          </div>
          {inner}
        </>
      )}
    </div>
  );
}
