import { useRef, useState } from "react";
import { ApiError, api, type Operator } from "../api";
import { ErrorNote, useAction } from "../ui";

export function Login({ onLogin }: { onLogin: (op: Operator) => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const { busy, error, setError, run } = useAction();
  const inFlight = useRef(false); // blocks a second submit before the button re-renders disabled

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    try {
      const op = await run(async () => {
        try {
          return await api.login(email, password, needCode ? code : undefined);
        } catch (err) {
          if (!(err instanceof ApiError && err.code === "totp_required")) throw err;
          setNeedCode(true);
          setCode("");
          if (needCode) throw new Error("That code is not right. Try the current one.");
          return undefined;
        }
      });
      if (op) onLogin(op);
    } finally {
      inFlight.current = false;
    }
  }

  return (
    <main className="narrow">
      <h1>Command Center</h1>
      <form className="stack" onSubmit={submit}>
        {!needCode ? (
          <>
            <label>
              Email
              <input
                type="email"
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                autoFocus
                required
              />
            </label>
            <label>
              Password
              <input
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
            </label>
          </>
        ) : (
          <label>
            Code from your authenticator app
            <input
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9 ]{6,7}"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              autoFocus
              required
            />
          </label>
        )}
        <ErrorNote error={error} />
        <button className="button primary" disabled={busy}>
          {busy ? "Checking…" : needCode ? "Verify" : "Log in"}
        </button>
        {needCode && (
          <button type="button" className="link small" onClick={() => (setNeedCode(false), setCode(""), setError(null))}>
            ← Use another account
          </button>
        )}
      </form>
    </main>
  );
}

export function ChangePassword({
  me,
  onDone,
  forced = false,
}: {
  me: Operator;
  onDone: (op: Operator) => void;
  forced?: boolean;
}) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [repeat, setRepeat] = useState("");
  const { busy, error, setError, run } = useAction();
  const [saved, setSaved] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (next !== repeat) return setError("The new passwords don't match.");
    const op = await run(() => api.changePassword(current, next));
    if (op) {
      setSaved(true);
      setCurrent("");
      setNext("");
      setRepeat("");
      onDone(op);
    }
  }

  const form = (
    <form className="stack narrow-block" onSubmit={submit}>
      <input type="email" autoComplete="username" value={me.email} readOnly hidden />
      <label>
        {forced ? "Temporary password" : "Current password"}
        <input
          type="password"
          autoComplete="current-password"
          value={current}
          onChange={(e) => setCurrent(e.target.value)}
          required
        />
      </label>
      <label>
        New password (at least 10 characters)
        <input
          type="password"
          autoComplete="new-password"
          value={next}
          onChange={(e) => setNext(e.target.value)}
          minLength={10}
          required
        />
      </label>
      <label>
        New password again
        <input
          type="password"
          autoComplete="new-password"
          value={repeat}
          onChange={(e) => setRepeat(e.target.value)}
          required
        />
      </label>
      <ErrorNote error={error} />
      {saved && !forced && <p className="note ok">Password changed. Your other sessions were logged out.</p>}
      <button className="button primary" disabled={busy}>
        {busy ? "Saving…" : "Change password"}
      </button>
    </form>
  );
  if (!forced) return form;
  return (
    <main className="narrow">
      <h1>Choose your password</h1>
      <p>
        Welcome, {me.email}. Replace the temporary password before using the Command Center.
      </p>
      {form}
    </main>
  );
}
