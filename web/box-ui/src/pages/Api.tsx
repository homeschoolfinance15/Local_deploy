import { useCallback, useEffect, useState } from "react";
import { api, type AppRow } from "../api";
import { CodeBlock, CopyButton, ErrorNote, useAction } from "../ui";

const PRESETS: { id: string; label: string; help: string }[] = [
  {
    id: "hermes",
    label: "Hermes Agent",
    help: "In Hermes Agent's model settings, choose a custom OpenAI-compatible provider and paste the base URL and key below. Use the model name “assistant”.",
  },
  {
    id: "openclaw",
    label: "OpenClaw",
    help: "In OpenClaw's model provider settings, add an OpenAI-compatible provider with the base URL and key below. Use the model name “assistant”.",
  },
  {
    id: "other",
    label: "Other app",
    help: "In the app's settings, look for a custom OpenAI-compatible base URL (sometimes called “OpenAI API base” or “endpoint”). Paste the base URL and key below and use the model name “assistant”.",
  },
];
const presetLabel = (id: string) =>
  id === "open-webui" ? "Chat (built in)" : (PRESETS.find((p) => p.id === id)?.label ?? id);

export function ApiPage({ isAdmin }: { isAdmin: boolean }) {
  const baseUrl = `${window.location.origin}/v1`;
  return (
    <>
      <h1>API</h1>
      <p>
        Apps that support a custom <b>OpenAI-compatible base URL</b> can use this box as their
        AI provider. Each app gets its own key, so the box knows which app made each call.
      </p>
      <section className="card">
        <h3>Base URL</h3>
        <div className="row">
          <code className="big">{baseUrl}</code>
          <CopyButton text={baseUrl} />
        </div>
        <p className="muted small-text">
          The same for every app. Model names: <code>assistant</code> (the default chat model)
          and <code>embed</code> (the default embedding model).
        </p>
      </section>

      {isAdmin ? (
        <Apps baseUrl={baseUrl} />
      ) : (
        <p className="note">Ask an admin of this box for an API key for your app.</p>
      )}

      <Examples baseUrl={baseUrl} />
    </>
  );
}

function Apps({ baseUrl }: { baseUrl: string }) {
  const [apps, setApps] = useState<AppRow[]>([]);
  const [preset, setPreset] = useState("hermes");
  const [name, setName] = useState("");
  const [created, setCreated] = useState<{ app: AppRow; key: string } | null>(null);
  const { busy, error, run } = useAction();

  const load = useCallback(() => run(() => api.apps().then(setApps)), []);
  useEffect(() => {
    load();
  }, [load]);

  const chosen = PRESETS.find((p) => p.id === preset)!;
  const defaultName = preset === "other" ? "" : chosen.label;

  return (
    <section>
      <h2>Connect an app</h2>
      {created ? (
        <div className="card highlight">
          <h3>Key for {created.app.name}</h3>
          <p className="note warn">
            Copy this key now. It is shown only once; the box stores only a fingerprint of it.
          </p>
          <div className="row">
            <code className="big wrap">{created.key}</code>
            <CopyButton text={created.key} />
          </div>
          <p>{PRESETS.find((p) => p.id === created.app.preset)?.help}</p>
          <dl className="facts">
            <dt>Base URL</dt>
            <dd>
              <code>{baseUrl}</code> <CopyButton text={baseUrl} />
            </dd>
            <dt>Model</dt>
            <dd>
              <code>assistant</code>
            </dd>
          </dl>
          <button type="button" onClick={() => setCreated(null)}>
            Done
          </button>
        </div>
      ) : (
        <form
          className="card stack"
          onSubmit={async (e) => {
            e.preventDefault();
            const r = await run(() => api.createApp(name.trim() || defaultName, preset));
            if (r) {
              setCreated(r);
              setName("");
              load();
            }
          }}
        >
          <div className="presets">
            {PRESETS.map((p) => (
              <label key={p.id} className={`preset ${preset === p.id ? "active" : ""}`}>
                <input
                  type="radio"
                  name="preset"
                  value={p.id}
                  checked={preset === p.id}
                  onChange={() => setPreset(p.id)}
                />
                {p.label}
              </label>
            ))}
          </div>
          <label>
            App name <span className="muted">(shown in training data)</span>
            <input
              value={name}
              placeholder={defaultName || "e.g. My harness"}
              onChange={(e) => setName(e.target.value)}
              required={preset === "other"}
            />
          </label>
          <p className="muted small-text">
            Use one key per app. Sharing a key between apps mixes their recorded traffic.
          </p>
          <ErrorNote error={error} />
          <button type="submit" className="primary" disabled={busy}>
            Create key
          </button>
        </form>
      )}

      <h2>Apps</h2>
      <table>
        <thead>
          <tr>
            <th>App</th>
            <th>Type</th>
            <th>Key</th>
            <th>Status</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {apps.map((a) => (
            <AppRowView key={a.id} app={a} onChanged={load} />
          ))}
        </tbody>
      </table>
    </section>
  );
}

function AppRowView({ app, onChanged }: { app: AppRow; onChanged: () => void }) {
  const { error, run } = useAction();
  return (
    <tr className={app.disabled ? "dim" : undefined}>
      <td>
        {app.name}
        <ErrorNote error={error} />
      </td>
      <td>{presetLabel(app.preset)}</td>
      <td>
        <code>{app.key_prefix}…</code>
      </td>
      <td>{app.disabled ? <span className="badge plain">disabled</span> : <span className="badge good">active</span>}</td>
      <td className="right">
        {app.builtin ? (
          <span className="muted small-text">managed by the box</span>
        ) : (
          <>
            <button
              type="button"
              className="small"
              onClick={async () => {
                const name = prompt("New name for this app:", app.name);
                if (name && name.trim() !== app.name) {
                  await run(() => api.updateApp(app.id, { name: name.trim() }));
                  onChanged();
                }
              }}
            >
              Rename
            </button>{" "}
            <button
              type="button"
              className={`small ${app.disabled ? "" : "danger"}`}
              onClick={async () => {
                if (!app.disabled && !confirm(`Disable ${app.name}? Its key stops working.`)) return;
                await run(() => api.updateApp(app.id, { disabled: !app.disabled }));
                onChanged();
              }}
            >
              {app.disabled ? "Enable" : "Disable"}
            </button>
          </>
        )}
      </td>
    </tr>
  );
}

function Examples({ baseUrl }: { baseUrl: string }) {
  const [tab, setTab] = useState<"curl" | "python" | "js">("curl");
  const code = {
    curl: `curl ${baseUrl}/chat/completions \\
  -H "Authorization: Bearer $BOX_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "assistant", "messages": [{"role": "user", "content": "Hello!"}]}'`,
    python: `# pip install openai
from openai import OpenAI

client = OpenAI(base_url="${baseUrl}", api_key="YOUR_APP_KEY")
reply = client.chat.completions.create(
    model="assistant",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(reply.choices[0].message.content)`,
    js: `// npm install openai
import OpenAI from "openai";

const client = new OpenAI({ baseURL: "${baseUrl}", apiKey: "YOUR_APP_KEY" });
const reply = await client.chat.completions.create({
  model: "assistant",
  messages: [{ role: "user", content: "Hello!" }],
});
console.log(reply.choices[0].message.content);`,
  }[tab];

  return (
    <section>
      <h2>Examples</h2>
      <div className="tabs">
        {(["curl", "python", "js"] as const).map((t) => (
          <button
            key={t}
            type="button"
            className={tab === t ? "active" : ""}
            onClick={() => setTab(t)}
          >
            {t === "js" ? "JavaScript" : t === "python" ? "Python" : "curl"}
          </button>
        ))}
      </div>
      <CodeBlock code={code} />
      <h3>Optional headers</h3>
      <table>
        <tbody>
          <tr>
            <td>
              <code>X-Session-Id: &lt;id&gt;</code>
            </td>
            <td>Groups calls into one session (task or conversation) in training data.</td>
          </tr>
          <tr>
            <td>
              <code>X-Box-Agent: planner</code>
            </td>
            <td>Sub-label for a part of your app, shown as a sub-folder.</td>
          </tr>
          <tr>
            <td>
              <code>X-Box-Tags: a,b</code>
            </td>
            <td>Tags for filtering training data.</td>
          </tr>
        </tbody>
      </table>
      <p className="muted small-text">
        Every response has an <code>X-Box-Call-Id</code> header identifying the call.
      </p>
      <h3>Feedback</h3>
      <p>
        Apps can rate answers or send a corrected one. It shows up in Training data and replaces
        the original answer when you export for fine-tuning.
      </p>
      <CodeBlock
        code={`curl ${baseUrl}/box/feedback \\
  -H "Authorization: Bearer $BOX_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"call_id": "<X-Box-Call-Id>", "rating": 1, "correction": "A better answer"}'`}
      />
      <p className="muted small-text">
        <code>rating</code>: <code>1</code> (good) or <code>-1</code> (bad). <code>correction</code> is
        optional. Instead of <code>call_id</code> you can send <code>session_id</code> (your{" "}
        <code>X-Session-Id</code>); a correction then replaces the session's last answer.
      </p>
    </section>
  );
}
