import { useEffect, useState } from "react";
import { api, type BoxRow, type Client } from "../api";
import { ErrorNote, Link, StatePill, ago, navigate, useAction } from "../ui";
import { hardwareLine } from "./Fleet";

export function Clients() {
  const [clients, setClients] = useState<Client[] | null>(null);
  const [name, setName] = useState("");
  const [loadError, setLoadError] = useState<string | null>(null);
  const { busy, error, run } = useAction();
  const load = () => api.clients().then(setClients, (e: Error) => setLoadError(`Couldn't load the clients: ${e.message}`));
  useEffect(() => {
    load();
  }, []);

  return (
    <>
      <h1>Clients</h1>
      <form
        className="row"
        onSubmit={async (e) => {
          e.preventDefault();
          const c = await run(() => api.addClient({ name }));
          if (c) navigate(`/clients/${c.id}`);
        }}
      >
        <input placeholder="New client's name" value={name} onChange={(e) => setName(e.target.value)} required />
        <button className="button" disabled={busy}>
          Add client
        </button>
      </form>
      <ErrorNote error={error ?? loadError} />
      {!clients && !loadError && <p className="muted">Loading…</p>}
      {clients && clients.length === 0 && <p className="muted">No clients yet.</p>}
      {clients && clients.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Client</th>
              <th>Contact</th>
              <th className="right">Boxes</th>
            </tr>
          </thead>
          <tbody>
            {clients.map((c) => (
              <tr key={c.id}>
                <td>
                  <Link to={`/clients/${c.id}`}>{c.name}</Link>
                </td>
                <td className="small-text">{[c.contact_name, c.contact_email].filter(Boolean).join(" · ") || "—"}</td>
                <td className="right">{c.box_count}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}

export function ClientDetail({ id }: { id: number }) {
  const [client, setClient] = useState<Client | null>(null);
  const [draft, setDraft] = useState<Client | null>(null);
  const [boxes, setBoxes] = useState<BoxRow[]>([]);
  const [flags, setFlags] = useState<Record<string, string>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const { busy, error, run } = useAction();
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    api.client(id).then(
      (c) => (setClient(c), setDraft(c)),
      (e: Error) => setLoadError(`Couldn't load this client: ${e.message}`),
    );
    api.boxes(id).then(setBoxes, () => undefined);
    api.wizardOptions().then((o) => setFlags(o.flags), () => undefined);
  }, [id]);
  if (!client || !draft) return loadError ? <ErrorNote error={loadError} /> : <p className="muted">Loading…</p>;
  const edit = (patch: Partial<Client>) => (setDraft({ ...draft, ...patch }), setSaved(false));

  return (
    <>
      <div className="page-head">
        <h1>{client.name}</h1>
        <Link to={`/new?client=${client.id}`} className="button primary">
          New box
        </Link>
      </div>

      <section>
        <h2>Boxes</h2>
        {boxes.length === 0 ? (
          <p className="muted">No boxes yet.</p>
        ) : (
          <table>
            <tbody>
              {boxes.map((b) => (
                <tr key={b.id}>
                  <td>
                    <Link to={`/boxes/${b.id}`}>{b.name ?? b.device_id.slice(0, 8)}</Link>
                  </td>
                  <td>
                    <StatePill box={b} />
                  </td>
                  <td className="small-text">{hardwareLine(b)}</td>
                  <td className="small-text">
                    support access {(b.summary?.support_access ?? "unknown").replaceAll("_", " ")} · seen{" "}
                    {ago(b.last_seen_at)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <form
        className="stack narrow-wide"
        onSubmit={async (e) => {
          e.preventDefault();
          const c = await run(() => api.updateClient(id, draft));
          if (c) {
            setClient(c);
            setDraft(c);
            setSaved(true);
          }
        }}
      >
        <h2>Details</h2>
        <label>
          Name
          <input value={draft.name} onChange={(e) => edit({ name: e.target.value })} required />
        </label>
        <div className="grid two">
          <label className="stack">
            Contact name
            <input value={draft.contact_name} onChange={(e) => edit({ contact_name: e.target.value })} />
          </label>
          <label className="stack">
            Contact email
            <input type="email" value={draft.contact_email} onChange={(e) => edit({ contact_email: e.target.value })} />
          </label>
        </div>
        <label>
          Notes
          <textarea rows={4} value={draft.notes} onChange={(e) => edit({ notes: e.target.value })} />
        </label>
        <fieldset>
          <legend>Feature flags for all of this client's boxes</legend>
          <p className="muted small-text">A box's own flags (in its configuration) override these.</p>
          {Object.entries(flags).map(([flag, description]) => (
            <label key={flag} className="check">
              <input
                type="checkbox"
                checked={draft.flags[flag] !== false}
                onChange={(e) => edit({ flags: { ...draft.flags, [flag]: e.target.checked } })}
              />
              {description}
            </label>
          ))}
        </fieldset>
        <ErrorNote error={error} />
        <div className="row">
          <button className="button primary" disabled={busy}>
            Save
          </button>
          {saved && <span className="muted small-text">Saved</span>}
          {boxes.length === 0 && (
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={async () => {
                if (confirm(`Delete ${client.name}?`) && (await run(() => api.deleteClient(id)))) navigate("/clients");
              }}
            >
              Delete client
            </button>
          )}
        </div>
      </form>
    </>
  );
}
