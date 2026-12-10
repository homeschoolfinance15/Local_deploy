import { useEffect, useState } from "react";
import {
  api,
  type BoxDetail as Box,
  type BoxEvent,
  type BoxUpdate,
  type MachineType,
  type Metrics,
  type Release,
} from "../api";
import {
  CodeBlock,
  ErrorNote,
  LineChart,
  Link,
  MACHINE_LABELS,
  StatePill,
  ago,
  bytes,
  duration,
  navigate,
  useAction,
  usePoll,
  when,
} from "../ui";

export function BoxDetail({ id }: { id: number }) {
  const [box, setBox] = useState<Box | null>(null);
  const [events, setEvents] = useState<BoxEvent[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const { busy, error, run } = useAction();

  const load = () =>
    Promise.all([api.box(id), api.events(id)]).then(
      ([b, e]) => (setBox(b), setEvents(e), setLoadError(null)),
      (e: Error) => setLoadError(e.message),
    );
  // Fast refresh while installing (live progress), slower otherwise.
  const installing = box && ["pending", "installing"].includes(box.status);
  usePoll(load, installing ? 4000 : 20000, [id, installing]);

  if (!box) return loadError ? <ErrorNote error={loadError} /> : <p className="muted">Loading…</p>;
  const title = box.name ?? `Unassigned machine ${box.device_id.slice(0, 8)}`;

  return (
    <>
      <div className="page-head">
        <div>
          <h1>{title}</h1>
          <p className="muted">
            {box.client ? <Link to={`/clients/${box.client.id}`}>{box.client.name}</Link> : "No client yet"} ·{" "}
            {MACHINE_LABELS[box.machine_type] ?? box.machine_type} · {box.name ? `${box.name}.local` : box.hostname || "—"}
          </p>
        </div>
        <StatePill box={box} />
      </div>

      <div className="actions">
        {box.status === "unassigned" ? (
          <Link to={`/boxes/${id}/edit`} className="button primary">
            Assign to a client
          </Link>
        ) : (
          box.status !== "revoked" && (
            <Link to={`/boxes/${id}/edit`} className="button">
              Edit configuration
            </Link>
          )
        )}
        {box.config && (
          <Link to={`/boxes/${id}/card`} className="button">
            Setup card
          </Link>
        )}
        {box.config && box.client && (
          <button
            type="button"
            disabled={busy}
            onClick={async () => {
              const msg = box.enrolled_at
                ? "Make a new claim code? Use it to reinstall or re-enroll this box."
                : "Make a new claim code? The current one stops working.";
              if (confirm(msg) && (await run(() => api.newClaimCode(id)))) load();
            }}
          >
            New claim code
          </button>
        )}
        {box.status !== "revoked" && box.enrolled_at && (
          <button
            type="button"
            className="danger"
            disabled={busy}
            onClick={async () => {
              if (
                confirm(
                  `Revoke ${title}'s device token? It stops reporting and syncing until you re-enroll it with a new claim code.`,
                ) &&
                (await run(() => api.revoke(id)))
              )
                load();
            }}
          >
            Revoke
          </button>
        )}
        {(!box.enrolled_at || box.status === "revoked") && (
          <button
            type="button"
            className="danger"
            disabled={busy}
            onClick={async () => {
              if (confirm(`Delete ${title}? Its configuration and history are removed.`)) {
                if (await run(() => api.deleteBox(id))) navigate("/");
              }
            }}
          >
            Delete
          </button>
        )}
      </div>
      <ErrorNote error={error ?? loadError} />
      {box.status === "unassigned" && (
        <p className="note">
          To assign this machine you need its assign code: it's shown on the machine's screen (and in the install
          output).
        </p>
      )}

      {box.alerts.map((a) => (
        <p key={a.code} className={`note ${a.level === "error" ? "bad" : "warn"}`}>
          {a.message}
        </p>
      ))}

      {box.claim_code && <InstallInstructions box={box} />}
      {(box.install_steps.length > 0 || box.status === "installing") && <InstallProgress box={box} />}
      {box.enrolled_at && <Health box={box} />}
      {box.enrolled_at && box.status !== "revoked" && <Updates id={id} onChange={load} />}

      <div className="grid two">
        <section>
          <h2>Hardware</h2>
          <HardwareFacts box={box} />
        </section>
        <section>
          <h2>Configuration</h2>
          <ConfigFacts box={box} />
        </section>
      </div>

      <Notes box={box} />

      <section>
        <h2>Timeline</h2>
        <ul className="timeline">
          {events.map((e, i) => (
            <li key={i}>
              <span className="muted small-text">{when(e.at)}</span> <b>{e.kind.replaceAll("_", " ")}</b>{" "}
              {e.message}
              {e.operator && <span className="muted"> · {e.operator}</span>}
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}

const REPORT_LABELS: Record<string, string> = {
  downloading: "downloading",
  applying: "applying",
  ok: "updated",
  failed: "failed (nothing changed)",
  rolled_back: "rolled back",
};

/** Updates (SPEC §11.4): current and target release, pin, "Update now", the latest attempt. */
function Updates({ id, onChange }: { id: number; onChange: () => void }) {
  const [info, setInfo] = useState<BoxUpdate | null>(null);
  const [releases, setReleases] = useState<Release[]>([]);
  const { busy, error, run } = useAction();
  const load = () => {
    api.boxUpdate(id).then(setInfo, () => undefined);
    api.releases().then((r) => setReleases(r.releases.filter((x) => !x.withdrawn)), () => undefined);
  };
  usePoll(load, 20000, [id]);
  if (!info) return null;
  const rep = info.report;
  const pending = info.target && info.target !== info.current;

  return (
    <section>
      <h2>Updates</h2>
      <dl className="facts">
        <dt>Release</dt>
        <dd>{info.current ?? "unknown"}</dd>
        <dt>Target</dt>
        <dd>
          {info.target ?? "none"}
          {pending ? <span className="muted"> (next check-in{info.update_now ? ", now" : ", in its window"})</span> : null}
        </dd>
        <dt>Channel</dt>
        <dd>
          {info.channel} · window {info.window.start}–{info.window.end} {info.window.timezone}
        </dd>
        <dt>Pin</dt>
        <dd>
          <select
            value={info.pin ?? ""}
            disabled={busy}
            onChange={async (e) => {
              const r = await run(() => api.setPin(id, e.target.value || null));
              if (r) (setInfo(r), onChange());
            }}
          >
            <option value="">Follow the {info.channel} channel</option>
            {releases.map((r) => (
              <option key={r.version} value={r.version}>
                Stay on / go to {r.version}
              </option>
            ))}
          </select>
        </dd>
        {rep && (
          <>
            <dt>Last attempt</dt>
            <dd className={info.failed ? "bad" : undefined}>
              {rep.release}: {REPORT_LABELS[rep.state] ?? rep.state} {ago(rep.at)}
              {rep.message && <div className="small-text muted">{rep.message}</div>}
            </dd>
          </>
        )}
      </dl>
      {pending && !info.update_now && (
        <button
          type="button"
          disabled={busy}
          onClick={async () => {
            if (
              confirm(
                `Update to ${info.target} at the box's next check-in (within 15 minutes), outside its update window? Chat and the API stop for a minute or two.`,
              )
            ) {
              const r = await run(() => api.updateNow(id));
              if (r) (setInfo(r), onChange());
            }
          }}
        >
          Update now
        </button>
      )}
      <ErrorNote error={error} />
    </section>
  );
}

const MACHINE_STEPS: Record<MachineType, string[]> = {
  dgx_spark: [
    "Finish NVIDIA's first-boot setup on the DGX Spark (keep DGX OS).",
    "Connect it to the internet (Ethernet recommended) and open Terminal.",
    "Paste the install command below and press Enter.",
  ],
  mac: [
    "Finish Apple's setup screens and sign in with a local admin account.",
    "Connect it to the internet and open Terminal.",
    "Paste the install command below and press Enter.",
  ],
  custom_pc: [
    "Bench checklist: in the BIOS set “Restore on AC power loss” to Power On.",
    "Boot the generic Ubuntu USB: it installs unattended, then the machine appears under “New machines, unassigned” on the Fleet page. Assign it to this box's client from there (the claim code isn't needed).",
    "Or install Ubuntu Server 24.04 by hand, then paste the install command below.",
  ],
};

function InstallInstructions({ box }: { box: Box }) {
  const cc = box.claim_code!;
  return (
    <section className="card">
      <div className="card-head">
        <h3>Install</h3>
        <span className="muted small-text">claim code expires {when(cc.expires_at)}</span>
      </div>
      <p>
        Claim code <code className="big">{cc.code}</code>
      </p>
      <ol>
        {MACHINE_STEPS[box.machine_type].map((s) => (
          <li key={s}>{s}</li>
        ))}
      </ol>
      <CodeBlock code={cc.install_command} />
      <p className="muted small-text">
        The install shows its progress here. Single use: once the machine enrolls, the code stops working.
      </p>
    </section>
  );
}

function InstallProgress({ box }: { box: Box }) {
  const result =
    box.install_result === "ready"
      ? "✅ Ready to ship"
      : box.install_result === "ready_with_warnings"
        ? "⚠️ Ready with warnings"
        : box.install_result === "failed"
          ? "Install failed"
          : "Installing…";
  return (
    <section>
      <h2>Install progress</h2>
      <p>
        <b>{result}</b>
      </p>
      {box.install_steps.length === 0 ? (
        <p className="muted">Enrolled. Waiting for the installer's first step…</p>
      ) : (
        <ol className="install-steps">
          {box.install_steps.map((s) => (
            <li key={s.step} className={s.status}>
              <span className="step-icon" aria-hidden>
                {{ running: "…", ok: "✓", warning: "!", failed: "✗", skipped: "–" }[s.status]}
              </span>
              <b>{s.step}</b> <span className="muted">{s.status}</span>
              {s.message && <div className="small-text">{s.message}</div>}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

function Health({ box }: { box: Box }) {
  const [hours, setHours] = useState(24);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  useEffect(() => {
    let stale = false; // switching 24 h ↔ 7 d: a slower older response must not win
    api.metrics(box.id, hours).then((m) => stale || setMetrics(m), () => undefined);
    return () => {
      stale = true;
    };
  }, [box.id, hours, box.last_heartbeat_at]);
  const s = box.summary;
  const hb = box.latest_heartbeat;

  return (
    <section>
      <div className="section-head">
        <h2>Health</h2>
        <div className="tabs">
          {[24, 24 * 7].map((h) => (
            <button key={h} type="button" className={hours === h ? "active" : ""} onClick={() => setHours(h)}>
              {h === 24 ? "24 hours" : "7 days"}
            </button>
          ))}
        </div>
      </div>
      {box.metrics_enabled === false && (
        <p className="note">
          The client turned off health sharing. The box still checks in (last {ago(box.last_seen_at)}), but sends no
          numbers.
        </p>
      )}
      {metrics && (
        <div className="charts">
          {(
            [
              ["CPU", "cpu"],
              ["Memory", "ram"],
              ["GPU", "gpu"],
              ["Disk", "disk"],
            ] as const
          ).map(([title, key]) => (
            <LineChart
              key={key}
              title={title}
              max={100}
              start={metrics.start}
              end={metrics.end}
              points={metrics.points.map((p) => ({ t: p.t, v: p[key] }))}
            />
          ))}
          <LineChart
            title={`Requests per ${metrics.bucket_s >= 3600 ? `${metrics.bucket_s / 3600} h` : `${metrics.bucket_s / 60} min`}`}
            unit=""
            start={metrics.start}
            end={metrics.end}
            points={metrics.points.map((p) => ({ t: p.t, v: p.requests }))}
          />
          <LineChart
            title="Slowest answers (p95)"
            unit=" ms"
            start={metrics.start}
            end={metrics.end}
            points={metrics.points.map((p) => ({ t: p.t, v: p.p95_ms }))}
          />
        </div>
      )}
      {s && hb && (
        <dl className="facts">
          <dt>Last report</dt>
          <dd>{ago(box.last_heartbeat_at)}</dd>
          <dt>Default models</dt>
          <dd>
            {Object.entries(s.default_models)
              .map(([alias, model]) => `${alias} → ${model}`)
              .join(", ") || "—"}
          </dd>
          <dt>Loaded now</dt>
          <dd>{s.loaded_models.join(", ") || "none"}</dd>
          <dt>Installed models</dt>
          <dd>{hb.installed_models}</dd>
          <dt>AI engine</dt>
          <dd>{hb.engine_ok ? `Ollama ${hb.engine_version ?? ""}` : <span className="bad">down: {hb.engine_error}</span>}</dd>
          <dt>Traffic (last report)</dt>
          <dd>
            {s.requests.count ?? 0} requests, {s.requests.errors ?? 0} errors
            {s.requests.p50_ms != null && ` · median ${s.requests.p50_ms} ms, p95 ${s.requests.p95_ms} ms`}
          </dd>
          <dt>Training data on the box</dt>
          <dd>{bytes(s.trace_storage_bytes)}</dd>
          <dt>LAN address</dt>
          <dd>{s.lan_ip ?? "—"}</dd>
          <dt>Uptime</dt>
          <dd>{duration(s.uptime_s)}</dd>
          <dt>Tunnel / support access</dt>
          <dd>
            {s.tunnel.replaceAll("_", " ")} / {s.support_access.replaceAll("_", " ")}
            {s.tunnel === "unknown" && <span className="muted"> (box-manager isn't reporting it)</span>}
          </dd>
          <dt>Versions</dt>
          <dd>
            {Object.entries(box.versions)
              .map(([k, v]) => `${k} ${v}`)
              .join(" · ")}
          </dd>
        </dl>
      )}
    </section>
  );
}

function HardwareFacts({ box }: { box: Box }) {
  const hw = box.hardware_profile;
  if (!hw) {
    const p = box.config?.spec.planned;
    return (
      <p className="muted">
        Not enrolled yet.
        {p && box.machine_type !== "dgx_spark" && ` Planned: ${p.memory_gb} GB memory${p.vram_gb ? `, ${p.vram_gb} GB GPU` : ""}.`}
      </p>
    );
  }
  return (
    <dl className="facts">
      <dt>System</dt>
      <dd>
        {hw.os_version || hw.os} · {hw.arch} · {hw.accelerator}
      </dd>
      <dt>Processor</dt>
      <dd>
        {hw.cpu_model || "—"} · {hw.cpu_cores} cores
      </dd>
      <dt>Memory</dt>
      <dd>
        {bytes(hw.ram_bytes)}
        {hw.unified_memory && " unified"}
      </dd>
      <dt>GPU</dt>
      <dd>
        {hw.gpu_names?.join(", ") || "none"}
        {hw.vram_bytes > 0 && ` · ${bytes(hw.vram_bytes)}`}
      </dd>
      <dt>Disk</dt>
      <dd>
        {bytes(hw.disk_free_bytes)} free of {bytes(hw.disk_total_bytes)} (at enroll)
      </dd>
      <dt>Enrolled</dt>
      <dd>
        {when(box.enrolled_at)} from {box.hostname || "?"}
      </dd>
    </dl>
  );
}

function ConfigFacts({ box }: { box: Box }) {
  const c = box.config;
  if (!c) return <p className="muted">Not configured yet: assign this machine to a client.</p>;
  const s = c.spec;
  return (
    <dl className="facts">
      <dt>Version</dt>
      <dd>
        v{c.version} · {when(c.updated_at)}
      </dd>
      <dt>Client admin</dt>
      <dd>{s.admin_email}</dd>
      <dt>Models</dt>
      <dd>
        {s.models.preload.join(", ") || "none"}
        <div className="muted small-text">
          defaults: {s.models.defaults.chat ?? "none"} (chat), {s.models.defaults.embed ?? "none"} (embeddings)
        </div>
      </dd>
      <dt>Network</dt>
      <dd>{s.wifi_ssid ? `Ethernet + Wi-Fi “${s.wifi_ssid}”` : "Ethernet"}</dd>
      <dt>Defaults</dt>
      <dd>
        health sharing {s.settings.metrics_enabled ? "on" : "off"} · recording{" "}
        {s.settings.trace_recording ? "on" : "off"} ·{" "}
        {s.settings.model_policy === "default_only" ? "default models only" : "any installed model"} · support access{" "}
        {s.settings.support_access ? "granted at order" : "not granted"}
      </dd>
      <dt>Updates</dt>
      <dd>
        {s.updates.channel} · {s.updates.window.start}–{s.updates.window.end} {s.updates.window.timezone}
      </dd>
      <dt>Flags</dt>
      <dd>
        {Object.entries(s.flags)
          .map(([k, v]) => `${k} ${v ? "on" : "off"}`)
          .join(", ") || "defaults"}
      </dd>
      <dt>Secrets in the CC</dt>
      <dd>
        {c.has_secrets
          ? `${c.has_wifi_password ? "temporary password and Wi-Fi password" : "temporary password"} (deleted at Ready)`
          : "none"}
      </dd>
    </dl>
  );
}

function Notes({ box }: { box: Box }) {
  const [notes, setNotes] = useState(box.notes);
  const { busy, error, run } = useAction();
  const [saved, setSaved] = useState(false);
  return (
    <section>
      <h2>Notes</h2>
      <textarea rows={3} value={notes} onChange={(e) => (setNotes(e.target.value), setSaved(false))} />
      <div className="row">
        <button
          type="button"
          className="small"
          disabled={busy || notes === box.notes}
          onClick={async () => {
            if (await run(() => api.setNotes(box.id, notes))) setSaved(true);
          }}
        >
          Save notes
        </button>
        {saved && <span className="muted small-text">Saved</span>}
      </div>
      <ErrorNote error={error} />
    </section>
  );
}
