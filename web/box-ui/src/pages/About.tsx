// About: versions and third-party licenses. Open WebUI's license requires shipping its
// license files and keeping its branding (SPEC §13.1); the texts come from the reviewed
// copies in build/open-webui/licenses (the bundle build fails if upstream's differ).
import owuiLicense from "../../../../build/open-webui/licenses/LICENSE?raw";
import owuiHistory from "../../../../build/open-webui/licenses/LICENSE_HISTORY?raw";
import owuiNotice from "../../../../build/open-webui/licenses/LICENSE_NOTICE?raw";
import type { BoxInfo } from "../api";
import { Link } from "../ui";

export function About({ info, release }: { info: BoxInfo; release?: string | null }) {
  return (
    <>
      <h1>About</h1>
      <p>
        {info.box_name} runs box software v{info.version}
        {release && (
          <>
            {" "}
            (release {release}, <Link to="/whats-new">what's new</Link>)
          </>
        )}
        .
      </p>
      <section>
        <h2>Chat: Open WebUI</h2>
        <p>
          Chat is <a href="https://github.com/open-webui/open-webui">Open WebUI</a>, an
          independent open-source project, included unmodified under its license. Open WebUI is
          not affiliated with and does not endorse this product. Its own third-party licenses
          are installed with it on this box.
        </p>
        <details>
          <summary>Open WebUI license</summary>
          <pre className="license">{owuiLicense}</pre>
        </details>
        <details>
          <summary>License notice</summary>
          <pre className="license">{owuiNotice}</pre>
        </details>
        <details>
          <summary>License history</summary>
          <pre className="license">{owuiHistory}</pre>
        </details>
      </section>
      <section>
        <h2>AI engine: Ollama</h2>
        <p>
          Models run in <a href="https://github.com/ollama/ollama">Ollama</a> (MIT license).
          Each model has its own license, shown on its card on the Models page.
        </p>
      </section>
    </>
  );
}
