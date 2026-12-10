import { useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  chatUrl,
  NO_MODEL_SETTINGS,
  type Assistant,
  type AssistantInput,
  type BaseModels,
  type BoxInfo,
  type Collections,
  type Group,
  type ModelSettings,
  type Usage,
  type UsageByItem,
} from "../api";
import { ErrorNote, Link, useAction } from "../ui";

/** "Front desk (Billing)" → "front-desk-billing": a suggested id for a new item. */
export function slugify(name: string): string {
  return name
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "") // "Café" → "cafe", not "cafe-"
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64)
    .replace(/-+$/, "");
}

/** Checkboxes: which groups may use an assistant. */
export function GroupChecks({
  groups,
  value,
  onChange,
}: {
  groups: Group[];
  value: number[];
  onChange: (ids: number[]) => void;
}) {
  if (!groups.length) return <p className="muted small-text">No groups yet: make them in Settings → Groups.</p>;
  return (
    <div className="checks">
      {groups.map((g) => (
        <label key={g.id} className="check">
          <input
            type="checkbox"
            checked={value.includes(g.id)}
            onChange={(e) => onChange(e.target.checked ? [...value, g.id] : value.filter((id) => id !== g.id))}
          />
          {g.name} <span className="muted">({g.member_ids.length})</span>
        </label>
      ))}
    </div>
  );
}

export function groupNames(groups: Group[], ids: number[]): string {
  const names = groups.filter((g) => ids.includes(g.id)).map((g) => g.name);
  return names.length ? names.join(", ") : "admins only";
}

export function BaseModelSelect({
  models,
  value,
  onChange,
}: {
  models: BaseModels | null;
  value: string;
  onChange: (v: string) => void;
}) {
  const options = models?.models ?? [];
  const known = options.some((m) => m.name === value);
  return (
    <>
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        {!known && <option value={value}>{value}</option>}
        {options.map((m) => (
          <option key={m.name} value={m.name}>
            {m.label}
          </option>
        ))}
      </select>
      {models?.error && <span className="bad small-text"> Can't list installed models: {models.error}</span>}
    </>
  );
}

/** Checkboxes: which of Chat's document collections an assistant answers from. */
export function DocumentChecks({
  value,
  onChange,
}: {
  value: string[];
  onChange: (ids: string[]) => void;
}) {
  const [found, setFound] = useState<Collections | null>(null);
  const load = useCallback(() => {
    setFound(null);
    api.collections().then(setFound, (e: Error) => setFound({ collections: [], error: e.message }));
  }, []);
  useEffect(load, [load]);
  const toggle = (id: string, on: boolean) => onChange(on ? [...value, id] : value.filter((v) => v !== id));
  const known = new Set(found?.collections.map((c) => c.id));
  const gone = found && !found.error ? value.filter((id) => !known.has(id)) : [];
  return (
    <>
      <p className="muted small-text">
        The assistant searches these on every question and answers from them, with sources. Add and change
        documents in Chat (Workspace → Knowledge). Ticking a collection lets the groups below read it in Chat.
        Apps using the API get the instructions only, not the documents.{" "}
        <button type="button" className="link small-text" onClick={load}>
          Refresh list
        </button>
      </p>
      {!found && <p className="muted small-text">Looking for documents in Chat…</p>}
      {found?.error && (
        <p className="bad small-text">
          {found.error}
          {value.length > 0 && ` It uses ${value.length} collection${value.length === 1 ? "" : "s"}, kept as they are.`}
        </p>
      )}
      {found && !found.error && !found.collections.length && (
        <p className="muted small-text">No document collections in Chat yet.</p>
      )}
      {found && found.collections.length + gone.length > 0 && (
        <div className="checks">
          {found.collections.map((c) => {
            const about = [c.files !== null && `${c.files} file${c.files === 1 ? "" : "s"}`, c.owner && `by ${c.owner}`]
              .filter(Boolean)
              .join(", ");
            return (
              <label key={c.id} className="check" title={c.description || undefined}>
                <input type="checkbox" checked={value.includes(c.id)} onChange={(e) => toggle(c.id, e.target.checked)} />
                {c.name}
                {about && <span className="muted"> ({about})</span>}
              </label>
            );
          })}
          {gone.map((id) => (
            <label key={id} className="check">
              <input type="checkbox" checked onChange={() => toggle(id, false)} />
              <span className="bad">Deleted in Chat</span> <code>{id.slice(0, 8)}</code>
            </label>
          ))}
        </div>
      )}
    </>
  );
}

/** Totals for the last 30 days, with a bar per day (no names: SPEC §13.2). */
export function UsageCell({ usage, noun }: { usage: Usage | undefined; noun: [string, string] }) {
  if (!usage || !usage.calls) {
    if (!usage?.last_used) return <span className="muted">Not used yet</span>;
    const [y, m, d] = usage.last_used.split("-").map(Number); // the box's local date
    return <span className="muted">Not used lately (last {new Date(y, m - 1, d).toLocaleDateString()})</span>;
  }
  const max = Math.max(...usage.days, 1);
  const plural = (n: number, [one, many]: [string, string]) => `${n} ${n === 1 ? one : many}`;
  return (
    <span className="usage">
      <svg className="spark" viewBox={`0 0 ${usage.days.length * 3} 20`} aria-hidden="true" preserveAspectRatio="none">
        {usage.days.map((n, i) => (n ? <rect key={i} x={i * 3} y={20 - (n / max) * 20} width={2} height={(n / max) * 20} /> : null))}
      </svg>
      <span>
        {plural(usage.calls, noun)} · {plural(usage.people, ["person", "people"])}
        {usage.errors > 0 && <span className="bad"> · {plural(usage.errors, ["error", "errors"])}</span>}
      </span>
    </span>
  );
}

/** Temperature, Top P and answer length; blank = the model's default (SPEC §13.2). */
export function ModelSettingsFields({
  value,
  onChange,
}: {
  value: ModelSettings;
  onChange: (v: ModelSettings) => void;
}) {
  const anySet = Object.values(value).some((v) => v !== null);
  const field = (key: keyof ModelSettings, label: string, props: { min: number; max: number; step: number }) => (
    <label>
      {label}
      <input
        type="number"
        className="num"
        {...props}
        value={value[key] ?? ""}
        placeholder="default"
        onChange={(e) => onChange({ ...value, [key]: e.target.value === "" ? null : Number(e.target.value) })}
      />
    </label>
  );
  return (
    <details open={anySet}>
      <summary>Model settings (optional)</summary>
      <p className="muted small-text">
        Leave blank to use the model's defaults. These replace whatever an app or a Chat user sets.
        Lower temperature = more predictable answers.
      </p>
      <div className="settings-row">
        {field("temperature", "Temperature (0–2)", { min: 0, max: 2, step: 0.05 })}
        {field("top_p", "Top P (0.01–1)", { min: 0.01, max: 1, step: 0.01 })}
        {field("max_tokens", "Longest answer (tokens)", { min: 1, max: 32768, step: 1 })}
      </div>
    </details>
  );
}

const EMPTY: AssistantInput = {
  name: "",
  slug: "",
  base_model: "assistant",
  instructions: "",
  welcome: "",
  starters: [],
  group_ids: [],
  collections: [],
  enabled: true,
  model_settings: NO_MODEL_SETTINGS,
};

export function Assistants({ info }: { info: BoxInfo }) {
  const [list, setList] = useState<Assistant[] | null>(null);
  const [usage, setUsage] = useState<UsageByItem>({});
  const [groups, setGroups] = useState<Group[]>([]);
  const [models, setModels] = useState<BaseModels | null>(null);
  const [editing, setEditing] = useState<{ id: number | null; data: AssistantInput } | null>(null);
  const { busy, error, setError, run } = useAction();

  const load = useCallback(
    () =>
      run(async () => {
        const [a, g, u] = await Promise.all([api.assistants(), api.groups(), api.usage()]);
        setList(a);
        setGroups(g);
        setUsage(u);
      }),
    [],
  );
  useEffect(() => {
    load();
    api.baseModels().then(setModels, () => setModels(null));
  }, [load]);

  return (
    <>
      <h1>Assistants</h1>
      <p className="muted">
        Ready-made chatbots for your team. Each has its own instructions and is offered in Chat only to
        the groups you choose (admins can use all of them). People find theirs on their home page.
      </p>
      {!editing && <ErrorNote error={error} />}
      {!editing && (
        <button
          type="button"
          className="button primary"
          onClick={() => {
            setError(null);
            setEditing({ id: null, data: EMPTY });
          }}
        >
          New assistant
        </button>
      )}
      {editing && (
        <AssistantEditor
          key={editing.id ?? "new"}
          initial={editing.data}
          isNew={editing.id === null}
          groups={groups}
          models={models}
          busy={busy}
          error={error}
          onCancel={() => {
            setEditing(null);
            setError(null);
          }}
          onSave={async (data) => {
            const saved = await run(() =>
              editing.id === null ? api.addAssistant(data) : api.updateAssistant(editing.id, data),
            );
            if (saved) {
              setEditing(null);
              load();
            }
          }}
        />
      )}
      {list === null && !error && <p className="muted">Loading…</p>}
      {list && list.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Assistant</th>
              <th>Model</th>
              <th>Who can use it</th>
              <th>Last 30 days</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {list.map((a) => (
              <tr key={a.id} className={a.enabled ? undefined : "dim"}>
                <td>
                  <b>{a.name}</b> <code>{a.slug}</code>
                  {!a.enabled && <span className="badge plain">off</span>}
                  {a.collections.length > 0 && (
                    <div className="muted small-text">
                      Answers from {a.collections.length} document collection{a.collections.length === 1 ? "" : "s"}
                    </div>
                  )}
                </td>
                <td>{a.base_model}</td>
                <td>{groupNames(groups, a.group_ids)}</td>
                <td>
                  <UsageCell usage={usage[a.id]} noun={["answer", "answers"]} />
                </td>
                <td className="right">
                  {a.enabled && info.flags.chat !== false && (
                    <a className="button small" href={chatUrl(info, a.slug)} target="_blank" rel="noreferrer">
                      Try in Chat
                    </a>
                  )}{" "}
                  <button
                    type="button"
                    className="small"
                    onClick={() => {
                      setError(null);
                      setEditing({ id: a.id, data: a });
                    }}
                  >
                    Edit
                  </button>{" "}
                  <button
                    type="button"
                    className="small danger"
                    onClick={async () => {
                      if (!confirm(`Delete the assistant "${a.name}"? It disappears from Chat.`)) return;
                      await run(() => api.deleteAssistant(a.id));
                      load();
                    }}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {list?.length === 0 && !editing && (
        <p className="muted">
          No assistants yet. Make groups first in <Link to="/settings">Settings → Groups</Link>, then
          give each assistant to the groups that need it.
        </p>
      )}
    </>
  );
}

function AssistantEditor({
  initial,
  isNew,
  groups,
  models,
  busy,
  error,
  onSave,
  onCancel,
}: {
  initial: AssistantInput;
  isNew: boolean;
  groups: Group[];
  models: BaseModels | null;
  busy: boolean;
  error: string | null;
  onSave: (a: AssistantInput) => void;
  onCancel: () => void;
}) {
  const [a, setA] = useState<AssistantInput>(initial);
  const [slugTouched, setSlugTouched] = useState(!isNew);
  const set = (change: Partial<AssistantInput>) => setA((prev) => ({ ...prev, ...change }));
  const starters = [...a.starters, "", "", "", ""].slice(0, 4);
  // The editor opens above the list: bring it into view (Edit may be far down the page).
  const ref = useRef<HTMLFormElement>(null);
  useEffect(() => ref.current?.scrollIntoView({ block: "nearest", behavior: "smooth" }), []);

  return (
    <form
      ref={ref}
      className="card stack editor"
      onSubmit={(e) => {
        e.preventDefault();
        onSave({ ...a, starters: a.starters.filter((s) => s.trim()) });
      }}
    >
      <h2>{isNew ? "New assistant" : `Edit ${initial.name}`}</h2>
      <label>
        Name (shown in Chat)
        <input
          value={a.name}
          required
          maxLength={100}
          onChange={(e) => set({ name: e.target.value, ...(slugTouched ? {} : { slug: slugify(e.target.value) }) })}
          placeholder="Front desk helper"
        />
      </label>
      <label>
        Id {isNew ? "(its model name for apps; can't be changed later)" : "(fixed)"}
        <input
          value={a.slug}
          required
          disabled={!isNew}
          pattern="[a-z0-9]([a-z0-9\-]{0,62}[a-z0-9])?"
          title="Lowercase letters, digits and dashes"
          onChange={(e) => {
            setSlugTouched(true);
            set({ slug: e.target.value });
          }}
          placeholder="front-desk"
        />
      </label>
      <label>
        Model
        <BaseModelSelect models={models} value={a.base_model} onChange={(base_model) => set({ base_model })} />
      </label>
      <ModelSettingsFields value={a.model_settings} onChange={(model_settings) => set({ model_settings })} />
      <label>
        Instructions
        <span className="muted small-text">
          What it's for, how to answer, what to avoid. People can't see these, but don't put secrets here: a
          determined person can ask the assistant to repeat them.
        </span>
        <textarea
          rows={8}
          maxLength={20000}
          value={a.instructions}
          onChange={(e) => set({ instructions: e.target.value })}
          placeholder="You help the front desk of Acme Dental answer patients' questions about…"
        />
      </label>
      <label>
        Welcome text (optional, shown when a new chat starts)
        <textarea rows={2} maxLength={1000} value={a.welcome} onChange={(e) => set({ welcome: e.target.value })} />
      </label>
      <fieldset>
        <legend>Starter questions (optional)</legend>
        {starters.map((s, i) => (
          <input
            key={i}
            value={s}
            maxLength={200}
            aria-label={`Starter question ${i + 1}`}
            onChange={(e) => {
              const next = [...starters];
              next[i] = e.target.value;
              set({ starters: next });
            }}
          />
        ))}
      </fieldset>
      <fieldset>
        <legend>Documents (optional)</legend>
        <DocumentChecks value={a.collections} onChange={(collections) => set({ collections })} />
      </fieldset>
      <fieldset>
        <legend>Who can use it</legend>
        <GroupChecks groups={groups} value={a.group_ids} onChange={(group_ids) => set({ group_ids })} />
      </fieldset>
      <label className="check">
        <input type="checkbox" checked={a.enabled} onChange={(e) => set({ enabled: e.target.checked })} />
        On (off hides it from Chat and home pages)
      </label>
      <ErrorNote error={error} />
      <div className="row">
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? "Saving…" : isNew ? "Create assistant" : "Save"}
        </button>
        <button type="button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}
