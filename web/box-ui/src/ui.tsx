// Small shared pieces: routing, formatting, buttons.
import { Component, useEffect, useRef, useState, type ReactNode } from "react";

// ── routing (history API; boxd serves index.html for unknown paths) ─────────
const listeners = new Set<() => void>();
window.addEventListener("popstate", () => listeners.forEach((l) => l()));

export function navigate(to: string, replace = false) {
  if (replace) window.history.replaceState(null, "", to);
  else window.history.pushState(null, "", to);
  listeners.forEach((l) => l());
}

export function useLocation(): URL {
  const [url, setUrl] = useState(() => new URL(window.location.href));
  useEffect(() => {
    const update = () => setUrl(new URL(window.location.href));
    listeners.add(update);
    return () => void listeners.delete(update);
  }, []);
  return url;
}

export function Link({ to, children, className }: { to: string; children: ReactNode; className?: string }) {
  return (
    <a
      href={to}
      className={className}
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        navigate(to);
      }}
    >
      {children}
    </a>
  );
}

// ── formatting ───────────────────────────────────────────────────────────────
export function bytes(n: number): string {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(Math.floor(Math.log(n) / Math.log(1000)), units.length - 1);
  const v = n / 1000 ** i;
  return `${v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
}

/** Context window in plain language: ~500 tokens per page of text. */
export function pages(tokens: number): string {
  if (!tokens) return "?";
  const p = Math.round(tokens / 500);
  return p >= 100 ? `~${Math.round(p / 10) * 10} pages` : `~${p} pages`;
}

export function dots(n: number, of = 3): string {
  return "●".repeat(n) + "○".repeat(of - n);
}

// ── widgets ──────────────────────────────────────────────────────────────────
async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Plain http on a LAN name has no clipboard API: fall back to a selection copy.
    const t = document.createElement("textarea");
    t.value = text;
    t.setAttribute("readonly", ""); // no on-screen keyboard on phones
    t.style.position = "fixed"; // off-screen, so the page doesn't jump
    t.style.top = "-1000px";
    document.body.appendChild(t);
    try {
      t.select();
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      t.remove();
    }
  }
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  return (
    <button
      type="button"
      className="small"
      onClick={async () => {
        const ok = await copyText(text);
        setState(ok ? "copied" : "failed");
        window.clearTimeout(timer.current);
        timer.current = window.setTimeout(() => setState("idle"), ok ? 1500 : 5000);
      }}
    >
      {state === "copied" ? "Copied" : state === "failed" ? "Copy failed — select and copy it manually" : label}
    </button>
  );
}

export function CodeBlock({ code }: { code: string }) {
  return (
    <div className="code">
      <pre>{code}</pre>
      <CopyButton text={code} />
    </div>
  );
}

export function ErrorNote({ error }: { error: string | null }) {
  return error ? <p className="note bad">{error}</p> : null;
}

export function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** Catches render errors below it and shows `fallback` instead of blanking the whole app. */
export class ErrorBoundary extends Component<
  { children: ReactNode; fallback: (error: Error) => ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };
  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }
  componentDidCatch(error: unknown) {
    console.error(error);
  }
  render() {
    return this.state.error ? this.props.fallback(this.state.error) : this.props.children;
  }
}

/** Runs an async action, tracking busy state and the error message. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function run<T>(fn: () => Promise<T>): Promise<T | undefined> {
    setBusy(true);
    setError(null);
    try {
      return await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return undefined;
    } finally {
      setBusy(false);
    }
  }
  return { busy, error, setError, run };
}
