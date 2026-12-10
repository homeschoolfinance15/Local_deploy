import { useEffect, useState } from "react";
import { ApiError, api, onUnauthorized, type Operator } from "./api";
import { BoxDetail } from "./pages/BoxDetail";
import { Catalog } from "./pages/Catalog";
import { ClientDetail, Clients } from "./pages/Clients";
import { Fleet } from "./pages/Fleet";
import { ChangePassword, Login } from "./pages/Login";
import { Releases } from "./pages/Releases";
import { Settings } from "./pages/Settings";
import { SetupCard } from "./pages/SetupCard";
import { Wizard } from "./pages/Wizard";
import { Link, match, navigate, useLocation } from "./ui";

const NAV = [
  { path: "/", label: "Fleet" },
  { path: "/new", label: "New box" },
  { path: "/clients", label: "Clients" },
  { path: "/catalog", label: "Catalog" },
  { path: "/releases", label: "Releases" },
  { path: "/settings", label: "Settings" },
];

export function App() {
  const location = useLocation();
  const [me, setMe] = useState<Operator | null | undefined>(undefined);
  const [fatal, setFatal] = useState<string | null>(null);
  const [logoutError, setLogoutError] = useState<string | null>(null);

  // Session expired or ended elsewhere: back to the login screen (unmounting the page
  // also stops its polling).
  useEffect(() => onUnauthorized(() => setMe(null)), []);

  useEffect(() => {
    api.me().then(setMe, (e) => {
      if (e instanceof ApiError && e.status === 401) setMe(null);
      else setFatal(e.message);
    });
  }, []);

  useEffect(() => {
    if (me && location.pathname === "/login") navigate("/", true);
  }, [me, location.pathname]);

  if (fatal) {
    return (
      <main className="narrow">
        <h1>Command Center</h1>
        <p className="note bad">Can't reach the Command Center API: {fatal}</p>
      </main>
    );
  }
  if (me === undefined) return null;
  if (me === null) return <Login onLogin={setMe} />;
  if (me.must_change_password) return <ChangePassword me={me} onDone={setMe} forced />;

  const path = location.pathname.replace(/\/+$/, "") || "/";
  let content;
  let m: Record<string, string> | null;
  if (path === "/") content = <Fleet />;
  else if (path === "/new") content = <Wizard key="new" />;
  else if ((m = match("/boxes/:id", path))) content = <BoxDetail key={m.id} id={Number(m.id)} />;
  else if ((m = match("/boxes/:id/edit", path))) content = <Wizard key={m.id} boxId={Number(m.id)} />;
  else if ((m = match("/boxes/:id/card", path))) content = <SetupCard id={Number(m.id)} />;
  else if (path === "/clients") content = <Clients />;
  else if ((m = match("/clients/:id", path))) content = <ClientDetail key={m.id} id={Number(m.id)} />;
  else if (path === "/catalog") content = <Catalog />;
  else if (path === "/releases") content = <Releases />;
  else if (path === "/settings") content = <Settings me={me} onMe={setMe} />;
  else content = <h1>Not found</h1>;

  const section = NAV.slice()
    .reverse()
    .find((n) => (n.path === "/" ? path === "/" || path.startsWith("/boxes") : path.startsWith(n.path)));
  document.title = section ? `${section.label} · Command Center` : "Command Center";

  return (
    <>
      <header className="shell">
        <span className="brand">Command Center</span>
        <nav>
          {NAV.map((n) => (
            <Link key={n.path} to={n.path} className={n === section ? "active" : undefined}>
              {n.label}
            </Link>
          ))}
        </nav>
        <span className="who">
          <span className="muted">{me.email}</span>
          <button
            type="button"
            className="small link"
            onClick={async () => {
              setLogoutError(null);
              try {
                await api.logout();
              } catch (e) {
                // 401: already logged out (onUnauthorized resets us). Anything else: still logged in.
                if (!(e instanceof ApiError && e.status === 401)) {
                  setLogoutError(`Couldn't log out: ${e instanceof Error ? e.message : String(e)}`);
                  return;
                }
              }
              setMe(null);
              navigate("/login", true);
            }}
          >
            Log out
          </button>
          {logoutError && <span className="bad small-text">{logoutError}</span>}
        </span>
      </header>
      <main className={path.startsWith("/boxes") || path === "/" || path === "/new" ? "wide" : undefined}>
        {content}
      </main>
    </>
  );
}
