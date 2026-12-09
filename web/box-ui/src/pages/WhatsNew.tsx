import { useEffect, useState } from "react";
import { api, type WhatsNew as Info } from "../api";
import { ErrorNote, Link, errorText } from "../ui";

/** What's new: the notes of the release box-manager installed (signed with the release). */
export function WhatsNew({ onSeen }: { onSeen?: () => void }) {
  const [info, setInfo] = useState<Info | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.whatsNew().then(
      (i) => {
        setInfo(i);
        if (i.unseen) api.whatsNewSeen().then(onSeen, () => undefined);
      },
      (e) => setError(errorText(e)),
    );
  }, [onSeen]);

  return (
    <>
      <h1>What's new</h1>
      <ErrorNote error={error} />
      {info && !info.release && <p className="note">No release information yet.</p>}
      {info?.release && (
        <section>
          <h2>Release {info.release}</h2>
          {info.updated_at && (
            <p className="muted">Installed by an update on {new Date(info.updated_at).toLocaleString()}.</p>
          )}
          {info.notes ? <div className="release-notes">{info.notes}</div> : <p className="muted">No notes for this release.</p>}
        </section>
      )}
      <p>
        <Link to="/about">About this box</Link>
      </p>
    </>
  );
}

/** Shown to admins once after an update, until they open What's new or dismiss it. */
export function WhatsNewBanner({ release, onDismiss }: { release: string; onDismiss: () => void }) {
  return (
    <p className="note ok whats-new-banner">
      This box was updated to release {release}. <Link to="/whats-new">See what's new</Link>
      <button
        type="button"
        className="small link"
        onClick={() => {
          onDismiss();
          api.whatsNewSeen().catch(() => undefined);
        }}
      >
        Dismiss
      </button>
    </p>
  );
}
