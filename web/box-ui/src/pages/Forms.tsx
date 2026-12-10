import { useCallback, useEffect, useState } from "react";
import { api, NO_MODEL_SETTINGS, type BaseModels, type FieldType, type FormField, type FormInput, type FormRow, type Group, type UsageByItem } from "../api";
import { CopyButton, ErrorNote, Link, errorText, useAction } from "../ui";
import { BaseModelSelect, GroupChecks, ModelSettingsFields, UsageCell, groupNames, slugify } from "./Assistants";

const FIELD_TYPES: { value: FieldType; label: string }[] = [
  { value: "text", label: "Short text" },
  { value: "long_text", label: "Long text" },
  { value: "dropdown", label: "Dropdown" },
];

function keyFor(label: string, taken: string[]): string {
  const base = slugify(label).replace(/-/g, "_").replace(/^[^a-z]+/, "").slice(0, 32) || "field";
  let key = base;
  for (let i = 2; taken.includes(key); i++) key = `${base}_${i}`;
  return key;
}

const EMPTY: FormInput = {
  name: "",
  slug: "",
  description: "",
  base_model: "assistant",
  instructions: "",
  fields: [{ key: "details", label: "Details", type: "long_text", required: true, help: "", options: [] }],
  template: "{{details}}",
  group_ids: [],
  enabled: true,
  model_settings: NO_MODEL_SETTINGS,
};

/** Admin page: build forms (SPEC §13.2). */
export function Forms() {
  const [list, setList] = useState<FormRow[]>([]);
  const [usage, setUsage] = useState<UsageByItem>({});
  const [groups, setGroups] = useState<Group[]>([]);
  const [models, setModels] = useState<BaseModels | null>(null);
  const [editing, setEditing] = useState<{ id: number | null; data: FormInput } | null>(null);
  const { busy, error, setError, run } = useAction();

  const load = useCallback(
    () =>
      run(async () => {
        const [f, g, u] = await Promise.all([api.forms(), api.groups(), api.usage("form")]);
        setUsage(u);
        setList(f);
        setGroups(g);
      }),
    [],
  );
  useEffect(() => {
    load();
    api.baseModels().then(setModels, () => setModels(null));
  }, [load]);

  return (
    <>
      <h1>Forms</h1>
      <p className="muted">
        Fill-in workflows: people answer a few fields, the box writes the result (a letter, a summary, a
        reply). You choose the fields and the prompt; your groups find the form on their home page.
      </p>
      <ErrorNote error={error} />
      {!editing && (
        <button type="button" className="button primary" onClick={() => setEditing({ id: null, data: EMPTY })}>
          New form
        </button>
      )}
      {editing && (
        <FormEditor
          key={editing.id ?? "new"}
          initial={editing.data}
          isNew={editing.id === null}
          groups={groups}
          models={models}
          busy={busy}
          onCancel={() => {
            setEditing(null);
            setError(null);
          }}
          onSave={async (data) => {
            const saved = await run(() => (editing.id === null ? api.addForm(data) : api.updateForm(editing.id, data)));
            if (saved) {
              setEditing(null);
              load();
            }
          }}
        />
      )}
      {list.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Form</th>
              <th>Model</th>
              <th>Who can use it</th>
              <th>Last 30 days</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {list.map((f) => (
              <tr key={f.id} className={f.enabled ? undefined : "dim"}>
                <td>
                  <b>{f.name}</b> <code>{f.slug}</code>
                  {!f.enabled && <span className="badge plain">off</span>}
                </td>
                <td>{f.base_model}</td>
                <td>{groupNames(groups, f.group_ids)}</td>
                <td>
                  <UsageCell usage={usage[f.id]} noun={["run", "runs"]} />
                </td>
                <td className="right">
                  {f.enabled && (
                    <Link to={`/forms/${f.slug}`} className="button small">
                      Try it
                    </Link>
                  )}{" "}
                  <button type="button" className="small" onClick={() => setEditing({ id: f.id, data: f })}>
                    Edit
                  </button>{" "}
                  <button
                    type="button"
                    className="small danger"
                    onClick={async () => {
                      if (!confirm(`Delete the form "${f.name}"?`)) return;
                      await run(() => api.deleteForm(f.id));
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
    </>
  );
}

function FormEditor({
  initial,
  isNew,
  groups,
  models,
  busy,
  onSave,
  onCancel,
}: {
  initial: FormInput;
  isNew: boolean;
  groups: Group[];
  models: BaseModels | null;
  busy: boolean;
  onSave: (f: FormInput) => void;
  onCancel: () => void;
}) {
  const [f, setF] = useState<FormInput>(initial);
  const [slugTouched, setSlugTouched] = useState(!isNew);
  // Fields added in this editor get their key from their label until saved; saved keys stay.
  const [autoKey, setAutoKey] = useState<boolean[]>(() => initial.fields.map(() => isNew));
  const set = (change: Partial<FormInput>) => setF((prev) => ({ ...prev, ...change }));
  const setField = (i: number, change: Partial<FormField>) =>
    set({ fields: f.fields.map((x, j) => (j === i ? { ...x, ...change } : x)) });
  const setLabel = (i: number, label: string) => {
    if (!autoKey[i]) return setField(i, { label });
    const oldKey = f.fields[i].key;
    const key = keyFor(label || "field", f.fields.filter((_, j) => j !== i).map((x) => x.key));
    // Keep the prompt in step with the renamed key.
    const template = f.template.split(`{{${oldKey}}}`).join(`{{${key}}}`);
    set({ template, fields: f.fields.map((x, j) => (j === i ? { ...x, label, key } : x)) });
  };

  return (
    <form
      className="card stack editor"
      onSubmit={(e) => {
        e.preventDefault();
        onSave(f);
      }}
    >
      <h2>{isNew ? "New form" : `Edit ${initial.name}`}</h2>
      <label>
        Name
        <input
          value={f.name}
          required
          maxLength={100}
          onChange={(e) => set({ name: e.target.value, ...(slugTouched ? {} : { slug: slugify(e.target.value) }) })}
          placeholder="Patient letter"
        />
      </label>
      <label>
        Id {isNew ? "(in its web address; can't be changed later)" : "(fixed)"}
        <input
          value={f.slug}
          required
          disabled={!isNew}
          pattern="[a-z0-9]([a-z0-9\-]{0,62}[a-z0-9])?"
          title="Lowercase letters, digits and dashes"
          onChange={(e) => {
            setSlugTouched(true);
            set({ slug: e.target.value });
          }}
        />
      </label>
      <label>
        Short description (shown on the home page)
        <input value={f.description} maxLength={500} onChange={(e) => set({ description: e.target.value })} />
      </label>

      <fieldset>
        <legend>Fields people fill in</legend>
        {f.fields.map((field, i) => (
          <div key={i} className="field-row">
            <input
              value={field.label}
              required
              maxLength={100}
              aria-label="Label"
              placeholder="Label"
              onChange={(e) => setLabel(i, e.target.value)}
            />
            <code title="Use it in the prompt as {{key}}">{`{{${field.key}}}`}</code>
            <select
              value={field.type}
              aria-label="Type"
              onChange={(e) => setField(i, { type: e.target.value as FieldType })}
            >
              {FIELD_TYPES.map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
            <label className="check">
              <input
                type="checkbox"
                checked={field.required}
                onChange={(e) => setField(i, { required: e.target.checked })}
              />
              required
            </label>
            <button
              type="button"
              className="small danger"
              disabled={f.fields.length === 1}
              onClick={() => {
                set({ fields: f.fields.filter((_, j) => j !== i) });
                setAutoKey(autoKey.filter((_, j) => j !== i));
              }}
            >
              Remove
            </button>
            {field.type === "dropdown" && (
              <textarea
                rows={3}
                placeholder="One option per line"
                aria-label="Options"
                value={field.options.join("\n")}
                onChange={(e) => setField(i, { options: e.target.value.split("\n") })}
              />
            )}
            <input
              className="help"
              value={field.help}
              maxLength={300}
              placeholder="Help text (optional)"
              aria-label="Help text"
              onChange={(e) => setField(i, { help: e.target.value })}
            />
          </div>
        ))}
        {f.fields.length < 20 && (
          <button
            type="button"
            className="small"
            onClick={() => {
              const key = keyFor("field", f.fields.map((x) => x.key));
              set({
                fields: [...f.fields, { key, label: "", type: "text", required: true, help: "", options: [] }],
              });
              setAutoKey([...autoKey, true]);
            }}
          >
            Add field
          </button>
        )}
        <p className="muted small-text">
          Put each answer into the prompt with its <code>{"{{key}}"}</code>. A new field's key follows its
          label; once saved it stays fixed.
        </p>
      </fieldset>

      <label>
        Prompt
        <span className="muted small-text">
          What the box is asked. Put the answers in with their keys, e.g.{" "}
          <code>Write a letter to {"{{patient_name}}"} about {"{{topic}}"}.</code>
        </span>
        <textarea rows={5} required value={f.template} onChange={(e) => set({ template: e.target.value })} />
      </label>
      <label>
        Instructions (optional: tone, format, rules)
        <textarea rows={4} maxLength={20000} value={f.instructions} onChange={(e) => set({ instructions: e.target.value })} />
      </label>
      <label>
        Model
        <BaseModelSelect models={models} value={f.base_model} onChange={(base_model) => set({ base_model })} />
      </label>
      <ModelSettingsFields value={f.model_settings} onChange={(model_settings) => set({ model_settings })} />
      <fieldset>
        <legend>Who can use it</legend>
        <GroupChecks groups={groups} value={f.group_ids} onChange={(group_ids) => set({ group_ids })} />
      </fieldset>
      <label className="check">
        <input type="checkbox" checked={f.enabled} onChange={(e) => set({ enabled: e.target.checked })} />
        On
      </label>
      <div className="row">
        <button type="submit" className="button primary" disabled={busy}>
          {isNew ? "Create form" : "Save"}
        </button>
        <button type="button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}

/** Everyone: fill in a form and get the answer (``/forms/<id>``). */
export function FormRun({ slug }: { slug: string }) {
  const [page, setPage] = useState<Awaited<ReturnType<typeof api.formPage>> | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [answer, setAnswer] = useState<string | null>(null);
  const { busy, error, run } = useAction();

  useEffect(() => {
    api.formPage(slug).then(
      (p) => {
        setPage(p);
        setValues(Object.fromEntries(p.fields.map((x) => [x.key, ""])));
      },
      (e) => setLoadError(errorText(e)),
    );
  }, [slug]);

  if (loadError)
    return (
      <>
        <h1>Form</h1>
        <p className="note bad">
          {loadError} <Link to="/">Back to my assistants</Link>
        </p>
      </>
    );
  if (!page) return null;

  return (
    <>
      <p>
        <Link to="/">← My assistants</Link>
      </p>
      <h1>{page.name}</h1>
      {page.description && <p className="muted">{page.description}</p>}
      <form
        className="stack narrow-block"
        onSubmit={async (e) => {
          e.preventDefault();
          setAnswer(null);
          const r = await run(() => api.runForm(slug, values));
          if (r) setAnswer(r.answer);
        }}
      >
        {page.fields.map((field) => (
          <label key={field.key}>
            <span>
              {field.label}
              {!field.required && <span className="muted"> (optional)</span>}
            </span>
            {field.help && <span className="muted small-text">{field.help}</span>}
            {field.type === "long_text" ? (
              <textarea
                rows={6}
                required={field.required}
                value={values[field.key] ?? ""}
                onChange={(e) => setValues({ ...values, [field.key]: e.target.value })}
              />
            ) : field.type === "dropdown" ? (
              <select
                required={field.required}
                value={values[field.key] ?? ""}
                onChange={(e) => setValues({ ...values, [field.key]: e.target.value })}
              >
                <option value="">Choose…</option>
                {field.options.map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>
            ) : (
              <input
                required={field.required}
                value={values[field.key] ?? ""}
                onChange={(e) => setValues({ ...values, [field.key]: e.target.value })}
              />
            )}
          </label>
        ))}
        <div className="row">
          <button type="submit" className="button primary" disabled={busy}>
            {busy ? "Working…" : "Run"}
          </button>
        </div>
      </form>
      <ErrorNote error={error} />
      {answer !== null && (
        <section className="card answer">
          <div className="card-head">
            <h2>Result</h2>
            <CopyButton text={answer} />
          </div>
          <pre className="msg-text">{answer || "(The model gave an empty answer.)"}</pre>
          <p className="muted small-text">Not saved: copy what you need.</p>
        </section>
      )}
    </>
  );
}
