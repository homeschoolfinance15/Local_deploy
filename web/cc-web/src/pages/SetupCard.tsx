// Printable setup card + sticker (SPEC §6.1). Print to paper or "Save as PDF" from the browser.
import { useEffect, useState } from "react";
import { api, type Card } from "../api";
import { ErrorNote, Link } from "../ui";

export function SetupCard({ id }: { id: number }) {
  const [card, setCard] = useState<Card | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    api.card(id).then(setCard, (e: Error) => setError(e.message));
  }, [id]);
  if (!card) return <ErrorNote error={error} />;

  return (
    <>
      <div className="no-print page-head">
        <h1>Setup card</h1>
        <div className="row">
          <Link to={`/boxes/${id}`}>Back to the box</Link>
          <button type="button" className="button primary" onClick={() => window.print()}>
            Print / save as PDF
          </button>
        </div>
      </div>
      {!card.admin_temp_password && (
        <p className="note warn no-print">
          The temporary password was deleted when the box reported Ready. If the client lost it, reset it on the box
          (support access) and write the new one on the card.
        </p>
      )}

      <article className="setup-card">
        <header>
          <h2>Your AI box: {card.box_name}</h2>
          <p>Set up for {card.client_name}</p>
        </header>
        <div className="setup-body">
          <div>
            <ol>
              <li>Plug the box into power and into your network with the Ethernet cable.</li>
              <li>
                On any computer in the office, open <b className="url">{card.url}</b> (or scan the code).
              </li>
              <li>Log in with the details below and choose your own password.</li>
              <li>
                <b>Open Chat</b> takes you to {card.chat_url}, already logged in.
              </li>
            </ol>
            <dl className="facts">
              <dt>Email</dt>
              <dd>{card.admin_email}</dd>
              <dt>Temporary password</dt>
              <dd>
                <code className="big">{card.admin_temp_password ?? "________________"}</code>
              </dd>
              {card.wifi_ssid && (
                <>
                  <dt>Wi-Fi</dt>
                  <dd>Joins “{card.wifi_ssid}” by itself</dd>
                </>
              )}
            </dl>
            <p className="small-text">
              If {card.url} doesn't open, plug a screen into the box: it shows the box's address.
            </p>
          </div>
          <div className="qr" dangerouslySetInnerHTML={{ __html: card.qr_svg }} />
        </div>
      </article>

      <article className="sticker">
        <div className="qr" dangerouslySetInnerHTML={{ __html: card.qr_svg }} />
        <div>
          <b>{card.box_name}</b>
          <div className="url">{card.url}</div>
        </div>
      </article>
    </>
  );
}
