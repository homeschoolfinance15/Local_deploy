import { useState } from "react";
import { api, type BoxInfo, type Me } from "../api";
import { ErrorNote, useAction } from "../ui";

export function Login({ info, onLogin }: { info: BoxInfo; onLogin: (me: Me) => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const { busy, error, run } = useAction();
  const forChat = new URL(window.location.href).searchParams.get("next") === "chat";

  return (
    <main className="narrow">
      <h1>{info.box_name}</h1>
      <p className="muted">
        {forChat ? "Log in to open Chat." : "Log in to your AI box."}
      </p>
      <form
        className="stack"
        onSubmit={async (e) => {
          e.preventDefault();
          const me = await run(() => api.login(email, password));
          if (me) onLogin(me);
        }}
      >
        <label>
          Email
          <input
            type="email"
            autoComplete="username"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            autoFocus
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
        <ErrorNote error={error} />
        <button type="submit" className="primary" disabled={busy}>
          {busy ? "Logging in…" : "Log in"}
        </button>
      </form>
      <p className="muted small-text">
        First time? Use the email and temporary password on your setup card. Forgot your
        password? Ask an admin of this box to reset it.
      </p>
    </main>
  );
}
