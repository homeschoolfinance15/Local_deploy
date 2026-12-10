import { useCallback, useEffect, useState } from "react";
import { ApiError, addonUrl, api, chatUrl, onUnauthorized, type BoxInfo, type Flags, type Me, type WhatsNew as WhatsNewInfo } from "./api";
import { About } from "./pages/About";
import { Addons } from "./pages/Addons";
import { ApiPage } from "./pages/Api";
import { Assistants } from "./pages/Assistants";
import { ChangePassword } from "./pages/ChangePassword";
import { Home } from "./pages/Home";
import { Login } from "./pages/Login";
import { Models } from "./pages/Models";
import { Settings } from "./pages/Settings";
import { Training } from "./pages/Training";
import { WhatsNew, WhatsNewBanner } from "./pages/WhatsNew";
import { ErrorBoundary, Link, errorText, navigate, useLocation } from "./ui";

type Page = { path: string; label: string; adminOnly?: boolean; flag?: keyof Flags };
const PAGES: Page[] = [
  { path: "/", label: "Home" },
  { path: "/assistants", label: "Assistants", adminOnly: true },
  { path: "/addons", label: "Add-ons", adminOnly: true },
  { path: "/models", label: "Models", adminOnly: true },
  { path: "/api", label: "API" },
  { path: "/training", label: "Training data", adminOnly: true, flag: "training_data" },
  { path: "/settings", label: "Settings", adminOnly: true },
  { path: "/about", label: "About" },
];

export function App() {
  const location = useLocation();
  const [info, setInfo] = useState<BoxInfo | null>(null);
  const [me, setMe] = useState<Me | null | undefined>(undefined); // undefined = loading
  const [fatal, setFatal] = useState<string | null>(null);
  const [logoutError, setLogoutError] = useState<string | null>(null);
  const [whatsNew, setWhatsNew] = useState<WhatsNewInfo | null>(null);
  const seen = useCallback(() => setWhatsNew((w) => (w ? { ...w, unseen: false } : w)), []);

  // Session expired or logged out elsewhere: back to the login screen (unmounting the
  // page also stops its polling).
  useEffect(() => onUnauthorized(() => setMe(null)), []);

  useEffect(() => {
    api.info().then(setInfo, (e: Error) => setFatal(e.message));
    api.me().then(setMe, (e) => {
      if (e instanceof ApiError && e.status === 401) setMe(null);
      else setFatal(e.message);
    });
  }, []);

  useEffect(() => {
    if (info) document.title = `${info.box_name} · AI Box`;
  }, [info]);

  // After an update, admins get a one-time "What's new" banner (SPEC §11.4).
  useEffect(() => {
    if (me?.role === "admin" && !me.must_change_password) api.whatsNew().then(setWhatsNew, () => setWhatsNew(null));
  }, [me]);

  // Already logged in (e.g. a bookmarked /login): go home.
  useEffect(() => {
    if (me && !me.must_change_password && location.pathname === "/login") navigate("/", true);
  }, [me, location.pathname]);

  // Where to go once logged in with a real password: back to Chat or the add-on that sent
  // us here (``next=chat`` / ``next=addon:<id>``; only ports this box lists for the person).
  const afterLogin = useCallback(
    (user: Me) => {
      setMe(user);
      if (user.must_change_password) return; // ChangePassword shows next
      const next = new URL(window.location.href).searchParams.get("next");
      if (next?.startsWith("addon:")) {
        const id = next.slice("addon:".length);
        api.my().then(
          (my) => {
            const tile = my.addons.find((a) => a.id === id);
            if (tile) window.location.href = addonUrl(tile.port);
            else navigate("/", true);
          },
          () => navigate("/", true),
        );
      } else if (next === "chat" && info) window.location.href = chatUrl(info);
      // A session that ran out shows the login on the page you were on: stay there.
      else if (window.location.pathname === "/login" || next) navigate("/", true);
    },
    [info],
  );

  if (fatal) {
    return (
      <main className="narrow">
        <h1>AI Box</h1>
        <p className="note bad">Can't reach the box: {fatal}</p>
      </main>
    );
  }
  if (me === undefined || !info) return null;

  if (me === null) return <Login info={info} onLogin={afterLogin} />;
  if (me.must_change_password) return <ChangePassword info={info} me={me} onDone={afterLogin} forced />;

  const isAdmin = me.role === "admin";
  const path = location.pathname.replace(/\/+$/, "") || "/";
  // Feature flags from the provider's Command Center hide pages (SPEC §13).
  const visible = PAGES.filter((p) => (isAdmin || !p.adminOnly) && (!p.flag || info.flags[p.flag] !== false));
  const page = visible.find((p) => p.path === path);

  let content;
  if (path === "/password") content = <ChangePassword info={info} me={me} onDone={setMe} />;
  else if (path === "/whats-new" && isAdmin) content = <WhatsNew onSeen={seen} />;
  else if (!page) content = <NotFound />;
  else if (path === "/") content = <Home info={info} me={me} />;
  else if (path === "/assistants") content = <Assistants info={info} />;
  else if (path === "/addons") content = <Addons />;
  else if (path === "/models") content = <Models />;
  else if (path === "/api") content = <ApiPage isAdmin={isAdmin} />;
  else if (path === "/settings") content = <Settings me={me} />;
  else if (path === "/training") content = <Training />;
  else content = <About info={info} release={isAdmin ? whatsNew?.release : undefined} />;

  return (
    <>
      <header className="shell">
        <span className="brand">{info.box_name}</span>
        <nav>
          {visible.map((p) => (
            <Link key={p.path} to={p.path} className={p.path === path ? "active" : undefined}>
              {p.label}
            </Link>
          ))}
        </nav>
        {info.flags.chat !== false && (
          <a className="button primary small" href={chatUrl(info)} target="_blank" rel="noreferrer">
            Open Chat
          </a>
        )}
        <span className="who">
          <Link to="/password">{me.email}</Link>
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
                  setLogoutError(`Couldn't log out: ${errorText(e)}`);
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
      <main>
        {whatsNew?.unseen && whatsNew.release && path !== "/whats-new" && (
          <WhatsNewBanner release={whatsNew.release} onDismiss={seen} />
        )}
        <ErrorBoundary
          key={path}
          fallback={(e) => (
            <p className="note bad">
              This page hit an error and can't be shown: {e.message}. <Link to="/">Go home</Link>
            </p>
          )}
        >
          {content}
        </ErrorBoundary>
      </main>
    </>
  );
}

function NotFound() {
  return (
    <>
      <h1>Not found</h1>
      <p>
        This page doesn't exist or needs an admin. <Link to="/">Go home</Link>
      </p>
    </>
  );
}
