// New box wizard (SPEC §6.1). Also edits a box's configuration and assigns unassigned machines.
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  api,
  type BoxDetail,
  type CatalogEntry,
  type Category,
  type Client,
  type Plan,
  type SpecIn,
  type WizardOptions,
} from "../api";
import { ErrorNote, Link, bytes, navigate, useAction } from "../ui";

const MAC_MEMORY = [16, 24, 32, 48, 64, 96, 128, 192, 256, 512];
const NEW_CLIENT = "new";

function slug(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 63);
}

function emptyForm(): SpecIn {
  return {
    client_id: null,
    new_client_name: null,
    name: "",
    machine_type: "dgx_spark",
    planned: { memory_gb: 64, vram_gb: 24, accelerator: "cuda", disk_gb: 2000 },
    admin_email: "",
    models: { preload: [], defaults: {} },
    wifi_ssid: null,
    wifi_password: null,
    settings: { metrics_enabled: true, trace_recording: true, model_policy: "default_only", support_access: false },
    updates: {
      channel: "stable",
      window: { start: "02:00", end: "05:00", timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" },
    },
    flags: {},
  };
}

export function Wizard({ boxId }: { boxId?: number }) {
  const [options, setOptions] = useState<WizardOptions | null>(null);
  const [clients, setClients] = useState<Client[]>([]);
  const [box, setBox] = useState<BoxDetail | null>(null);
  const [form, setForm] = useState<SpecIn>(emptyForm);
  const [clientChoice, setClientChoice] = useState<string>("");
  const [nameTouched, setNameTouched] = useState(false);
  const [wifiOn, setWifiOn] = useState(false);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [customRef, setCustomRef] = useState("");
  const [loaded, setLoaded] = useState(boxId === undefined);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [assignCode, setAssignCode] = useState("");
  const [assignCodeError, setAssignCodeError] = useState<string | null>(null);
  const assignCodeInput = useRef<HTMLInputElement>(null);
  const { busy, error, run } = useAction();
  const editing = boxId !== undefined;
  const assigning = box?.status === "unassigned";
  // Assigning needs the code from the machine's screen (proves it's the one on the bench).
  const needsAssignCode = !!box && (box.assign_code_required === true || box.status === "unassigned");

  useEffect(() => {
    const failed = (what: string) => (e: unknown) =>
      setLoadError(`Couldn't load ${what}: ${e instanceof Error ? e.message : String(e)}`);
    api.wizardOptions().then(setOptions, failed("the wizard options"));
    api.clients().then((list) => {
      setClients(list);
      // "New box" on a client's page: that client is already chosen.
      const wanted = new URL(window.location.href).searchParams.get("client");
      const client = boxId === undefined && wanted ? list.find((c) => String(c.id) === wanted) : undefined;
      if (client) {
        setClientChoice(String(client.id));
        setForm((f) => ({ ...f, client_id: client.id, name: f.name || slug(client.name) }));
      }
    }, failed("the clients"));
    if (boxId === undefined) return;
    api.box(boxId).then((b) => {
      setBox(b);
      setForm((f) => {
        if (!b.config) return { ...f, machine_type: b.machine_type };
        const s = b.config.spec;
        return { ...f, ...s, name: b.name ?? "", client_id: b.client?.id ?? null, wifi_password: null };
      });
      if (b.client) setClientChoice(String(b.client.id));
      setWifiOn(!!b.config?.spec.wifi_ssid);
      setNameTouched(!!b.name);
      setLoaded(true);
    }, failed("this box"));
  }, [boxId]);

  const set = (patch: Partial<SpecIn>) => setForm((f) => ({ ...f, ...patch }));

  // Live plan: fit per catalog entry + checks, refreshed (debounced) on every relevant change.
  const planKey = JSON.stringify([form.machine_type, form.planned, form.models, boxId]);
  const planRequest = useRef(0); // only the newest plan request may set the plan
  useEffect(() => {
    if (!loaded) return;
    const timer = window.setTimeout(() => {
      const mine = ++planRequest.current;
      api
        .plan({ machine_type: form.machine_type, planned: form.planned, box_id: boxId ?? null, models: form.models })
        .then((p) => {
          if (planRequest.current === mine) setPlan(p);
        }, () => undefined);
    }, 250);
    return () => {
      clearTimeout(timer);
      planRequest.current++; // drop a response still in flight for the old inputs
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [planKey, loaded]);

  // Pick the suggested defaults once a plan exists and nothing is chosen yet.
  useEffect(() => {
    if (!plan || (editing && !assigning)) return;
    setForm((f) => {
      if (f.models.preload.length) return f;
      const defaults: Partial<Record<Category, string>> = {};
      for (const c of ["chat", "embed"] as Category[]) if (plan.suggested[c]) defaults[c] = plan.suggested[c]!;
      return { ...f, models: { preload: Object.values(defaults) as string[], defaults } };
    });
  }, [plan, editing, assigning]);

  const entries = useMemo(() => new Map((plan?.entries ?? []).map((e) => [e.ref, e])), [plan]);

  function togglePreload(ref: string, on: boolean) {
    setForm((f) => {
      const preload = on ? [...f.models.preload, ref] : f.models.preload.filter((r) => r !== ref);
      const defaults = { ...f.models.defaults };
      for (const [c, r] of Object.entries(defaults)) if (r === ref && !on) delete defaults[c as Category];
      return { ...f, models: { preload, defaults } };
    });
  }

  function setDefault(category: Category, ref: string) {
    setForm((f) => ({
      ...f,
      models: {
        preload: f.models.preload.includes(ref) ? f.models.preload : [...f.models.preload, ref],
        defaults: { ...f.models.defaults, [category]: ref },
      },
    }));
  }

  function chooseClient(value: string) {
    setClientChoice(value);
    const client = clients.find((c) => String(c.id) === value);
    set({ client_id: client ? client.id : null, new_client_name: value === NEW_CLIENT ? form.new_client_name ?? "" : null });
    if (!nameTouched && client) set({ name: slug(client.name) });
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const body: SpecIn = {
      ...form,
      wifi_ssid: wifiOn ? form.wifi_ssid : null,
      // Empty means "keep the stored password" (null), never "set it to an empty one".
      wifi_password: wifiOn && form.wifi_password ? form.wifi_password : null,
      new_client_name: clientChoice === NEW_CLIENT ? form.new_client_name : null,
      client_id: clientChoice === NEW_CLIENT ? null : form.client_id,
    };
    if (needsAssignCode) body.assign_code = assignCode.trim();
    if (editing) {
      setAssignCodeError(null);
      const r = await run(async () => {
        try {
          return await api.updateBox(boxId!, body);
        } catch (err) {
          if (err instanceof ApiError && err.code === "bad_assign_code") {
            setAssignCodeError(
              "That code doesn't match the one on the machine's screen. Check it and try again.",
            );
            assignCodeInput.current?.focus(); // scrolls the message into view
            return undefined;
          }
          throw err;
        }
      });
      if (r) navigate(`/boxes/${boxId}`);
    } else {
      const r = await run(() => api.createBox(body));
      if (r) navigate(`/boxes/${r.box.id}`);
    }
  }

  if (loadError) return <ErrorNote error={loadError} />;
  if (!options || !loaded) return <p className="muted">Loading…</p>;
  const memoryUsed = Object.values(form.models.defaults).reduce(
    (sum, ref) => sum + (entries.get(ref!)?.min_memory_bytes ?? 0),
    0,
  );
  const diskUsed = form.models.preload.reduce((sum, ref) => sum + (entries.get(ref)?.size_bytes ?? 0), 0);
  const custom = form.models.preload.filter((r) => !entries.has(r));
  const realHw = plan?.real_hardware;

  return (
    <form onSubmit={submit} className="wizard">
      <h1>{assigning ? "Assign machine" : editing ? `Edit ${box?.name}` : "New box"}</h1>
      {editing && box?.enrolled_at && !assigning && (
        <p className="note">
          This box is enrolled. Flags, settings defaults and the update window reach it on its next config sync; model
          and network changes apply at the next (re)install.
        </p>
      )}
      {needsAssignCode && (
        <section>
          <label className="stack narrow-block">
            Assign code
            <input
              ref={assignCodeInput}
              value={assignCode}
              onChange={(e) => {
                setAssignCode(e.target.value);
                setAssignCodeError(null);
              }}
              autoComplete="off"
              spellCheck={false}
              required
            />
            <span className="muted small-text">
              Shown on the machine's screen (and in the install output). It proves you're assigning the machine on your
              bench.
            </span>
          </label>
          <ErrorNote error={assignCodeError} />
        </section>
      )}

      <section>
        <h2>1. Client and name</h2>
        <div className="grid two">
          <label className="stack">
            Client
            <select value={clientChoice} onChange={(e) => chooseClient(e.target.value)} required>
              <option value="" disabled>
                Choose…
              </option>
              {clients.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
              <option value={NEW_CLIENT}>+ New client…</option>
            </select>
          </label>
          {clientChoice === NEW_CLIENT && (
            <label className="stack">
              New client's name
              <input
                value={form.new_client_name ?? ""}
                onChange={(e) => {
                  set({ new_client_name: e.target.value });
                  if (!nameTouched) set({ name: slug(e.target.value) });
                }}
                required
              />
            </label>
          )}
        </div>
        <label className="stack">
          Box name
          <input
            value={form.name}
            onChange={(e) => (setNameTouched(true), set({ name: e.target.value.toLowerCase() }))}
            pattern="[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?"
            disabled={editing && !!box?.enrolled_at && !assigning}
            required
          />
          <span className="muted small-text">
            The box's network name: <code>http://{form.name || "name"}.local</code>. Lowercase letters, digits, dashes.
          </span>
        </label>
      </section>

      <section>
        <h2>2. Machine</h2>
        <div className="presets">
          {options.machine_types.map((m) => (
            <label key={m.id} className={`preset ${form.machine_type === m.id ? "active" : ""}`}>
              <input
                type="radio"
                name="machine"
                checked={form.machine_type === m.id}
                onChange={() => set({ machine_type: m.id })}
              />
              {m.label}
            </label>
          ))}
        </div>
        {realHw ? (
          <p className="note ok">
            Using the machine's detected hardware: {plan!.hardware.gpu_names?.join(", ") || "no GPU"},{" "}
            {bytes(plan!.hardware.ram_bytes)} memory.
          </p>
        ) : (
          <div className="row wrap">
            {form.machine_type === "dgx_spark" && <span className="muted">128 GB unified memory.</span>}
            {form.machine_type === "mac" && (
              <label>
                Unified memory{" "}
                <select
                  value={form.planned.memory_gb}
                  onChange={(e) => set({ planned: { ...form.planned, memory_gb: Number(e.target.value) } })}
                >
                  {MAC_MEMORY.map((g) => (
                    <option key={g} value={g}>
                      {g} GB
                    </option>
                  ))}
                </select>
              </label>
            )}
            {form.machine_type === "custom_pc" && (
              <>
                <label>
                  GPU{" "}
                  <select
                    value={form.planned.accelerator}
                    onChange={(e) => set({ planned: { ...form.planned, accelerator: e.target.value } })}
                  >
                    <option value="cuda">NVIDIA</option>
                    <option value="rocm">AMD</option>
                    <option value="cpu">None</option>
                  </select>
                </label>
                {form.planned.accelerator !== "cpu" && (
                  <label>
                    GPU memory{" "}
                    <input
                      type="number"
                      min={0}
                      className="num"
                      value={form.planned.vram_gb}
                      onChange={(e) => set({ planned: { ...form.planned, vram_gb: Number(e.target.value) } })}
                    />{" "}
                    GB
                  </label>
                )}
                <label>
                  RAM{" "}
                  <input
                    type="number"
                    min={1}
                    className="num"
                    value={form.planned.memory_gb}
                    onChange={(e) => set({ planned: { ...form.planned, memory_gb: Number(e.target.value) } })}
                  />{" "}
                  GB
                </label>
              </>
            )}
            <label>
              Disk{" "}
              <input
                type="number"
                min={16}
                className="num"
                value={form.planned.disk_gb}
                onChange={(e) => set({ planned: { ...form.planned, disk_gb: Number(e.target.value) } })}
              />{" "}
              GB
            </label>
          </div>
        )}
      </section>

      <section>
        <h2>3. Models</h2>
        <p className="muted small-text">
          Preloaded at the bench. The default per category becomes <code>assistant</code> / <code>embed</code> and
          stays loaded.
        </p>
        {plan && (
          <div className="budget">
            <Budget label="Memory (defaults loaded together)" used={memoryUsed} total={plan.memory_budget_bytes} />
            <Budget label="Disk (all preloaded models)" used={diskUsed} total={plan.disk_free_bytes} />
          </div>
        )}
        {(["chat", "embed"] as Category[]).map((c) => (
          <ModelTable
            key={c}
            category={c}
            entries={(plan?.entries ?? []).filter((e) => e.category === c)}
            preload={form.models.preload}
            chosen={form.models.defaults[c]}
            onPreload={togglePreload}
            onDefault={(ref) => setDefault(c, ref)}
          />
        ))}
        <div className="row">
          <input
            placeholder="Other model: Ollama name or hf.co/user/repo:quant"
            value={customRef}
            onChange={(e) => setCustomRef(e.target.value)}
          />
          <button
            type="button"
            disabled={!customRef.trim()}
            onClick={() => {
              togglePreload(customRef.trim(), true);
              setCustomRef("");
            }}
          >
            Add
          </button>
        </div>
        {custom.length > 0 && (
          <p>
            {custom.map((r) => (
              <span key={r} className="badge plain">
                {r} (not verified){" "}
                <button type="button" className="link small" onClick={() => togglePreload(r, false)}>
                  ✕
                </button>
              </span>
            ))}
          </p>
        )}
        {plan?.check?.errors.map((e) => (
          <p key={e} className="note bad">
            {e}
          </p>
        ))}
        {plan?.check?.warnings.map((w) => (
          <p key={w} className="note warn">
            {w}
          </p>
        ))}
      </section>

      <section>
        <h2>4. Network</h2>
        <label className="choice">
          <input type="radio" checked={!wifiOn} onChange={() => setWifiOn(false)} />
          <span>Ethernet only (recommended)</span>
        </label>
        <label className="choice">
          <input type="radio" checked={wifiOn} onChange={() => setWifiOn(true)} />
          <span>Ethernet + Wi-Fi</span>
        </label>
        {wifiOn && (
          <div className="grid two">
            <label className="stack">
              Wi-Fi name
              <input value={form.wifi_ssid ?? ""} onChange={(e) => set({ wifi_ssid: e.target.value })} required />
            </label>
            <label className="stack">
              Wi-Fi password
              <input
                type="password"
                autoComplete="new-password"
                value={form.wifi_password ?? ""}
                placeholder={box?.config?.has_wifi_password ? "unchanged" : ""}
                onChange={(e) => set({ wifi_password: e.target.value || null })}
              />
              <span className="muted small-text">Deleted from the Command Center once the box is set up.</span>
            </label>
          </div>
        )}
      </section>

      <section>
        <h2>5. Client admin</h2>
        <label className="stack narrow-block">
          Admin email
          <input
            type="email"
            value={form.admin_email}
            onChange={(e) => set({ admin_email: e.target.value })}
            required
          />
          <span className="muted small-text">Gets a temporary password (on the setup card), changed at first login.</span>
        </label>
      </section>

      <section>
        <h2>6. Defaults</h2>
        <p className="muted small-text">The client can change these on the box; their choice always wins.</p>
        <label className="check">
          <input
            type="checkbox"
            checked={form.settings.metrics_enabled}
            onChange={(e) => set({ settings: { ...form.settings, metrics_enabled: e.target.checked } })}
          />
          Share health info with the Command Center
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={form.settings.trace_recording}
            onChange={(e) => set({ settings: { ...form.settings, trace_recording: e.target.checked } })}
          />
          Record training data for new apps
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={form.settings.support_access}
            onChange={(e) => set({ settings: { ...form.settings, support_access: e.target.checked } })}
          />
          Support access granted at order time (installs your SSH key)
        </label>
        <label className="choice">
          <input
            type="radio"
            checked={form.settings.model_policy === "default_only"}
            onChange={() => set({ settings: { ...form.settings, model_policy: "default_only" } })}
          />
          <span>Apps may use the default models only</span>
        </label>
        <label className="choice">
          <input
            type="radio"
            checked={form.settings.model_policy === "any_installed"}
            onChange={() => set({ settings: { ...form.settings, model_policy: "any_installed" } })}
          />
          <span>Apps may use any installed model</span>
        </label>
      </section>

      <section>
        <h2>7. Updates and features</h2>
        <div className="row wrap">
          <label>
            Channel{" "}
            <select
              value={form.updates.channel}
              onChange={(e) => set({ updates: { ...form.updates, channel: e.target.value as SpecIn["updates"]["channel"] } })}
            >
              <option value="stable">stable</option>
              <option value="beta">beta</option>
              <option value="lab">lab</option>
            </select>
          </label>
          <label>
            Update window{" "}
            <input
              type="time"
              value={form.updates.window.start}
              onChange={(e) => set({ updates: { ...form.updates, window: { ...form.updates.window, start: e.target.value } } })}
            />{" "}
            –{" "}
            <input
              type="time"
              value={form.updates.window.end}
              onChange={(e) => set({ updates: { ...form.updates, window: { ...form.updates.window, end: e.target.value } } })}
            />
          </label>
          <label>
            Time zone{" "}
            <input
              value={form.updates.window.timezone}
              onChange={(e) =>
                set({ updates: { ...form.updates, window: { ...form.updates.window, timezone: e.target.value } } })
              }
            />
          </label>
        </div>
        {Object.entries(options.flags).map(([flag, description]) => (
          <label key={flag} className="check">
            <input
              type="checkbox"
              checked={form.flags[flag] !== false}
              onChange={(e) => set({ flags: { ...form.flags, [flag]: e.target.checked } })}
            />
            {description}
          </label>
        ))}
      </section>

      <ErrorNote error={error} />
      <div className="row">
        <button className="button primary large" disabled={busy || !!plan?.check?.errors.length}>
          {busy ? "Saving…" : assigning ? "Assign" : editing ? "Save configuration" : "Create box"}
        </button>
        <Link to={editing ? `/boxes/${boxId}` : "/"}>Cancel</Link>
      </div>
    </form>
  );
}

function Budget({ label, used, total }: { label: string; used: number; total: number }) {
  const pct = total ? Math.min(100, (used / total) * 100) : 0;
  const over = used > total;
  return (
    <div className="budget-row">
      <div className="small-text">
        {label}: <b>{bytes(used)}</b> of {bytes(total)}
        {over && <span className="bad"> · too much</span>}
      </div>
      <span className="track">
        <span className={`fill ${over ? "bad" : pct > 75 ? "warn" : ""}`} style={{ width: `${pct}%` }} />
      </span>
    </div>
  );
}

function ModelTable({
  category,
  entries,
  preload,
  chosen,
  onPreload,
  onDefault,
}: {
  category: Category;
  entries: CatalogEntry[];
  preload: string[];
  chosen: string | undefined;
  onPreload: (ref: string, on: boolean) => void;
  onDefault: (ref: string) => void;
}) {
  return (
    <>
      <h3 className="table-title">{category === "chat" ? "Chat models" : "Embedding models (document search)"}</h3>
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>Preload</th>
              <th>Default</th>
              <th>Model</th>
              <th className="right">Download</th>
              <th className="right">Memory</th>
              <th>Fit</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((e) => {
              const blocked = e.fit === "wont_fit";
              return (
                <tr key={e.ref} className={blocked ? "dim" : undefined}>
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`Preload ${e.name}`}
                      checked={preload.includes(e.ref)}
                      disabled={blocked && !preload.includes(e.ref)}
                      onChange={(ev) => onPreload(e.ref, ev.target.checked)}
                    />
                  </td>
                  <td>
                    <input
                      type="radio"
                      name={`default-${category}`}
                      aria-label={`Default ${e.name}`}
                      checked={chosen === e.ref}
                      disabled={blocked}
                      onChange={() => onDefault(e.ref)}
                    />
                  </td>
                  <td>
                    <b>{e.name}</b> <code className="muted">{e.ref}</code>
                    <div className="muted small-text">{e.summary}</div>
                  </td>
                  <td className="right small-text">{bytes(e.size_bytes)}</td>
                  <td className="right small-text">{bytes(e.min_memory_bytes)}</td>
                  <td>
                    <span className={`badge fit-${e.fit}`} title={e.fit_reason}>
                      {e.fit === "fits" ? "fits" : e.fit === "tight" ? "tight" : "won't fit"}
                    </span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}
