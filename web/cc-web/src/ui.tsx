// Shared pieces: routing, formatting, buttons, status pills, meters, the line chart.
import { useEffect, useRef, useState, type ReactNode } from "react";
import type { BoxRow } from "./api";

// ── routing (history API; cc-api serves index.html for unknown paths) ───────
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

/** `/boxes/:id/edit` against `/boxes/12/edit` → `{ id: "12" }`, else null. */
export function match(pattern: string, path: string): Record<string, string> | null {
  const p = pattern.split("/");
  const a = path.split("/");
  if (p.length !== a.length) return null;
  const out: Record<string, string> = {};
  for (let i = 0; i < p.length; i++) {
    if (p[i].startsWith(":")) out[p[i].slice(1)] = decodeURIComponent(a[i]);
    else if (p[i] !== a[i]) return null;
  }
  return out;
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
export function bytes(n: number | null | undefined): string {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(Math.floor(Math.log(n) / Math.log(1000)), units.length - 1);
  const v = n / 1000 ** i;
  return `${v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
}

export function ago(iso: string | null | undefined): string {
  if (!iso) return "never";
  const s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 90) return `${s} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 2 * 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

export function when(iso: string | null | undefined): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

export function duration(s: number | null | undefined): string {
  if (!s) return "—";
  if (s < 3600) return `${Math.round(s / 60)} min`;
  if (s < 86400) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}

export const MACHINE_LABELS: Record<string, string> = {
  custom_pc: "Custom PC",
  dgx_spark: "DGX Spark",
  mac: "Mac",
};

// ── widgets ──────────────────────────────────────────────────────────────────
async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // No clipboard API (plain http) or permission denied: try a selection copy.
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

/** Calls ``load`` now and every ``ms`` while the page is visible. */
export function usePoll(load: () => void, ms: number, deps: unknown[] = []) {
  useEffect(() => {
    load();
    const t = setInterval(() => {
      if (document.visibilityState === "visible") load();
    }, ms);
    return () => clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
}

/** One pill for a box: lifecycle first (pending/installing/…), else connection. */
export function StatePill({ box }: { box: Pick<BoxRow, "status" | "connection"> }) {
  const lifecycle: Record<string, [string, string]> = {
    pending: ["pending", "Waiting for install"],
    installing: ["info", "Installing"],
    failed: ["bad", "Install failed"],
    unassigned: ["warn", "Unassigned"],
    revoked: ["dim", "Revoked"],
  };
  const conn: Record<string, [string, string]> = {
    online: ["ok", "Online"],
    reporting_off: ["dim", "Reporting off"],
    offline: ["bad", "Offline"],
    never: ["dim", "Never seen"],
  };
  const [cls, label] =
    box.status === "ready" || (box.status === "unassigned" && box.connection === "offline")
      ? conn[box.connection]
      : lifecycle[box.status] ?? conn[box.connection];
  return (
    <span className={`pill ${cls}`}>
      <span className="dot" aria-hidden />
      {label}
    </span>
  );
}

/** Horizontal usage bar with the number beside it (text never colored by value). */
export function Meter({ value, label }: { value: number | null | undefined; label?: string }) {
  if (value === null || value === undefined) return <span className="muted">—</span>;
  const level = value >= 90 ? "bad" : value >= 75 ? "warn" : "";
  return (
    <span className="meter" title={label ? `${label} ${value.toFixed(0)}%` : undefined}>
      <span className="track">
        <span className={`fill ${level}`} style={{ width: `${Math.min(100, value)}%` }} />
      </span>
      <span className="num">{value.toFixed(0)}%</span>
    </span>
  );
}

// ── line chart: one series, crosshair + tooltip ─────────────────────────────
export type Point = { t: string; v: number | null };

export function LineChart({
  title,
  points,
  unit = "%",
  max,
  start,
  end,
}: {
  title: string;
  points: Point[];
  unit?: string;
  max?: number;
  start: string;
  end: string;
}) {
  const ref = useRef<SVGSVGElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  const W = 320;
  const H = 120;
  const pad = { l: 34, r: 8, t: 8, b: 20 };
  const t0 = new Date(start).getTime();
  const t1 = new Date(end).getTime();
  const values = points.map((p) => p.v).filter((v): v is number => v !== null);
  const top = max ?? Math.max(1, ...values) * 1.15;
  const x = (t: string) => pad.l + ((new Date(t).getTime() - t0) / Math.max(1, t1 - t0)) * (W - pad.l - pad.r);
  const y = (v: number) => pad.t + (1 - v / top) * (H - pad.t - pad.b);

  // Break the line at missing values and at gaps longer than 3 buckets.
  const segments: string[] = [];
  let current = "";
  let prev: number | null = null;
  const gap = points.length > 1 ? 3 * ((t1 - t0) / Math.max(points.length, 1)) : Infinity;
  for (const p of points) {
    const tt = new Date(p.t).getTime();
    if (p.v === null || (prev !== null && tt - prev > Math.max(gap, 180_000))) {
      if (current) segments.push(current);
      current = "";
    }
    if (p.v !== null) current += `${current ? "L" : "M"}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`;
    prev = tt;
  }
  if (current) segments.push(current);

  const fmt = (v: number) => (unit === "%" ? `${v.toFixed(0)}%` : `${Math.round(v)}${unit}`);
  const time = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const h = hover !== null ? points[hover] : null;

  function onMove(e: React.PointerEvent) {
    const svg = ref.current;
    if (!svg || !points.length) return;
    const box = svg.getBoundingClientRect();
    const px = ((e.clientX - box.left) / box.width) * W;
    let best = 0;
    for (let i = 1; i < points.length; i++) {
      if (Math.abs(x(points[i].t) - px) < Math.abs(x(points[best].t) - px)) best = i;
    }
    setHover(best);
  }

  return (
    <figure className="chart">
      <figcaption>
        <span>{title}</span>
        <span className="muted">
          {h ? `${time(h.t)} · ${h.v === null ? "no data" : fmt(h.v)}` : values.length ? `now ${fmt(values[values.length - 1])}` : ""}
        </span>
      </figcaption>
      {values.length === 0 ? (
        <div className="chart-empty muted">No data yet</div>
      ) : (
        <svg
          ref={ref}
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label={`${title} over time`}
          onPointerMove={onMove}
          onPointerLeave={() => setHover(null)}
        >
          {[0, 0.5, 1].map((f) => (
            <g key={f}>
              <line className="grid" x1={pad.l} x2={W - pad.r} y1={y(top * f)} y2={y(top * f)} />
              <text className="axis" x={pad.l - 4} y={y(top * f) + 3} textAnchor="end">
                {fmt(top * f)}
              </text>
            </g>
          ))}
          <text className="axis" x={pad.l} y={H - 4}>
            {time(start)}
          </text>
          <text className="axis" x={W - pad.r} y={H - 4} textAnchor="end">
            {time(end)}
          </text>
          {segments.map((d, i) => (
            <path key={i} className="series" d={d} />
          ))}
          {h && (
            <>
              <line className="crosshair" x1={x(h.t)} x2={x(h.t)} y1={pad.t} y2={H - pad.b} />
              {h.v !== null && <circle className="marker" cx={x(h.t)} cy={y(h.v)} r={4} />}
            </>
          )}
        </svg>
      )}
    </figure>
  );
}
