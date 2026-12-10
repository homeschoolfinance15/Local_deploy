import { useState } from "react";
import { api, type Release, type Releases as ReleasesInfo, type Stage } from "../api";
import { ErrorNote, ago, useAction, usePoll, when } from "../ui";

const STAGES: { stage: Stage; label: string }[] = [
  { stage: "none", label: "Not rolled out" },
  { stage: "lab", label: "Lab boxes" },
  { stage: "beta", label: "Lab + beta" },
  { stage: "stable", label: "Everyone" },
];
const NEXT: Partial<Record<Stage, Stage>> = { none: "lab", lab: "beta", beta: "stable" };

/** Releases (SPEC §11.4): signed releases imported from GitHub, rolled out in stages. */
export function Releases() {
  const [info, setInfo] = useState<ReleasesInfo | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const [result, setResult] = useState<string | null>(null);
  const { busy, error, run } = useAction();
  const load = () =>
    api.releases().then(
      (r) => (setInfo(r), setLoadError(null)),
      (e: Error) => setLoadError(e.message),
    );
  usePoll(load, 30000);

  const change = async (rel: Release, c: { stage?: Stage; withdrawn?: boolean }, ask?: string) => {
    if (ask && !confirm(ask)) return;
    if (await run(() => api.setRelease(rel.version, c))) load();
  };

  return (
    <>
      <h1>Releases</h1>
      <p className="muted">
        Releases are built and signed by CI and published on GitHub
        {info?.repo ? (
          <>
            {" "}
            (<code>{info.repo}</code>)
          </>
        ) : (
          " (no repository set: CC_RELEASE_REPO)"
        )}
        . The Command Center imports them every 30 minutes and keeps only those signed with a trusted key
        {info && info.keys.length > 0 ? ` (${info.keys.join(", ")})` : ""}. Boxes check every signature again.
      </p>
      <div className="actions">
        <button
          type="button"
          className="button primary"
          disabled={busy || !info?.repo}
          onClick={async () => {
            const r = await run(() => api.checkReleases());
            if (r) {
              const skipped = r.skipped.map((s) => `${s.tag}: ${s.reason}`).join("; ");
              setResult(
                (r.imported.length ? `Imported ${r.imported.join(", ")}.` : "Nothing new.") +
                  (skipped ? ` Skipped: ${skipped}` : ""),
              );
              load();
            }
          }}
        >
          Check GitHub now
        </button>
        <form
          className="row grow"
          onSubmit={async (e) => {
            e.preventDefault();
            const r = await run(() => api.importRelease(url));
            if (r) {
              setResult(`Imported ${r.version}.`);
              setUrl("");
              load();
            }
          }}
        >
          <input
            placeholder="…or a manifest.json URL (signature next to it)"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            required
            aria-label="Manifest URL"
          />
          <button className="button" disabled={busy}>
            Import
          </button>
        </form>
      </div>
      {result && <p className="note ok">{result}</p>}
      <ErrorNote error={error ?? loadError} />

      {info && (
        <p>
          Boxes follow their update channel: <b>stable</b> → {info.channels.stable ?? "none yet"} · <b>beta</b> →{" "}
          {info.channels.beta ?? "none yet"} · <b>lab</b> → {info.channels.lab ?? "none yet"}. A box only moves to a
          newer release, inside its update window (or right away with “Update now” on its page).
        </p>
      )}
      {info && info.releases.length === 0 && <p className="muted">No releases imported yet.</p>}
      {info && info.releases.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Release</th>
              <th>Rolled out to</th>
              <th className="right">Boxes on it</th>
              <th className="right">Failed</th>
              <th>Components</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {info.releases.map((r) => (
              <tr key={r.version} className={r.withdrawn ? "muted" : undefined}>
                <td>
                  <b>{r.version}</b> {r.prerelease && <span className="badge">pre-release</span>}
                  {r.withdrawn && <span className="badge">withdrawn</span>}
                  <div className="small-text muted" title={when(r.published_at ?? r.imported_at)}>
                    {ago(r.published_at ?? r.imported_at)} · key {r.key_id}
                  </div>
                  {r.notes && (
                    <details>
                      <summary className="small-text">Notes</summary>
                      <div className="release-notes small-text">{r.notes}</div>
                    </details>
                  )}
                </td>
                <td>
                  {r.withdrawn ? (
                    "—"
                  ) : (
                    <select
                      value={r.stage}
                      disabled={busy}
                      onChange={(e) => change(r, { stage: e.target.value as Stage })}
                    >
                      {STAGES.map((s) => (
                        <option key={s.stage} value={s.stage}>
                          {s.label}
                        </option>
                      ))}
                    </select>
                  )}
                </td>
                <td className="right">{r.boxes_on}</td>
                <td className={`right${r.boxes_failing ? " bad" : ""}`}>{r.boxes_failing}</td>
                <td className="small-text">
                  {Object.entries(r.components)
                    .map(([c, v]) => `${c} ${v.join("/")}`)
                    .join(" · ")}
                </td>
                <td className="right">
                  {!r.withdrawn && NEXT[r.stage] && (
                    <button
                      type="button"
                      className="small"
                      disabled={busy}
                      onClick={() =>
                        change(
                          r,
                          { stage: NEXT[r.stage] },
                          `Roll ${r.version} out to ${STAGES.find((s) => s.stage === NEXT[r.stage])?.label.toLowerCase()}?`,
                        )
                      }
                    >
                      Promote
                    </button>
                  )}{" "}
                  <button
                    type="button"
                    className={`small${r.withdrawn ? "" : " danger"}`}
                    disabled={busy}
                    onClick={() =>
                      r.withdrawn
                        ? change(r, { withdrawn: false })
                        : change(
                            r,
                            { withdrawn: true },
                            `Withdraw ${r.version}? No box will be sent to it any more (boxes already on it stay: boxes never downgrade).`,
                          )
                    }
                  >
                    {r.withdrawn ? "Restore" : "Withdraw"}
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
