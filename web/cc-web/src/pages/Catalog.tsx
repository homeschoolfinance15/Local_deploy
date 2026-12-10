import { useState } from "react";
import { api, type CatalogInfo, type CatalogModel, type CatalogRow, type Category } from "../api";
import { ErrorNote, ago, bytes, useAction, usePoll, when } from "../ui";

const CATEGORIES: { id: Category; label: string; alias: string }[] = [
  { id: "chat", label: "Chat models", alias: "assistant" },
  { id: "embed", label: "Embedding models", alias: "embed" },
];
const GB = 1e9;

/** "qwen2.5" and "qwen2.5:latest" are the same model (as the CC stores defaults). */
const norm = (ref: string) => (ref.split("/").pop()!.includes(":") ? ref : `${ref}:latest`);

type Draft = {
  ref: string;
  name: string;
  category: Category;
  summary: string;
  size_gb: string;
  memory_gb: string;
  context_tokens: string;
  languages: string;
  license: string;
  speed: number;
  quality: number;
  published: boolean;
};

const EMPTY: Draft = {
  ref: "",
  name: "",
  category: "chat",
  summary: "",
  size_gb: "",
  memory_gb: "",
  context_tokens: "",
  languages: "",
  license: "",
  speed: 2,
  quality: 2,
  published: false,
};

function toDraft(row: CatalogRow): Draft {
  const e = row.entry;
  return {
    ref: e.ref,
    name: e.name,
    category: e.category,
    summary: e.summary,
    size_gb: String(+(e.size_bytes / GB).toFixed(2)),
    memory_gb: String(+(e.min_memory_bytes / GB).toFixed(2)),
    context_tokens: e.context_tokens ? String(e.context_tokens) : "",
    languages: e.languages.join(", "),
    license: e.license,
    speed: e.speed,
    quality: e.quality,
    published: row.published,
  };
}

function toModel(d: Draft): CatalogModel {
  return {
    ref: d.ref.trim(),
    name: d.name.trim(),
    category: d.category,
    summary: d.summary.trim(),
    size_bytes: Math.round(Number(d.size_gb) * GB),
    min_memory_bytes: Math.round(Number(d.memory_gb) * GB),
    context_tokens: Number(d.context_tokens) || 0,
    languages: d.languages
      .split(",")
      .map((l) => l.trim())
      .filter(Boolean),
    license: d.license.trim(),
    speed: d.speed,
    quality: d.quality,
  };
}

/** Catalog (SPEC §14.1): the models boxes and the New box wizard offer, and the defaults. */
export function Catalog() {
  const [info, setInfo] = useState<CatalogInfo | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<{ id: number | null; draft: Draft } | null>(null);
  const { busy, error, run } = useAction();
  const load = () =>
    api.catalog().then(
      (c) => (setInfo(c), setLoadError(null)),
      (e: Error) => setLoadError(e.message),
    );
  usePoll(load, 60000);

  const defaults = info?.defaults ?? {};
  const isDefault = (row: CatalogRow) =>
    (defaults[row.entry.category] ?? []).includes(norm(row.entry.ref));

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editing) return;
    const model = toModel(editing.draft);
    const ok = await run(() =>
      editing.id === null
        ? api.addCatalogEntry(model, editing.draft.published)
        : api.editCatalogEntry(editing.id, model, editing.draft.published),
    );
    if (ok) {
      setEditing(null);
      load();
    }
  };

  const setPublished = async (row: CatalogRow, published: boolean) => {
    if (await run(() => api.editCatalogEntry(row.id, row.entry, published))) load();
  };

  const remove = async (row: CatalogRow) => {
    if (!confirm(`Remove ${row.entry.name} (${row.entry.ref}) from the catalog?`)) return;
    if (await run(() => api.deleteCatalogEntry(row.id))) load();
  };

  const setDefaults = async (category: Category, refs: string[]) => {
    if (await run(() => api.setCatalogDefaults({ [category]: refs }))) load();
  };

  return (
    <>
      <div className="page-head">
        <h1>Catalog</h1>
        <button
          type="button"
          className="button primary"
          onClick={() => setEditing({ id: null, draft: { ...EMPTY } })}
          disabled={!!editing}
        >
          Add a model
        </button>
      </div>
      <p className="muted">
        The models boxes offer on their Models page and the New box wizard suggests. Only published models leave the
        Command Center; boxes pick up changes on their next check (within 5 minutes). Models outside the catalog still
        work on boxes, without the “verified” label.
      </p>
      {info && (
        <p>
          Version <b>{info.version}</b> · {info.boxes.current} of {info.boxes.total} ready boxes have it.
        </p>
      )}
      <ErrorNote error={error ?? loadError} />

      {editing && (
        <EntryForm
          draft={editing.draft}
          isNew={editing.id === null}
          lockKey={editing.id !== null && !!info?.entries.find((r) => r.id === editing.id && isDefault(r))}
          busy={busy}
          onChange={(draft) => setEditing({ ...editing, draft })}
          onSubmit={save}
          onCancel={() => setEditing(null)}
        />
      )}

      {info &&
        CATEGORIES.map((c) => {
          const rows = info.entries.filter((r) => r.entry.category === c.id);
          return (
            <section key={c.id}>
              <h2>{c.label}</h2>
              <Defaults
                category={c}
                refs={defaults[c.id] ?? []}
                rows={rows}
                busy={busy}
                onSave={(refs) => setDefaults(c.id, refs)}
              />
              {rows.length === 0 ? (
                <p className="muted">None yet.</p>
              ) : (
                <table>
                  <thead>
                    <tr>
                      <th>Model</th>
                      <th className="right">Download</th>
                      <th className="right">Memory</th>
                      <th>Published</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r) => (
                      <tr key={r.id} className={r.published ? undefined : "muted"}>
                        <td>
                          <b>{r.entry.name}</b> {isDefault(r) && <span className="badge good">default</span>}
                          <div className="small-text">
                            <code>{r.entry.ref}</code> · changed{" "}
                            <span title={when(r.updated_at)}>{ago(r.updated_at)}</span>
                          </div>
                          <div className="small-text muted">{r.entry.summary}</div>
                        </td>
                        <td className="right">{bytes(r.entry.size_bytes)}</td>
                        <td className="right">{bytes(r.entry.min_memory_bytes)}</td>
                        <td>
                          <input
                            type="checkbox"
                            aria-label={`Publish ${r.entry.name}`}
                            checked={r.published}
                            disabled={busy || (r.published && isDefault(r))}
                            title={r.published && isDefault(r) ? "Take it out of the defaults first." : undefined}
                            onChange={(e) => setPublished(r, e.target.checked)}
                          />
                        </td>
                        <td className="right">
                          <button
                            type="button"
                            className="small"
                            disabled={busy || !!editing}
                            onClick={() => setEditing({ id: r.id, draft: toDraft(r) })}
                          >
                            Edit
                          </button>{" "}
                          <button
                            type="button"
                            className="small danger"
                            disabled={busy || isDefault(r)}
                            title={isDefault(r) ? "Take it out of the defaults first." : undefined}
                            onClick={() => remove(r)}
                          >
                            Remove
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </section>
          );
        })}
    </>
  );
}

/** The suggested defaults for one category, best first: a box gets the first that fits. */
function Defaults({
  category,
  refs,
  rows,
  busy,
  onSave,
}: {
  category: { id: Category; alias: string };
  refs: string[];
  rows: CatalogRow[];
  busy: boolean;
  onSave: (refs: string[]) => void;
}) {
  const name = (ref: string) => rows.find((r) => norm(r.entry.ref) === ref)?.entry.name ?? ref;
  const addable = rows.filter((r) => r.published && !refs.includes(norm(r.entry.ref)));
  const move = (i: number, by: number) => {
    const next = refs.slice();
    [next[i], next[i + by]] = [next[i + by], next[i]];
    onSave(next);
  };
  return (
    <div className="card">
      <div className="small-text">
        <b>Suggested default</b> (the <code>{category.alias}</code> model): the wizard and new boxes take the first one
        that fits the machine.
      </div>
      {refs.length === 0 && <p className="muted small-text">None: the wizard asks the operator to pick.</p>}
      <ol className="defaults">
        {refs.map((ref, i) => (
          <li key={ref}>
            {name(ref)} <code className="small-text">{ref}</code>{" "}
            <button type="button" className="small" disabled={busy || i === 0} onClick={() => move(i, -1)}>
              ↑
            </button>{" "}
            <button
              type="button"
              className="small"
              disabled={busy || i === refs.length - 1}
              onClick={() => move(i, 1)}
            >
              ↓
            </button>{" "}
            <button
              type="button"
              className="small"
              disabled={busy}
              onClick={() => onSave(refs.filter((r) => r !== ref))}
            >
              Remove
            </button>
          </li>
        ))}
      </ol>
      {addable.length > 0 && (
        <select
          value=""
          disabled={busy}
          aria-label="Add a default"
          onChange={(e) => e.target.value && onSave([...refs, e.target.value])}
        >
          <option value="">Add a published model…</option>
          {addable.map((r) => (
            <option key={r.id} value={norm(r.entry.ref)}>
              {r.entry.name} ({r.entry.ref})
            </option>
          ))}
        </select>
      )}
    </div>
  );
}

function EntryForm({
  draft,
  isNew,
  lockKey,
  busy,
  onChange,
  onSubmit,
  onCancel,
}: {
  draft: Draft;
  isNew: boolean;
  lockKey: boolean;
  busy: boolean;
  onChange: (d: Draft) => void;
  onSubmit: (e: React.FormEvent) => void;
  onCancel: () => void;
}) {
  const set = (patch: Partial<Draft>) => onChange({ ...draft, ...patch });
  return (
    <form className="card highlight stack" onSubmit={onSubmit}>
      <h2>{isNew ? "Add a model" : `Edit ${draft.name}`}</h2>
      <div className="grid two">
        <label>
          Model to download
          <input
            value={draft.ref}
            onChange={(e) => set({ ref: e.target.value })}
            placeholder="qwen2.5:7b or hf.co/user/repo:Q4_K_M"
            required
            disabled={lockKey}
          />
        </label>
        <label>
          Display name
          <input value={draft.name} onChange={(e) => set({ name: e.target.value })} required maxLength={100} />
        </label>
        <label>
          Kind
          <select
            value={draft.category}
            onChange={(e) => set({ category: e.target.value as Category })}
            disabled={lockKey}
          >
            {CATEGORIES.map((c) => (
              <option key={c.id} value={c.id}>
                {c.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          License
          <input value={draft.license} onChange={(e) => set({ license: e.target.value })} maxLength={100} />
        </label>
        <label>
          Download size (GB)
          <input
            type="number"
            min="0.01"
            step="0.01"
            value={draft.size_gb}
            onChange={(e) => set({ size_gb: e.target.value })}
            required
          />
        </label>
        <label>
          Memory needed when loaded (GB)
          <input
            type="number"
            min="0.01"
            step="0.01"
            value={draft.memory_gb}
            onChange={(e) => set({ memory_gb: e.target.value })}
            required
          />
        </label>
        <label>
          Context length (tokens)
          <input
            type="number"
            min="0"
            step="1"
            value={draft.context_tokens}
            onChange={(e) => set({ context_tokens: e.target.value })}
          />
        </label>
        <label>
          Languages (comma separated)
          <input value={draft.languages} onChange={(e) => set({ languages: e.target.value })} />
        </label>
        <label>
          Speed
          <select value={draft.speed} onChange={(e) => set({ speed: Number(e.target.value) })}>
            <option value={1}>Slow</option>
            <option value={2}>Medium</option>
            <option value={3}>Fast</option>
          </select>
        </label>
        <label>
          Quality
          <select value={draft.quality} onChange={(e) => set({ quality: Number(e.target.value) })}>
            <option value={1}>Basic</option>
            <option value={2}>Good</option>
            <option value={3}>Best</option>
          </select>
        </label>
      </div>
      <label>
        What it's good for (shown to clients)
        <textarea value={draft.summary} onChange={(e) => set({ summary: e.target.value })} maxLength={500} rows={2} />
      </label>
      {lockKey && <p className="small-text muted">It's a suggested default, so its model and kind can't change.</p>}
      <label className="choice">
        <input type="checkbox" checked={draft.published} onChange={(e) => set({ published: e.target.checked })} />
        <span>Published (boxes and the wizard see it)</span>
      </label>
      <div className="actions">
        <button className="button primary" disabled={busy}>
          {isNew ? "Add" : "Save"}
        </button>
        <button type="button" className="button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}
