import { useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  uploadModel,
  type CatalogCard,
  type Category,
  type DefaultSlot,
  type Job,
  type MemoryBar,
  type ModelsOverview,
} from "../api";
import { ErrorNote, bytes, dots, pages, useAction } from "../ui";

const CATEGORY_LABEL: Record<Category, { title: string; help: string }> = {
  chat: {
    title: "Chat model",
    help: "Answers in Chat and for apps using the model name “assistant”.",
  },
  embed: {
    title: "Document search model",
    help: "Reads documents for Chat's document search (model name “embed”).",
  },
};
const FIT_LABEL = { fits: "Fits this box", tight: "Tight fit", wont_fit: "Won't fit" };
// Upload jobs' steps in plain words (downloads show Ollama's own).
const PHASE_LABEL: Record<string, string> = {
  copying: "Adding the file to the model store",
  "parsing GGUF": "Reading the model file",
};

export function Models() {
  const [data, setData] = useState<ModelsOverview | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const action = useAction();

  const refresh = useCallback(async () => {
    try {
      const [overview, jobList] = await Promise.all([api.models(), api.jobs()]);
      setData(overview);
      setJobs(jobList);
      setLoadError(null);
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // Poll jobs while something downloads; refresh everything when one finishes.
  const running = jobs.filter((j) => j.status === "running");
  const runningKey = running.map((j) => j.id).join();
  useEffect(() => {
    if (!runningKey) return;
    const t = setInterval(async () => {
      const list = await api.jobs().catch(() => null);
      if (!list) return;
      setJobs(list);
      const still = list.filter((j) => j.status === "running").map((j) => j.id).join();
      if (still !== runningKey) refresh();
    }, 1000);
    return () => clearInterval(t);
  }, [runningKey, refresh]);

  const addJob = (job: Job) => setJobs((js) => [job, ...js.filter((j) => j.id !== job.id)]);

  async function install(ref: string, force = false) {
    const job = await action.run(() => api.install(ref, force));
    if (job) addJob(job);
  }

  if (loadError) return <ErrorNote error={`Couldn't load models: ${loadError}`} />;
  if (!data) return <p className="muted">Loading…</p>;

  const recentJobs = jobs.filter(
    (j) => j.status !== "done" || (j.finished_at ?? 0) > Date.now() / 1000 - 60,
  );

  return (
    <>
      <h1>Models</h1>
      {!data.engine.ok && (
        <p className="note bad">The AI engine isn't responding: {data.engine.error}</p>
      )}
      <ErrorNote error={action.error} />

      <section className="grid two">
        {data.defaults.map((slot) => (
          <DefaultCard key={slot.category} slot={slot} data={data} onChanged={refresh} />
        ))}
      </section>

      <MemoryBarView memory={data.memory} />

      {recentJobs.length > 0 && (
        <section>
          <h2>{recentJobs.some((j) => j.kind === "upload") ? "Downloads and uploads" : "Downloads"}</h2>
          {recentJobs.map((job) => (
            <JobRow key={job.id} job={job} onCancel={() => action.run(() => api.cancelJob(job.id)).then(refresh)} />
          ))}
        </section>
      )}

      <InstalledList data={data} onChanged={refresh} />

      {(["chat", "embed"] as Category[]).map((category) => (
        <section key={category}>
          <h2>Available: {category === "chat" ? "chat models" : "document search models"}</h2>
          <div className="grid cards">
            {data.catalog
              .filter((c) => c.category === category)
              .map((card) => (
                <CatalogCardView
                  key={card.ref}
                  card={card}
                  downloading={running.some((j) => j.ref === card.ref)}
                  onInstall={install}
                />
              ))}
          </div>
        </section>
      ))}

      <AddModel onInstall={install} busy={action.busy} />
      <UploadModel onJob={addJob} />
    </>
  );
}

function DefaultCard({
  slot,
  data,
  onChanged,
}: {
  slot: DefaultSlot;
  data: ModelsOverview;
  onChanged: () => void;
}) {
  const { busy, error, run } = useAction();
  const [warning, setWarning] = useState<string | null>(null);
  const options = data.installed.filter((m) => m.category === slot.category);
  const label = CATEGORY_LABEL[slot.category];

  return (
    <div className="card">
      <h3>{label.title}</h3>
      <p className="muted small-text">{label.help}</p>
      {options.length ? (
        <select
          value={slot.model ?? ""}
          disabled={busy}
          onChange={async (e) => {
            setWarning(null);
            const r = await run(() => api.setDefault(slot.category, e.target.value));
            if (r?.warning) setWarning(r.warning);
            onChanged();
          }}
        >
          {!slot.model && <option value="">Choose a default…</option>}
          {options.map((m) => (
            <option key={m.name} value={m.name}>
              {m.display_name}
            </option>
          ))}
        </select>
      ) : (
        <p className="note warn">
          No {slot.category === "chat" ? "chat" : "document search"} model installed.
          {slot.suggested && ` We suggest ${slot.suggested} for this box (see below).`}
        </p>
      )}
      {!slot.model && options.length > 0 && (
        <p className="note warn">No default set: {slot.category === "embed" ? "document search in Chat won't work" : "Chat and apps have no model"}.</p>
      )}
      {busy && <p className="muted small-text">Loading the model into memory…</p>}
      <ErrorNote error={error} />
      {warning && <p className="note warn">{warning}</p>}
    </div>
  );
}

function MemoryBarView({ memory }: { memory: MemoryBar }) {
  const total = memory.total_bytes || 1;
  const used = memory.models.reduce((s, m) => s + m.bytes, 0) + memory.other_bytes;
  const where = memory.kind === "gpu" ? "GPU memory" : memory.kind === "unified" ? "Memory (shared with the system)" : "Memory";
  return (
    <section>
      <h2>Loaded now</h2>
      <div className="membar" title={`${bytes(used)} of ${bytes(total)}`}>
        {memory.models.map((m, i) => (
          <div
            key={m.name}
            className={`seg seg${i % 4}`}
            style={{ width: `${(100 * m.bytes) / total}%` }}
            title={`${m.name}: ${bytes(m.bytes)}`}
          />
        ))}
        {memory.other_bytes > 0 && (
          <div
            className="seg other"
            style={{ width: `${(100 * memory.other_bytes) / total}%` }}
            title={`System and apps: ${bytes(memory.other_bytes)}`}
          />
        )}
      </div>
      <p className="muted small-text">
        {where}: {bytes(used)} of {bytes(total)} in use.{" "}
        {memory.models.length
          ? memory.models
              .map((m) => `${m.name} ${bytes(m.bytes)}${m.default_for.length ? " (default)" : ""}`)
              .join(" · ")
          : "No model is loaded."}
        {memory.other_bytes > 0 && ` · System and apps ${bytes(memory.other_bytes)}`}
      </p>
    </section>
  );
}

function JobRow({ job, onCancel }: { job: Job; onCancel: () => void }) {
  const pct = job.progress === null ? null : Math.round(job.progress * 100);
  return (
    <div className="job">
      <div className="job-head">
        <b>{job.ref}</b>
        <span className={job.status === "failed" ? "bad" : job.status === "done" ? "ok" : "muted"}>
          {job.status === "running"
            ? `${PHASE_LABEL[job.phase] ?? job.phase}${pct !== null ? ` · ${pct}% of ${bytes(job.total)}` : ""}`
            : job.status === "done"
              ? `Installed${job.became_default ? ` and set as default (${job.became_default})` : ""}`
              : job.status === "failed"
                ? `Failed: ${job.error ?? "unknown error"}`
                : "Cancelled"}
        </span>
        {job.status === "running" && (
          <button type="button" className="small" onClick={onCancel}>
            Cancel
          </button>
        )}
      </div>
      {job.status === "running" && (
        <progress value={pct ?? undefined} max={100} />
      )}
    </div>
  );
}

function InstalledList({ data, onChanged }: { data: ModelsOverview; onChanged: () => void }) {
  const { busy, error, run } = useAction();
  return (
    <section>
      <h2>Installed</h2>
      <ErrorNote error={error} />
      {data.installed.length === 0 ? (
        <p className="muted">No models installed yet.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Model</th>
              <th>Type</th>
              <th>Size</th>
              <th>Status</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {data.installed.map((m) => (
              <tr key={m.name}>
                <td>
                  {m.display_name}
                  {m.display_name !== m.name && <div className="muted small-text">{m.name}</div>}
                </td>
                <td>{m.category === "chat" ? "Chat" : "Document search"}</td>
                <td>{bytes(m.size_bytes)}</td>
                <td>
                  {m.default_for.map((a) => (
                    <span key={a} className="badge good">
                      default ({a})
                    </span>
                  ))}
                  {m.running && <span className="badge">loaded</span>}
                  <span className={`badge ${m.verified ? "" : "plain"}`}>
                    {m.verified ? "Verified" : "Added by you"}
                  </span>
                </td>
                <td className="right">
                  <button
                    type="button"
                    className="small danger"
                    disabled={busy || m.default_for.length > 0}
                    title={m.default_for.length ? "Choose another default first" : undefined}
                    onClick={async () => {
                      if (!confirm(`Remove ${m.name} from this box?`)) return;
                      await run(() => api.removeModel(m.name));
                      onChanged();
                    }}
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
}

function CatalogCardView({
  card,
  downloading,
  onInstall,
}: {
  card: CatalogCard;
  downloading: boolean;
  onInstall: (ref: string, force?: boolean) => void;
}) {
  return (
    <div className={`card model ${card.fit}`}>
      <div className="card-head">
        <h3>{card.name}</h3>
        <span className={`badge fit-${card.fit}`} title={card.fit_reason}>
          {FIT_LABEL[card.fit]}
        </span>
      </div>
      <p>{card.summary}</p>
      <dl className="specs">
        <dt>Speed</dt>
        <dd>{dots(card.speed)}</dd>
        <dt>Quality</dt>
        <dd>{dots(card.quality)}</dd>
        <dt>Memory</dt>
        <dd>{bytes(card.min_memory_bytes)}</dd>
        <dt>Download</dt>
        <dd>{bytes(card.size_bytes)}</dd>
        <dt>Reads at once</dt>
        <dd>{pages(card.context_tokens)}</dd>
        <dt>Languages</dt>
        <dd>{card.languages.join(", ") || "?"}</dd>
        <dt>License</dt>
        <dd>{card.license || "?"}</dd>
      </dl>
      {card.fit_reason && <p className="muted small-text">{card.fit_reason}</p>}
      {card.installed ? (
        <button type="button" disabled>
          Installed
        </button>
      ) : downloading ? (
        <button type="button" disabled>
          Downloading…
        </button>
      ) : card.fit === "wont_fit" ? (
        <button type="button" disabled title={card.fit_reason}>
          Won't fit
        </button>
      ) : (
        <button
          type="button"
          className="primary"
          onClick={() => {
            if (
              card.fit === "tight" &&
              !confirm(`${card.name} uses most of this box's memory. Install anyway?`)
            )
              return;
            onInstall(card.ref);
          }}
        >
          Install
        </button>
      )}
    </div>
  );
}

function AddModel({ onInstall, busy }: { onInstall: (ref: string) => void; busy: boolean }) {
  const [ref, setRef] = useState("");
  return (
    <section>
      <h2>Add a model</h2>
      <p className="muted small-text">
        From the Ollama library by name (e.g. <code>mistral:7b</code>) or a Hugging Face GGUF
        repo (e.g. <code>hf.co/bartowski/Llama-3.2-3B-Instruct-GGUF:Q4_K_M</code>). Models you
        add are labeled “Added by you”: they usually work, but the operator hasn't tested them
        on this box.
      </p>
      <form
        className="row"
        onSubmit={(e) => {
          e.preventDefault();
          if (ref.trim()) onInstall(ref.trim());
          setRef("");
        }}
      >
        <input
          value={ref}
          onChange={(e) => setRef(e.target.value)}
          placeholder="model name or hf.co/user/repo:quant"
          aria-label="Model to add"
        />
        <button type="submit" disabled={busy || !ref.trim()}>
          Download
        </button>
      </form>
    </section>
  );
}

/** "My-Finetune.Q4_K_M.gguf" → "my-finetune.q4_k_m" (a valid model name to start from). */
function nameFromFile(filename: string): string {
  return (
    filename
      .replace(/\.gguf$/i, "")
      .toLowerCase()
      .replace(/[^a-z0-9._-]+/g, "-")
      .replace(/^[^a-z0-9]+|-+$/g, "")
      .slice(0, 100) || "my-model"
  );
}

function UploadModel({ onJob }: { onJob: (job: Job) => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [sent, setSent] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const abort = useRef<(() => void) | null>(null);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => () => abort.current?.(), []); // leaving the page stops the upload

  async function start() {
    if (!file || !name.trim()) return;
    setError(null);
    setSent(0);
    const up = uploadModel(file, name.trim(), (s) => setSent(s));
    abort.current = up.abort;
    try {
      onJob(await up.done);
      setFile(null);
      setName("");
      if (input.current) input.current.value = "";
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      abort.current = null;
      setSent(null);
    }
  }

  return (
    <section>
      <h2>Upload a model file</h2>
      <p className="muted small-text">
        A GGUF file from your computer, e.g. a model fine-tuned for you. It's labeled “Added by
        you”. The box needs free disk space for about twice the file's size while it imports it.
        Keep this page open until the upload finishes.
      </p>
      <form
        className="row"
        onSubmit={(e) => {
          e.preventDefault();
          start();
        }}
      >
        <input
          ref={input}
          type="file"
          accept=".gguf"
          aria-label="Model file"
          disabled={sent !== null}
          onChange={(e) => {
            const f = e.target.files?.[0] ?? null;
            setFile(f);
            if (f) setName(nameFromFile(f.name));
          }}
        />
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="name, e.g. acme-assistant:v1"
          aria-label="Model name"
          maxLength={200}
          disabled={sent !== null}
        />
        {sent === null ? (
          <button type="submit" disabled={!file || !name.trim()}>
            Upload
          </button>
        ) : (
          <button type="button" onClick={() => abort.current?.()}>
            Cancel
          </button>
        )}
      </form>
      {sent !== null && file && (
        <div className="job">
          <div className="job-head">
            <b>{name}</b>
            <span className="muted">
              Uploading · {file.size ? Math.round((sent / file.size) * 100) : 0}% of {bytes(file.size)}
            </span>
          </div>
          <progress value={sent} max={file.size} />
        </div>
      )}
      <ErrorNote error={error} />
    </section>
  );
}
