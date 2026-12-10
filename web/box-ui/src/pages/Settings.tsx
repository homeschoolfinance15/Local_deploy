import { useCallback, useEffect, useState } from "react";
import {
  api,
  type AccessStatus,
  type AppRow,
  type BoxDetails,
  type CommandCenterStatus,
  type Group,
  type Me,
  type ModelPolicy,
  type Role,
  type SupportSession,
  type User,
} from "../api";
import { CopyButton, ErrorNote, Link, bytes, useAction } from "../ui";

export function Settings({ me }: { me: Me }) {
  return (
    <>
      <h1>Settings</h1>
      <UsersAndGroups me={me} />
      <Recording />
      <Policy />
      <HealthSharing />
      <Access />
      <BoxInfoView />
    </>
  );
}

function TempPassword({ email, password, onClose }: { email: string; password: string; onClose: () => void }) {
  return (
    <div className="card highlight">
      <p>
        Temporary password for <b>{email}</b>. Give it to them; they choose their own password
        when they first log in. It is shown only once.
      </p>
      <div className="row">
        <code className="big">{password}</code>
        <CopyButton text={password} />
      </div>
      <button type="button" onClick={onClose}>
        Done
      </button>
    </div>
  );
}

function UsersAndGroups({ me }: { me: Me }) {
  const [users, setUsers] = useState<User[]>([]);
  const [groups, setGroups] = useState<Group[]>([]);
  const { error, run } = useAction();
  const load = useCallback(
    () =>
      run(async () => {
        const [u, g] = await Promise.all([api.users(), api.groups()]);
        setUsers(u);
        setGroups(g);
      }),
    [],
  );
  useEffect(() => {
    load();
  }, [load]);
  return (
    <>
      <ErrorNote error={error} />
      <Users me={me} users={users} groups={groups} reload={load} />
      <Groups users={users} groups={groups} reload={load} />
    </>
  );
}

function Users({ me, users, groups, reload }: { me: Me; users: User[]; groups: Group[]; reload: () => void }) {
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<Role>("user");
  const [temp, setTemp] = useState<{ email: string; password: string } | null>(null);
  const [editingGroups, setEditingGroups] = useState<number | null>(null);
  const { busy, error, run } = useAction();
  const load = reload;

  return (
    <section>
      <h2>Users</h2>
      <p className="muted small-text">
        <b>Admins</b> manage everything here and can use every assistant. <b>Users</b> see the assistants
        their <b>groups</b> give them. In Chat everyone sees only their own chats; only <b>Power users</b> get
        the full Chat (workspace, tools, the plain model), and admins also get Chat's admin settings.
      </p>
      {temp && <TempPassword {...temp} onClose={() => setTemp(null)} />}
      <ErrorNote error={error} />
      <table>
        <thead>
          <tr>
            <th>Email</th>
            <th>Role</th>
            <th>Groups</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {users.map((u) => (
            <tr key={u.id}>
              <td>
                {u.email}
                {u.must_change_password && <span className="badge plain">temp password</span>}
              </td>
              <td>
                {u.id === me.id ? (
                  <>
                    {u.role} <span className="muted">(you)</span>
                  </>
                ) : (
                  <select
                    value={u.role}
                    onChange={async (e) => {
                      await run(() => api.setRole(u.id, e.target.value as Role));
                      load();
                    }}
                  >
                    <option value="user">user</option>
                    <option value="admin">admin</option>
                  </select>
                )}
              </td>
              <td>
                {editingGroups === u.id ? (
                  <GroupPicker
                    groups={groups}
                    value={u.group_ids}
                    onDone={async (ids) => {
                      setEditingGroups(null);
                      if (ids) await run(() => api.setUserGroups(u.id, ids));
                      load();
                    }}
                  />
                ) : (
                  <button type="button" className="link" onClick={() => setEditingGroups(u.id)}>
                    {groups
                      .filter((g) => u.group_ids.includes(g.id))
                      .map((g) => g.name)
                      .join(", ") || <span className="muted">none</span>}
                  </button>
                )}
              </td>
              <td className="right">
                {u.id === me.id ? (
                  <Link to="/password">Change my password</Link>
                ) : (
                  <>
                    <button
                      type="button"
                      className="small"
                      onClick={async () => {
                        if (!confirm(`Reset the password of ${u.email}? They will be logged out.`)) return;
                        const r = await run(() => api.resetPassword(u.id));
                        if (r) setTemp({ email: u.email, password: r.temp_password });
                        load();
                      }}
                    >
                      Reset password
                    </button>{" "}
                    <button
                      type="button"
                      className="small danger"
                      onClick={async () => {
                        if (!confirm(`Delete ${u.email}? Their Chat history stays in Chat.`)) return;
                        await run(() => api.deleteUser(u.id));
                        load();
                      }}
                    >
                      Delete
                    </button>
                  </>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <form
        className="row"
        onSubmit={async (e) => {
          e.preventDefault();
          const r = await run(() => api.addUser(email, role));
          if (r) {
            setTemp({ email: r.user.email, password: r.temp_password });
            setEmail("");
            load();
          }
        }}
      >
        <input
          type="email"
          placeholder="new.person@company.com"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          required
          aria-label="Email"
        />
        <select value={role} onChange={(e) => setRole(e.target.value as Role)} aria-label="Role">
          <option value="user">user</option>
          <option value="admin">admin</option>
        </select>
        <button type="submit" disabled={busy}>
          Add user
        </button>
      </form>
    </section>
  );
}

function GroupPicker({
  groups,
  value,
  onDone,
}: {
  groups: Group[];
  value: number[];
  onDone: (ids: number[] | null) => void;
}) {
  const [ids, setIds] = useState(value);
  return (
    <div className="checks">
      {groups.map((g) => (
        <label key={g.id} className="check">
          <input
            type="checkbox"
            checked={ids.includes(g.id)}
            onChange={(e) => setIds(e.target.checked ? [...ids, g.id] : ids.filter((x) => x !== g.id))}
          />
          {g.name}
        </label>
      ))}
      <span>
        <button type="button" className="small" onClick={() => onDone(ids)}>
          Save
        </button>{" "}
        <button type="button" className="small link" onClick={() => onDone(null)}>
          Cancel
        </button>
      </span>
    </div>
  );
}

function Groups({ users, groups, reload }: { users: User[]; groups: Group[]; reload: () => void }) {
  const [editing, setEditing] = useState<Group | "new" | null>(null);
  const { busy, error, run } = useAction();
  const email = (id: number) => users.find((u) => u.id === id)?.email ?? `#${id}`;

  return (
    <section>
      <h2>Groups</h2>
      <p className="muted small-text">
        Put people in groups (e.g. Front desk, Billing), then choose on the Assistants page which groups
        get which assistant. Someone can be in several groups. <b>Power users</b> is built in: its members get the
        full Chat. That includes Chat's <b>tools</b>, which run code on the box itself, so only put people in
        Power users whom you would also trust as admins.
      </p>
      <ErrorNote error={error} />
      <table>
        <thead>
          <tr>
            <th>Group</th>
            <th>Members</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {groups.map((g) => (
            <tr key={g.id}>
              <td>
                <b>{g.name}</b>
                {g.builtin && <span className="badge plain">built in</span>}
                {g.description && <div className="muted small-text">{g.description}</div>}
              </td>
              <td>{g.member_ids.map(email).join(", ") || <span className="muted">nobody</span>}</td>
              <td className="right">
                <button type="button" className="small" onClick={() => setEditing(g)}>
                  Edit
                </button>{" "}
                {!g.builtin && (
                  <button
                    type="button"
                    className="small danger"
                    onClick={async () => {
                      if (!confirm(`Delete the group "${g.name}"? Its members lose what it gave them.`)) return;
                      await run(() => api.deleteGroup(g.id));
                      reload();
                    }}
                  >
                    Delete
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {editing ? (
        <GroupEditor
          key={editing === "new" ? "new" : editing.id}
          group={editing === "new" ? null : editing}
          users={users}
          busy={busy}
          onCancel={() => setEditing(null)}
          onSave={async (data) => {
            const ok = await run(() =>
              editing === "new" ? api.addGroup(data) : api.updateGroup(editing.id, data),
            );
            if (ok) {
              setEditing(null);
              reload();
            }
          }}
        />
      ) : (
        <button type="button" onClick={() => setEditing("new")}>
          New group
        </button>
      )}
    </section>
  );
}

function GroupEditor({
  group,
  users,
  busy,
  onSave,
  onCancel,
}: {
  group: Group | null;
  users: User[];
  busy: boolean;
  onSave: (g: { name: string; description: string; member_ids: number[] }) => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState(group?.name ?? "");
  const [description, setDescription] = useState(group?.description ?? "");
  const [members, setMembers] = useState<number[]>(group?.member_ids ?? []);
  return (
    <form
      className="card stack editor"
      onSubmit={(e) => {
        e.preventDefault();
        onSave({ name, description, member_ids: members });
      }}
    >
      <h3>{group ? `Edit ${group.name}` : "New group"}</h3>
      <label>
        Name
        <input
          value={name}
          required
          maxLength={64}
          disabled={group?.builtin}
          onChange={(e) => setName(e.target.value)}
          placeholder="Front desk"
        />
      </label>
      <label>
        Description (optional)
        <input value={description} maxLength={500} onChange={(e) => setDescription(e.target.value)} />
      </label>
      <fieldset>
        <legend>Members</legend>
        <div className="checks">
          {users.map((u) => (
            <label key={u.id} className="check">
              <input
                type="checkbox"
                checked={members.includes(u.id)}
                onChange={(e) =>
                  setMembers(e.target.checked ? [...members, u.id] : members.filter((x) => x !== u.id))
                }
              />
              {u.email}
            </label>
          ))}
        </div>
      </fieldset>
      <div className="row">
        <button type="submit" className="button primary" disabled={busy}>
          {group ? "Save" : "Create group"}
        </button>
        <button type="button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}

const RETENTION: { label: string; days: number | null }[] = [
  { label: "30 days", days: 30 },
  { label: "1 year", days: 365 },
  { label: "Forever", days: null },
];

function Recording() {
  const [apps, setApps] = useState<AppRow[]>([]);
  const { error, run } = useAction();
  useEffect(() => {
    api.apps().then(setApps, () => undefined);
  }, []);
  const update = async (app: AppRow, change: { recording?: boolean; retention_days?: number | null }) => {
    const r = await run(() => api.updateApp(app.id, change));
    if (r) setApps((list) => list.map((a) => (a.id === r.id ? r : a)));
  };
  if (!apps.length) return null;
  return (
    <section>
      <h2>Training data recording</h2>
      <p className="muted small-text">
        Every call an app makes is recorded in <Link to="/training">Training data</Link>, exactly as
        sent (nothing is hidden or masked). Chat conversations are recorded under "Open WebUI".
        Older sessions are deleted automatically after the time you choose.
      </p>
      <ErrorNote error={error} />
      <table>
        <thead>
          <tr>
            <th>App</th>
            <th>Record calls</th>
            <th>Keep for</th>
          </tr>
        </thead>
        <tbody>
          {apps.map((a) => (
            <tr key={a.id} className={a.disabled ? "dim" : undefined}>
              <td>{a.name}</td>
              <td>
                <label className="check">
                  <input type="checkbox" checked={a.recording} onChange={(e) => update(a, { recording: e.target.checked })} />
                  {a.recording ? "On" : "Off"}
                </label>
              </td>
              <td>
                <select
                  value={a.retention_days ?? ""}
                  onChange={(e) => update(a, { retention_days: e.target.value ? Number(e.target.value) : null })}
                  aria-label={`Keep ${a.name} traces for`}
                >
                  {RETENTION.map((r) => (
                    <option key={r.label} value={r.days ?? ""}>
                      {r.label}
                    </option>
                  ))}
                  {/* Set another way (e.g. the CLI): show it rather than a wrong choice. */}
                  {a.retention_days !== null && !RETENTION.some((r) => r.days === a.retention_days) && (
                    <option value={a.retention_days}>{a.retention_days} days</option>
                  )}
                </select>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function Policy() {
  const [policy, setPolicy] = useState<ModelPolicy | null>(null);
  const { busy, error, run } = useAction();
  useEffect(() => {
    api.settings().then((s) => setPolicy(s.model_policy), () => undefined);
  }, []);
  if (!policy) return null;

  const choose = async (value: ModelPolicy) => {
    const r = await run(() => api.updateSettings({ model_policy: value }));
    if (r) setPolicy(r.model_policy);
  };
  return (
    <section>
      <h2>Which models apps may use</h2>
      <label className="choice">
        <input
          type="radio"
          checked={policy === "default_only"}
          disabled={busy}
          onChange={() => choose("default_only")}
        />
        <span>
          <b>Default models only</b> (recommended). Apps use <code>assistant</code> and{" "}
          <code>embed</code>. Other installed models wait to become the default.
        </span>
      </label>
      <label className="choice">
        <input
          type="radio"
          checked={policy === "any_installed"}
          disabled={busy}
          onChange={() => choose("any_installed")}
        />
        <span>
          <b>Any installed model.</b> Apps may ask for any installed model by name. The first
          call to a model that isn't loaded is slower, and loading it can push other models
          out of memory.
        </span>
      </label>
      <ErrorNote error={error} />
    </section>
  );
}

function HealthSharing() {
  const [on, setOn] = useState<boolean | null>(null);
  const { busy, error, run } = useAction();
  useEffect(() => {
    api.settings().then((s) => setOn(s.metrics_enabled), () => undefined);
  }, []);
  if (on === null) return null;
  const toggle = async (value: boolean) => {
    const r = await run(() => api.updateSettings({ metrics_enabled: value }));
    if (r) setOn(r.metrics_enabled);
  };
  return (
    <section>
      <h2>Share health info</h2>
      <label className="choice">
        <input type="checkbox" checked={on} disabled={busy} onChange={(e) => toggle(e.target.checked)} />
        <span>
          <b>Send health reports to your provider</b> so they can spot problems early: usage of the
          processor, memory, GPU and disk, which models are loaded, request counts, response times
          and errors, and the box's network address. <b>Never</b> your prompts, answers, chats,
          documents or training data.
        </span>
      </label>
      <p className="muted small-text">
        With this off, the box still checks in for software updates and security fixes. That
        check-in sends only the box's ID and software version.
      </p>
      <ErrorNote error={error} />
    </section>
  );
}

const TUNNEL_TEXT: Record<string, string> = {
  connected: "Connected",
  off: "Off (you turned it off)",
  not_set_up: "Not set up yet",
  unknown: "Unknown",
};

function duration(s: SupportSession): string {
  if (!s.ended_at) return "still connected";
  const sec = Math.round((new Date(s.ended_at).getTime() - new Date(s.started_at).getTime()) / 1000);
  return sec < 90 ? `${sec} s` : `${Math.round(sec / 60)} min`;
}

function Access() {
  const [st, setSt] = useState<AccessStatus | null>(null);
  const [sessions, setSessions] = useState<SupportSession[] | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pw, setPw] = useState({ a: "", b: "" });
  const { busy, error, setError, run } = useAction();

  const load = useCallback(() => {
    api.access().then(setSt, () => undefined);
    api.supportSessions().then((r) => setSessions(r.sessions), () => setSessions(null));
  }, []);
  useEffect(load, [load]);
  if (!st) return null;
  if (!st.available) {
    return (
      <section>
        <h2>Access</h2>
        <p className="muted">Access controls aren't available on this box right now ({st.error}).</p>
      </section>
    );
  }
  const act = async (fn: () => Promise<{ message: string }>): Promise<boolean> => {
    setNotice(null);
    const r = await run(fn);
    if (r) setNotice(r.message);
    load();
    return r !== undefined;
  };
  const granted = st.support_access === "granted";
  return (
    <section>
      <h2>Access</h2>
      <p className="muted small-text">
        Your office network reaches the box directly. Your provider reaches it only through a private
        encrypted tunnel, and can log in only while you grant support access.
      </p>
      {notice && <p className="note ok">{notice}</p>}
      <ErrorNote error={error} />
      <dl className="facts">
        <dt>Support access</dt>
        <dd>
          <span className={`badge ${granted ? "good" : "plain"}`}>{granted ? "Granted" : "Not granted"}</span>{" "}
          {granted ? (
            <button
              type="button"
              className="small"
              disabled={busy}
              onClick={() => act(() => api.supportAccess("revoke"))}
            >
              Revoke
            </button>
          ) : (
            <button
              type="button"
              className="small"
              disabled={busy || !st.support_key_available}
              onClick={() => act(() => api.supportAccess("grant"))}
            >
              Grant
            </button>
          )}
          <div className="muted small-text">
            {granted
              ? "Your provider (or their AI assistant) can log in over SSH to fix problems. Every session is listed below."
              : st.support_key_available
                ? "Your provider can't log in. Grant access when they need to help."
                : "Your provider hasn't set up their support key yet."}
          </div>
        </dd>
        <dt>Tunnel</dt>
        <dd>
          {TUNNEL_TEXT[st.tunnel] ?? st.tunnel}
          {st.tailscale_ip && <span className="muted"> · {st.tailscale_ip}</span>}{" "}
          {st.tunnel === "connected" && (
            <button
              type="button"
              className="small"
              disabled={busy}
              onClick={() => {
                if (confirm("Turn the tunnel off? Your provider won't be able to reach the box at all.")) {
                  act(() => api.tunnel("disconnect"));
                }
              }}
            >
              Disconnect
            </button>
          )}
          {st.tunnel === "off" && (
            <button type="button" className="small" disabled={busy} onClick={() => act(() => api.tunnel("connect"))}>
              Reconnect
            </button>
          )}
          <div className="muted small-text">
            {st.tunnel === "not_set_up"
              ? st.components.tailscale?.detail || "Your provider sets this up remotely."
              : "Off means no path to the box for your provider. Updates and health reports still work."}
          </div>
        </dd>
        <dt>Your SSH login</dt>
        <dd>
          {st.ssh_command ? (
            <>
              <code>{st.ssh_command}</code> <CopyButton text={st.ssh_command} />
            </>
          ) : (
            "-"
          )}
          <div className="muted small-text">For your IT person, from your office network only.</div>
        </dd>
      </dl>
      <form
        className="row"
        onSubmit={async (e) => {
          e.preventDefault();
          if (pw.a !== pw.b) {
            setError("The two passwords don't match.");
            return;
          }
          // Keep what was typed if it failed, so it can be fixed and resent.
          if (await act(() => api.setSshPassword(pw.a))) setPw({ a: "", b: "" });
        }}
      >
        <input
          type="password"
          placeholder="New SSH password (10+ characters)"
          minLength={10}
          value={pw.a}
          onChange={(e) => setPw({ ...pw, a: e.target.value })}
          required
          aria-label="New SSH password"
          autoComplete="new-password"
        />
        <input
          type="password"
          placeholder="Repeat it"
          value={pw.b}
          onChange={(e) => setPw({ ...pw, b: e.target.value })}
          required
          aria-label="Repeat the SSH password"
          autoComplete="new-password"
        />
        <button type="submit" disabled={busy}>
          Set SSH password
        </button>
      </form>
      <h3>Support sessions</h3>
      {sessions === null ? (
        <p className="muted">The sessions log isn't available.</p>
      ) : sessions.length === 0 ? (
        <p className="muted">Your provider hasn't logged in during the last 30 days.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>When</th>
              <th>Account</th>
              <th>From</th>
              <th>Length</th>
              <th>Commands run as administrator</th>
            </tr>
          </thead>
          <tbody>
            {sessions.map((s) => (
              <tr key={s.started_at + s.user}>
                <td>{new Date(s.started_at).toLocaleString()}</td>
                <td>{s.user === "support-ro" ? "support (read-only)" : "support"}</td>
                <td>{s.from_ip || "-"}</td>
                <td>{duration(s)}</td>
                <td className="small-text">
                  {s.commands.length ? s.commands.map((c, i) => <div key={i}><code>{c}</code></div>) : "-"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function ago(iso: string | null): string {
  if (!iso) return "never";
  const s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 90) return `${s} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  return new Date(iso).toLocaleString();
}

function ccState(cc: CommandCenterStatus): string {
  if (!cc.configured) return "not set up";
  if (!cc.enrolled) return "not enrolled yet";
  if (cc.revoked) return "disconnected by your provider";
  if (cc.last_error) return `can't reach it (${cc.last_error})`;
  if (!cc.last_config_at) return "connecting…";
  return `connected · last check ${ago(cc.last_config_at)}`;
}

function BoxInfoView() {
  const [box, setBox] = useState<BoxDetails | null>(null);
  useEffect(() => {
    api.box().then(setBox, () => undefined);
  }, []);
  if (!box) return null;
  const hw = box.hardware;
  return (
    <section>
      <h2>Box</h2>
      <dl className="facts">
        <dt>Name</dt>
        <dd>{box.box_name}</dd>
        <dt>Software</dt>
        <dd>v{box.version}</dd>
        <dt>AI engine</dt>
        <dd>
          {box.engine.name} {box.engine.version ? `v${box.engine.version}` : `(not running: ${box.engine.error})`}
        </dd>
        <dt>Processor</dt>
        <dd>
          {hw.cpu_model || hw.arch} · {hw.cpu_cores} cores
        </dd>
        <dt>Memory</dt>
        <dd>
          {bytes(hw.ram_bytes)}
          {hw.unified_memory && " (shared with the GPU)"}
        </dd>
        <dt>GPU</dt>
        <dd>
          {hw.gpu_names.length ? hw.gpu_names.join(", ") : "none (models run on the processor)"}
          {hw.vram_bytes > 0 && ` · ${bytes(hw.vram_bytes)}`}
        </dd>
        <dt>Disk</dt>
        <dd>
          {bytes(hw.disk_free_bytes)} free of {bytes(hw.disk_total_bytes)}
        </dd>
        <dt>System</dt>
        <dd>{hw.os_version || hw.os}</dd>
        <dt>Model catalog</dt>
        <dd>{box.catalog_version}</dd>
        <dt>Provider connection</dt>
        <dd>
          {ccState(box.command_center)}
          {box.command_center.health_sharing && box.command_center.last_heartbeat_at
            ? ` · health report ${ago(box.command_center.last_heartbeat_at)}`
            : ""}
        </dd>
      </dl>
    </section>
  );
}
