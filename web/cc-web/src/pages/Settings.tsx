import { useCallback, useEffect, useState } from "react";
import { api, type CCSettings, type Operator, type OperatorRow } from "../api";
import { CodeBlock, CopyButton, ErrorNote, ago, useAction, when } from "../ui";
import { ChangePassword } from "./Login";

export function Settings({ me, onMe }: { me: Operator; onMe: (op: Operator) => void }) {
  return (
    <>
      <h1>Settings</h1>
      <section>
        <h2>Your password</h2>
        <ChangePassword me={me} onDone={onMe} />
      </section>
      <TwoFactor me={me} onMe={onMe} />
      <Operators me={me} />
      <CommandCenter />
    </>
  );
}

function TwoFactor({ me, onMe }: { me: Operator; onMe: (op: Operator) => void }) {
  const [setup, setSetup] = useState<{ secret: string; qr_svg: string } | null>(null);
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const { busy, error, run } = useAction();

  return (
    <section>
      <h2>Two-factor login</h2>
      {me.totp_enabled ? (
        <form
          className="row"
          onSubmit={async (e) => {
            e.preventDefault();
            const op = await run(() => api.totpDisable(password));
            if (op) (onMe(op), setPassword(""));
          }}
        >
          <span className="pill ok">
            <span className="dot" aria-hidden />
            On
          </span>
          <input
            type="password"
            placeholder="Your password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
          <button className="button" disabled={busy}>
            Turn off
          </button>
        </form>
      ) : setup ? (
        <form
          className="stack narrow-block"
          onSubmit={async (e) => {
            e.preventDefault();
            const op = await run(() => api.totpEnable(code));
            if (op) (onMe(op), setSetup(null), setCode(""));
          }}
        >
          <p>Scan this with an authenticator app, then enter the code it shows.</p>
          <div className="qr" dangerouslySetInnerHTML={{ __html: setup.qr_svg }} />
          <p className="small-text">
            Or enter the key by hand: <code className="wrap">{setup.secret}</code>
          </p>
          <input
            inputMode="numeric"
            autoComplete="one-time-code"
            placeholder="123456"
            value={code}
            onChange={(e) => setCode(e.target.value)}
            required
          />
          <button className="button primary" disabled={busy}>
            Turn on
          </button>
        </form>
      ) : (
        <p>
          Off.{" "}
          <button type="button" className="button small" onClick={async () => setSetup((await run(api.totpSetup)) ?? null)}>
            Set up
          </button>
        </p>
      )}
      <ErrorNote error={error} />
    </section>
  );
}

function Operators({ me }: { me: Operator }) {
  const [ops, setOps] = useState<OperatorRow[]>([]);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [temp, setTemp] = useState<{ email: string; password: string } | null>(null);
  const { busy, error, run } = useAction();
  const load = useCallback(() => api.operators().then(setOps, () => undefined), []);
  useEffect(() => {
    load();
  }, [load]);

  return (
    <section>
      <h2>Operators</h2>
      {temp && (
        <p className="note ok">
          Temporary password for {temp.email}: <code className="big">{temp.password}</code>{" "}
          <CopyButton text={temp.password} /> They choose their own at first login.
        </p>
      )}
      <table>
        <tbody>
          {ops.map((o) => (
            <tr key={o.id} className={o.disabled ? "dim" : undefined}>
              <td>
                {o.email}
                {o.name && <span className="muted"> · {o.name}</span>}
              </td>
              <td className="small-text">
                {o.totp_enabled ? "2FA on" : "2FA off"} · last login {ago(o.last_login_at)}
                {o.disabled && " · disabled"}
              </td>
              <td className="right">
                {o.id !== me.id && (
                  <>
                    <button
                      type="button"
                      className="small"
                      disabled={busy}
                      onClick={async () => {
                        if (!confirm(`Reset ${o.email}'s password? This also turns their 2FA off.`)) return;
                        const r = await run(() => api.resetOperator(o.id));
                        if (r) (setTemp({ email: o.email, password: r.temp_password }), load());
                      }}
                    >
                      Reset password
                    </button>{" "}
                    <button
                      type="button"
                      className="small"
                      disabled={busy}
                      onClick={async () => {
                        if (await run(() => api.setOperatorDisabled(o.id, !o.disabled))) load();
                      }}
                    >
                      {o.disabled ? "Enable" : "Disable"}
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
          const r = await run(() => api.addOperator(email, name));
          if (r) {
            setTemp({ email: r.operator.email, password: r.temp_password });
            setEmail("");
            setName("");
            load();
          }
        }}
      >
        <input type="email" placeholder="Email" value={email} onChange={(e) => setEmail(e.target.value)} required />
        <input placeholder="Name" value={name} onChange={(e) => setName(e.target.value)} />
        <button className="button" disabled={busy}>
          Add operator
        </button>
      </form>
      <ErrorNote error={error} />
    </section>
  );
}

function CommandCenter() {
  const [s, setS] = useState<CCSettings | null>(null);
  const [key, setKey] = useState<string | null>(null);
  const { busy, error, run } = useAction();
  const load = () => api.settings().then(setS, () => undefined);
  useEffect(() => {
    load();
  }, []);
  if (!s) return null;

  return (
    <>
      <section>
        <h2>Command Center</h2>
        {s.placeholder_domain && (
          <p className="note warn">
            The domain isn't set yet (<code>&lt;domain&gt;</code>). Set <code>CC_PUBLIC_URL</code> and{" "}
            <code>CC_GET_URL</code> before shipping boxes.
          </p>
        )}
        <dl className="facts">
          <dt>Address boxes use</dt>
          <dd>
            <code>{s.public_url}</code>
          </dd>
          <dt>Installer</dt>
          <dd>
            <code>curl -fsSL {s.get_url} | sudo sh -s -- CODE</code>
          </dd>
          <dt>Remote access</dt>
          <dd>
            {s.remote_access.configured
              ? `Tailscale (tailnet ${s.remote_access.tailnet}, tags ${s.remote_access.tags.join(", ")})`
              : "Not set up: boxes install without remote access. Set CC_TAILSCALE_OAUTH_CLIENT_ID / _SECRET (or CC_TAILSCALE_API_KEY)."}
          </dd>
          <dt>Model catalog</dt>
          <dd>{s.catalog_version}</dd>
          <dt>Claim codes</dt>
          <dd>single use, valid {s.claim_code_days} days</dd>
          <dt>Health history</dt>
          <dd>kept {s.heartbeat_retention_days} days</dd>
        </dl>
      </section>
      <section>
        <h2>Generic USB enrollment key</h2>
        <p className="small-text">
          Built into the generic Ubuntu USB so freshly installed PCs show up as unassigned machines.{" "}
          {s.usb_enrollment_key ? `Current key made ${when(s.usb_enrollment_key.created_at)}.` : "No key yet."}
        </p>
        {key && (
          <>
            <p className="note warn">Shown once. The previous key no longer works: rebuild the USB with this one.</p>
            <CodeBlock code={key} />
          </>
        )}
        <button
          type="button"
          className="button"
          disabled={busy}
          onClick={async () => {
            if (s.usb_enrollment_key && !confirm("Make a new key? USBs built with the old key stop working.")) return;
            const r = await run(api.newUsbKey);
            if (r) (setKey(r.key), load());
          }}
        >
          {s.usb_enrollment_key ? "New key" : "Make key"}
        </button>
        <ErrorNote error={error} />
      </section>
      <SupportKeys initial={s.support_keys} />
    </>
  );
}

function SupportKeys({ initial }: { initial: string[] }) {
  const [text, setText] = useState(initial.join("\n"));
  const [saved, setSaved] = useState<string[]>(initial);
  const { busy, error, run } = useAction();
  const dirty = text.trim() !== saved.join("\n");
  return (
    <section>
      <h2>Support SSH keys</h2>
      <p className="small-text">
        Your public keys (one per line, e.g. <code>ssh-ed25519 AAAA… you@laptop</code>). Every box gets them
        at install and at each update check-in, but a box only lets them in while its client grants support
        access. Log in as <code>support-ro</code> (read-only <code>boxctl</code>) or <code>support</code>{" "}
        (sudo) over Tailscale.
      </p>
      <textarea
        rows={Math.max(3, saved.length + 1)}
        value={text}
        onChange={(e) => setText(e.target.value)}
        spellCheck={false}
        aria-label="Support SSH public keys"
        style={{ width: "100%", fontFamily: "var(--mono, monospace)" }}
      />
      <p>
        <button
          type="button"
          className="button"
          disabled={busy || !dirty}
          onClick={async () => {
            const r = await run(() => api.setSupportKeys(text));
            if (r) (setSaved(r.support_keys), setText(r.support_keys.join("\n")));
          }}
        >
          Save keys
        </button>{" "}
        <span className="muted small-text">
          {saved.length ? `${saved.length} key${saved.length > 1 ? "s" : ""} saved` : "No keys yet"}
        </span>
      </p>
      <ErrorNote error={error} />
    </section>
  );
}
