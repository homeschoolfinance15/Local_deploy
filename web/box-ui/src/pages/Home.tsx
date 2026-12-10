import { useEffect, useState } from "react";
import { addonIconUrl, addonUrl, api, chatUrl, type BoxInfo, type Health, type Me, type MyItems } from "../api";
import { ErrorNote, Link, errorText } from "../ui";

/** Home for everyone: the assistants and add-ons their groups give them (SPEC §13.2, §19.2). */
export function Home({ info, me }: { info: BoxInfo; me: Me }) {
  const [items, setItems] = useState<MyItems | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [health, setHealth] = useState<Health | "unreachable" | null>(null);
  const isAdmin = me.role === "admin";
  const chat = info.flags.chat !== false;

  useEffect(() => {
    api.my().then(setItems, (e) => setError(errorText(e)));
    if (isAdmin) api.health().then(setHealth, () => setHealth("unreachable"));
  }, [isAdmin]);

  const assistants = chat ? (items?.assistants ?? []) : [];
  const addons = items?.addons ?? [];
  const nothing = items && !assistants.length && !addons.length && !(chat && items.plain_chat);

  return (
    <>
      <h1>Home</h1>
      <ErrorNote error={error} />
      {!items && !error && <p className="muted">Loading…</p>}
      {nothing && !chat && <p className="note">Chat is turned off on this box, and no apps are shared with you yet.</p>}
      {nothing && chat && (
        <p className="note">
          Nothing here yet. Ask your admin to give you assistants or apps.
          {isAdmin && (
            <>
              {" "}
              (You're the admin: make some on the <Link to="/assistants">Assistants</Link> page.)
            </>
          )}
        </p>
      )}

      {items && (assistants.length > 0 || addons.length > 0 || (chat && items.plain_chat)) && (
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
          {addons.map((a) =>
            a.running ? (
              <a key={a.id} className="card assistant-card addon-card" href={addonUrl(a.port)} target="_blank" rel="noreferrer">
                <AddonTitle tile={a} />
                <p className="muted">{a.summary || "An app on this box."}</p>
                <span className="go">Open →</span>
              </a>
            ) : (
              <div key={a.id} className="card addon-card off">
                <AddonTitle tile={a} />
                <p className="muted">{a.summary || "An app on this box."}</p>
                <span className="muted">Not running right now{isAdmin && <> (see <Link to="/addons">Add-ons</Link>)</>}</span>
              </div>
            ),
          )}
        </section>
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
            {!health ? (
              <dd className="muted">checking…</dd>
            ) : health === "unreachable" ? (
              <dd className="bad">couldn't check (the box didn't answer)</dd>
            ) : health.engine.ok ? (
              <dd className="ok">running (v{health.engine.version})</dd>
            ) : (
              <dd className="bad">not running: {health.engine.error}</dd>
            )}
          </dl>
        </>
      )}
    </>
  );
}

function AddonTitle({ tile }: { tile: MyItems["addons"][number] }) {
  return (
    <h3 className="addon-name">
      {tile.has_icon && <img className="addon-icon" src={addonIconUrl(tile.id)} alt="" />}
      <span>
        {tile.name}
        {tile.preview && <span className="badge plain">admin preview</span>}
      </span>
    </h3>
  );
}
