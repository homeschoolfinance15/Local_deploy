import { useState } from "react";
import { api, type BoxInfo, type Me } from "../api";
import { ErrorNote, useAction } from "../ui";

export function ChangePassword({
  info,
  me,
  onDone,
  forced = false,
}: {
  info: BoxInfo;
  me: Me;
  onDone: (me: Me) => void;
  forced?: boolean;
}) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [repeat, setRepeat] = useState("");
  const [saved, setSaved] = useState(false);
  const { busy, error, setError, run } = useAction();

  const form = (
    <form
      className="stack"
      onSubmit={async (e) => {
        e.preventDefault();
        if (next !== repeat) return setError("The new passwords don't match.");
        const updated = await run(() => api.changePassword(current, next));
        if (updated) {
          setSaved(true);
          setCurrent("");
          setNext("");
          setRepeat("");
          onDone(updated);
        }
      }}
    >
      <input type="email" autoComplete="username" value={me.email} readOnly hidden />
      <label>
        {forced ? "Temporary password" : "Current password"}
        <input
          type="password"
          autoComplete="current-password"
          value={current}
          onChange={(e) => setCurrent(e.target.value)}
          required
          autoFocus
        />
      </label>
      <label>
        New password <span className="muted">(at least 8 characters)</span>
        <input
          type="password"
          autoComplete="new-password"
          minLength={8}
          value={next}
          onChange={(e) => setNext(e.target.value)}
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
      {saved && !forced && <p className="note ok">Password changed. Other devices were logged out.</p>}
      <button type="submit" className="primary" disabled={busy}>
        {busy ? "Saving…" : "Set new password"}
      </button>
    </form>
  );

  if (!forced) {
    return (
      <div className="narrow-block">
        <h1>Change password</h1>
        {form}
      </div>
    );
  }
  return (
    <main className="narrow">
      <h1>Welcome to {info.box_name}</h1>
      <p>
        You're logged in as <b>{me.email}</b> with a temporary password. Choose your own
        password to continue. It's used for this control panel and for Chat.
      </p>
      {form}
    </main>
  );
}
