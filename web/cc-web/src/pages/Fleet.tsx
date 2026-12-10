import { useState } from "react";
import { api, type BoxRow } from "../api";
import { ErrorNote, Link, MACHINE_LABELS, Meter, StatePill, ago, bytes, usePoll } from "../ui";

type Filter = "all" | "attention" | "online" | "offline" | "installing";

const FILTERS: { id: Filter; label: string; test: (b: BoxRow) => boolean }[] = [
  { id: "all", label: "All", test: () => true },
  { id: "attention", label: "Needs attention", test: (b) => b.alerts.length > 0 },
  { id: "online", label: "Online", test: (b) => b.status === "ready" && b.connection === "online" },
  { id: "offline", label: "Offline", test: (b) => b.connection === "offline" },
  { id: "installing", label: "Not ready yet", test: (b) => ["pending", "installing", "failed"].includes(b.status) },
];

export function Fleet() {
  const [boxes, setBoxes] = useState<BoxRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [client, setClient] = useState<string>("");

  usePoll(() => api.boxes().then((b) => (setBoxes(b), setError(null)), (e: Error) => setError(e.message)), 15000);

  if (!boxes) return error ? <ErrorNote error={error} /> : <p className="muted">Loading…</p>;
  const unassigned = boxes.filter((b) => b.status === "unassigned");
  // Unassigned machines have their own list above: the counts and filters are about the rest.
  const assigned = boxes.filter((b) => b.status !== "unassigned");
  const clients = [...new Map(boxes.filter((b) => b.client).map((b) => [b.client!.id, b.client!.name]))];
  const rows = assigned
    .filter(FILTERS.find((f) => f.id === filter)!.test)
    .filter((b) => !client || String(b.client?.id) === client);
  const counts = {
    online: assigned.filter(FILTERS[2].test).length,
    offline: assigned.filter(FILTERS[3].test).length,
    alerts: assigned.filter(FILTERS[1].test).length,
  };

  return (
    <>
      <div className="page-head">
        <h1>Fleet</h1>
        <Link to="/new" className="button primary">
          New box
        </Link>
      </div>
      <ErrorNote error={error} />
      <p className="stats">
        <span>
          <b>{assigned.length}</b> {assigned.length === 1 ? "box" : "boxes"}
        </span>
        <span>
          <b>{counts.online}</b> online
        </span>
        <span>
          <b>{counts.offline}</b> offline
        </span>
        <span>
          <b>{counts.alerts}</b> need attention
        </span>
      </p>

      {unassigned.length > 0 && (
        <section className="card highlight">
          <h3>New machines, unassigned</h3>
          <p className="muted small-text">
            Installed from the generic USB. Assign each one to a client, using the assign code shown on the machine's
            screen.
          </p>
          <table>
            <tbody>
              {unassigned.map((b) => (
                <tr key={b.id}>
                  <td>
                    <Link to={`/boxes/${b.id}`}>{b.device_id.slice(0, 8)}</Link>
                  </td>
                  <td>{hardwareLine(b)}</td>
                  <td className="muted">seen {ago(b.last_seen_at)}</td>
                  <td className="right">
                    <Link to={`/boxes/${b.id}/edit`} className="button small primary">
                      Assign
                    </Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}

      <div className="filters">
        <div className="tabs">
          {FILTERS.map((f) => (
            <button key={f.id} type="button" className={filter === f.id ? "active" : ""} onClick={() => setFilter(f.id)}>
              {f.label}
            </button>
          ))}
        </div>
        <select value={client} onChange={(e) => setClient(e.target.value)} aria-label="Client">
          <option value="">All clients</option>
          {clients.map(([id, name]) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
        </select>
      </div>

      {rows.length === 0 ? (
        <p className="muted">{assigned.length ? "No boxes match." : "No boxes yet. Create one with New box."}</p>
      ) : (
        <div className="table-scroll">
          <table className="fleet">
            <thead>
              <tr>
                <th>Box</th>
                <th>State</th>
                <th>Version</th>
                <th>Hardware</th>
                <th>Default model</th>
                <th>CPU</th>
                <th>Memory</th>
                <th>GPU</th>
                <th>Disk</th>
                <th className="right">Requests/min</th>
                <th>Access</th>
                <th>Alerts</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((b) => {
                const s = b.summary;
                const live = b.connection === "online" && s;
                const perMin =
                  s?.requests.count !== undefined && s.requests.window_s
                    ? (s.requests.count * 60) / s.requests.window_s
                    : null;
                return (
                  <tr key={b.id} className={b.status === "revoked" ? "dim" : undefined}>
                    <td>
                      <Link to={`/boxes/${b.id}`}>
                        <b>{b.name ?? b.device_id.slice(0, 8)}</b>
                      </Link>
                      <div className="muted small-text">{b.client?.name}</div>
                    </td>
                    <td>
                      <StatePill box={b} />
                      <div className="muted small-text">{b.last_seen_at ? `seen ${ago(b.last_seen_at)}` : ""}</div>
                    </td>
                    <td className="small-text">{b.versions.release ?? (b.versions.boxd ? `boxd ${b.versions.boxd}` : "—")}</td>
                    <td className="small-text">{hardwareLine(b)}</td>
                    <td className="small-text">{s?.default_models.assistant ?? "—"}</td>
                    <td>{live ? <Meter value={s.cpu_percent} label="CPU" /> : <span className="muted">—</span>}</td>
                    <td>{live ? <Meter value={s.ram_percent} label="Memory" /> : <span className="muted">—</span>}</td>
                    <td>
                      {live ? <Meter value={s.gpu_percent ?? null} label="GPU" /> : <span className="muted">—</span>}
                    </td>
                    <td>{live ? <Meter value={s.disk_percent} label="Disk" /> : <span className="muted">—</span>}</td>
                    <td className="right small-text">
                      {live && perMin !== null ? (
                        <>
                          {perMin.toFixed(1)}
                          {s.requests.errors ? <span className="bad"> · {s.requests.errors} err</span> : null}
                        </>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="small-text">
                      {s ? (
                        <>
                          Tunnel {label(s.tunnel)}
                          <br />
                          Support {label(s.support_access)}
                        </>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td>
                      {b.alerts.map((a) => (
                        <div key={a.code} className={`alert ${a.level}`}>
                          {a.message}
                        </div>
                      ))}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function label(v: string): string {
  return v.replaceAll("_", " ");
}

export function hardwareLine(b: BoxRow): string {
  const hw = b.hardware;
  const machine = MACHINE_LABELS[b.machine_type] ?? b.machine_type;
  if (!hw) return machine;
  const gpu = hw.gpu_names.length ? hw.gpu_names[0] : "no GPU";
  const mem = `${bytes(hw.memory_bytes)} ${hw.memory_kind === "unified" ? "unified" : hw.memory_kind === "vram" ? "VRAM" : "RAM"}`;
  return `${machine} · ${gpu} · ${mem}`;
}
