import { useEffect, useState } from "react";
import { api, chatUrl, type BoxInfo, type Health, type Me, type MyItems } from "../api";
import { ErrorNote, Link, errorText } from "../ui";

/** Home for everyone: the assistants and forms their groups give them (SPEC §13.2). */
export function Home({ info, me }: { info: BoxInfo; me: Me }) {
  const [items, setItems] = useState<MyItems | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const isAdmin = me.role === "admin";
  const chat = info.flags.chat !== false;

  useEffect(() => {
    api.my().then(setItems, (e) => setError(errorText(e)));
    if (isAdmin) api.health().then(setHealth, () => setHealth(null));
  }, [isAdmin]);

  const assistants = chat ? (items?.assistants ?? []) : [];
  const forms = items?.forms ?? [];
  const nothing = items && !assistants.length && !forms.length && !(chat && items.plain_chat);

  return (
    <>
      <h1>My assistants</h1>
      <ErrorNote error={error} />
      {nothing && (
        <p className="note">
          Nothing here yet. Ask your admin to give you assistants.
          {isAdmin && (
            <>
              {" "}
              (You're the admin: make some on the <Link to="/assistants">Assistants</Link> and{" "}
              <Link to="/forms">Forms</Link> pages.)
            </>
          )}
        </p>
      )}

      {items && (assistants.length > 0 || (chat && items.plain_chat)) && (
        <section className="grid cards">
          {assistants.map((a) => (
            <a
              key={a.slug}
              className="card assistant-card"
              href={chatUrl(info, a.slug)}
              target="_blank"
              rel="noreferrer"
            >
              <h3>
                {a.name}
                {a.preview && <span className="badge plain">admin preview</span>}
              </h3>
              <p className="muted">{a.welcome || "Chat with this assistant."}</p>
              <span className="go">Open in Chat →</span>
            </a>
          ))}
          {chat && items.plain_chat && (
            <a className="card assistant-card" href={chatUrl(info)} target="_blank" rel="noreferrer">
              <h3>Chat</h3>
              <p className="muted">
                The full Chat: any question, your documents, workspace tools. Everything stays on this box.
              </p>
              <span className="go">Open Chat →</span>
            </a>
          )}
        </section>
      )}

      {forms.length > 0 && (
        <>
          <h2>Forms</h2>
          <section className="grid cards">
            {forms.map((f) => (
              <Link key={f.slug} to={`/forms/${f.slug}`} className="card assistant-card">
                <h3>
                  {f.name}
                  {f.preview && <span className="badge plain">admin preview</span>}
                </h3>
                <p className="muted">{f.description || "Fill in the form and get a result."}</p>
                <span className="go">Open form →</span>
              </Link>
            ))}
          </section>
        </>
      )}

      {isAdmin && (
        <>
          <h2>This box</h2>
          <section className="grid two">
            <div className="card">
              <h3>Use the box from your apps</h3>
              <p>Any app that lets you set a custom OpenAI-compatible base URL can use this box.</p>
              <Link to="/api">API and connection details →</Link>
            </div>
            <div className="card">
              <h3>Models</h3>
              <p>Install models, choose the default for Chat and apps, see what's loaded.</p>
              <Link to="/models">Manage models →</Link>
            </div>
          </section>
          <dl className="facts">
            <dt>Software</dt>
            <dd>
              v{info.version}
              {info.dev && " (dev mode)"}
            </dd>
            <dt>AI engine</dt>
            <dd className={health?.engine.ok ? "ok" : "bad"}>
              {!health
                ? "checking…"
                : health.engine.ok
                  ? `running (v${health.engine.version})`
                  : `not running: ${health.engine.error}`}
            </dd>
          </dl>
        </>
      )}
    </>
  );
}
