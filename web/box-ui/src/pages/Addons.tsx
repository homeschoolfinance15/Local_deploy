import { useCallback, useEffect, useState } from "react";
import { addonIconUrl, addonUrl, api, type Addon, type Group } from "../api";
import { ErrorNote, Link, errorText, useAction } from "../ui";
import { GroupChecks, groupNames } from "./Assistants";

const STATUS: Record<Addon["status"], { label: string; className: string }> = {
  running: { label: "running", className: "badge good" },
  installing: { label: "installing", className: "badge plain" },
  updating: { label: "updating", className: "badge plain" },
  stopped: { label: "stopped", className: "badge plain" },
  failed: { label: "failed", className: "badge fit-wont_fit" },
};

/** Admins: every add-on on the box (SPEC §19.2). Installing and removing are done with
 * `boxctl addon` over SSH or from the Command Center; here admins choose who may use
 * each one, read its logs, restart it, or turn it off. */
export function Addons() {
  const [list, setList] = useState<Addon[] | null>(null);
  const [groups, setGroups] = useState<Group[]>([]);
  const [editing, setEditing] = useState<{ id: string; group_ids: number[] } | null>(null);
  const [logsOf, setLogsOf] = useState<Addon | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const { busy, error, setError, run } = useAction();

  const load = useCallback(
    () =>
      run(async () => {
        const [a, g] = await Promise.all([api.addons(), api.groups()]);
        setList(a);
        setGroups(g);
      }),
    [],
  );
  useEffect(() => {
    load();
  }, [load]);

  async function act(what: () => Promise<{ message: string }>) {
    setMessage(null);
    const r = await run(what);
    if (r) setMessage(r.message);
    load();
  }

  return (
    <>
      <h1>Add-ons</h1>
      <p className="muted">
        Apps installed on this box. Each opens on its own address, behind the box login, for the
        groups you choose (admins can open all of them). People find theirs on their home page.
      </p>
      <ErrorNote error={error} />
      {message && <p className="note ok">{message}</p>}
      {list === null && !error && <p className="muted">Loading…</p>}
      {list?.length === 0 && (
        <p className="muted">
          No add-ons yet. They are installed from your Command Center, or over SSH with{" "}
          <code>sudo boxctl addon install &lt;folder or .boxaddon file&gt;</code>.
        </p>
      )}

      {editing && (
        <div className="card editor">
          <h3>Who can use {list?.find((a) => a.id === editing.id)?.name}</h3>
          <p className="muted small-text">Admins can always use it. With no group chosen, only admins can.</p>
          <GroupChecks
            groups={groups}
            value={editing.group_ids}
            onChange={(group_ids) => setEditing({ ...editing, group_ids })}
          />
          <div className="row">
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={async () => {
                if (await run(() => api.setAddonGroups(editing.id, editing.group_ids))) {
                  setEditing(null);
                  load();
                }
              }}
            >
              Save
            </button>
            <button type="button" onClick={() => setEditing(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {logsOf && <Logs addon={logsOf} onClose={() => setLogsOf(null)} />}

      {list && list.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Add-on</th>
              <th>Status</th>
              <th>Installed by</th>
              <th>Who can use it</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {list.map((a) => (
              <tr key={a.id} className={a.enabled ? undefined : "dim"}>
                <td>
                  <div className="addon-name">
                    {a.has_icon && <img className="addon-icon small" src={addonIconUrl(a.id)} alt="" />}
                    <span>
                      <b>{a.name}</b> <span className="muted">v{a.version}</span>
                      {a.summary && <div className="muted small-text">{a.summary}</div>}
                    </span>
                  </div>
                </td>
                <td>
                  {a.enabled ? (
                    <span className={STATUS[a.status].className}>{STATUS[a.status].label}</span>
                  ) : (
                    <span className="badge plain">turned off</span>
                  )}
                  {a.status_message && <div className="muted small-text">{a.status_message}</div>}
                  {Object.keys(a.services).length > 1 && (
                    <div className="muted small-text">
                      {Object.entries(a.services)
                        .map(([s, st]) => `${s}: ${st}`)
                        .join(", ")}
                    </div>
                  )}
                </td>
                <td>
                  {a.source === "cc" ? "Command Center" : "Installed on the box"}
                  {a.source === "cc" && <div className="muted small-text">Managed by your Command Center</div>}
                </td>
                <td>
                  {a.port === null ? (
                    <span className="muted">runs in the background</span>
                  ) : (
                    <>
                      {groupNames(groups, a.group_ids)}{" "}
                      <button
                        type="button"
                        className="small link"
                        onClick={() => {
                          setError(null);
                          setEditing({ id: a.id, group_ids: a.group_ids });
                        }}
                      >
                        Change
                      </button>
                    </>
                  )}
                </td>
                <td className="right nowrap">
                  {a.port !== null && a.enabled && a.status === "running" && (
                    <a className="button small" href={addonUrl(a.port)} target="_blank" rel="noreferrer">
                      Open
                    </a>
                  )}{" "}
                  <button type="button" className="small" onClick={() => setLogsOf(a)}>
                    Logs
                  </button>{" "}
                  {a.enabled && (
                    <button
                      type="button"
                      className="small"
                      disabled={busy}
                      onClick={() => act(() => api.restartAddon(a.id))}
                    >
                      Restart
                    </button>
                  )}{" "}
                  <button
                    type="button"
                    className="small"
                    disabled={busy}
                    onClick={() => {
                      if (a.enabled && !confirm(`Turn off "${a.name}"? It stops and its tile disappears; its data is kept.`))
                        return;
                      act(() => api.setAddonEnabled(a.id, !a.enabled));
                    }}
                  >
                    {a.enabled ? "Turn off" : "Turn on"}
                  </button>
                  {a.source === "local" && (
                    <div className="muted small-text">
                      Remove over SSH: <code>sudo boxctl addon remove {a.id}</code>
                    </div>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="muted small-text">
        Each add-on also gets its own key to the box's AI; its calls show in{" "}
        <Link to="/training">Training data</Link> under its name.
      </p>
    </>
  );
}

/** The last 200 lines of each of the add-on's services. */
function Logs({ addon, onClose }: { addon: Addon; onClose: () => void }) {
  const [logs, setLogs] = useState<Record<string, string> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [service, setService] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    api.addonLogs(addon.id).then(
      (r) => {
        setLogs(r.services);
        setService((s) => (s && s in r.services ? s : (Object.keys(r.services)[0] ?? null)));
      },
      (e) => setError(errorText(e)),
    );
  }, [addon.id]);
  useEffect(() => {
    load();
  }, [load]);

  const names = logs ? Object.keys(logs) : [];
  return (
    <div className="card editor">
      <div className="card-head">
        <h3>Logs: {addon.name}</h3>
        <span className="row">
          <button type="button" className="small" onClick={load}>
            Refresh
          </button>
          <button type="button" className="small" onClick={onClose}>
            Close
          </button>
        </span>
      </div>
      <ErrorNote error={error} />
      {names.length > 1 && (
        <div className="row">
          {names.map((n) => (
            <button key={n} type="button" className={n === service ? "small primary" : "small"} onClick={() => setService(n)}>
              {n}
            </button>
          ))}
        </div>
      )}
      {logs && service && <pre className="logs">{logs[service] || "(nothing logged yet)"}</pre>}
      {logs && !names.length && <p className="muted">No logs.</p>}
    </div>
  );
}
