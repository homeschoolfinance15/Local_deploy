<img src="assets/icon.svg" width="64" height="64" alt="">

# Remote Deploy

A local AI appliance for client businesses, managed remotely by the operator.
What and why: [docs/SPEC.md](docs/SPEC.md). How the code is structured: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Status

| Milestone (SPEC §17) | State |
|---|---|
| 1. Skeleton: uv workspace, `shared`, `boxd` serving `box-ui`, CI, bundle builder | done |
| 2. Gateway: apps + API keys, aliases, Ollama proxy with streaming, model policy | done |
| 3. Control panel + Chat: login, Models, API page, Settings basics; Open WebUI behind the chat gate (SSO, built-in app, locked env file, bundle, dev runner) | done |
| 4. Traces: recorder, session grouping, Training data page, feedback, export | done |
| 5. Command Center + provisioning backend: operators (TOTP), clients, boxes, New box wizard, claim codes + USB enrollment key, enrollment, config sync, heartbeats, Fleet view, Tailscale key minting (seam), deploy files | done |
| 6. box-manager (Linux): `get.sh` + resumable install chain, release manifest, systemd units, admin socket, Access (support SSH grant/revoke, sessions log, client SSH password), Tailscale join, Wi-Fi, always-on, firewall, console status screen, `boxctl` | done |
| 7. Updates: signed releases from CI (GitHub Releases), CC imports + stages (lab → beta → stable), pins, Update now; box-manager verify/download/backup/switch/health/rollback, self-update; get.sh signature check; What's new | done |
| 8. Assistants + employee lockdown: groups (Power users), assistants as `boxd` models with access checks, Open WebUI sync (hidden admin, strict defaults, groups header), My assistants home (forms: removed 2026-12-09) | done |
| 8 follow-ups (SPEC §13.2): model settings per assistant (temperature, Top P, longest answer); usage per assistant (30 days, totals only); forms removed; assistants with documents (Chat's knowledge collections) | done |
| 8 follow-ups: operator templates | later |
| 9. Catalog & lab: operator catalog in the CC (draft/publish, defaults), synced to boxes | done |
| 9. GGUF upload on the box's Models page | done |
| 9. Lab verification (lab boxes test catalog models) | postponed |
| 9. Ubuntu USB, AMD GPUs | next |

## Layout

```
packages/shared      Pydantic models shared by box and Command Center (the protocol)
packages/boxd        box service: OpenAI-compatible gateway, trace recorder, control panel backend, chat gate
packages/box-manager root daemon + installer: install chain, systemd, SSH/Tailscale/Wi-Fi/firewall, boxctl
packages/cc-api      Command Center service: operators, clients, boxes, wizard, device protocol, fleet
web/box-ui           control panel (React + Vite); builds into boxd's static/ folder
web/cc-web           Command Center UI (React + Vite); builds into cc-api's static/ folder
deploy/              Command Center hosting: Dockerfile, compose (Postgres, Caddy, daily backups)
build/bundle.py      self-contained per-platform bundles (boxd, box-manager, open-webui)
build/release.py     assembles a signed release (manifest.json + bundles; Ollama/Tailscale
                     pinned in build/upstream.toml); build/sign.py = release keys
build/addon.py       check, pack and seal add-ons (apps for boxes; SPEC §19)
installer/get.sh     the curl | sh bootstrap; installer/test/ = throwaway Ubuntu container
build/open-webui/    pinned Open WebUI version, upstream lock, reviewed license files
dev/                 dev-mode box + CC configs (data goes in dev/<name>/, gitignored), dev runners
```

## Development

Requirements: [uv](https://docs.astral.sh/uv/), Node 22+, and (optionally) a local
[Ollama](https://ollama.com). Without Ollama, set `engine = "fake"` in `dev/box1.toml`;
the fake engine echoes your message back.

```sh
uv sync                                   # Python 3.12 + all deps into .venv
(cd web/box-ui && npm install && npm run build)

uv run boxd users create you@example.com --admin --dev  # prints a temporary password
uv run boxd serve --dev          # control panel + API on :8081, chat gate on :3000
```

Open http://127.0.0.1:8081, log in with the temporary password and choose your own. On the
**Models** page install a chat model and an embedding model (the first of each becomes the
default, `assistant` / `embed`). **API → Connect an app** creates app keys.

**Chat (Open WebUI)** runs as its own process behind boxd's chat gate:

```sh
uv run build/bundle.py open-webui   # once: ~600 MB download, ~1.8 GB unpacked (no PyTorch)
dev/run-open-webui.sh box1          # Open WebUI on dev/box1/open-webui/open-webui.sock (env file from boxd)
```

Then use **Open Chat** in the control panel (http://127.0.0.1:3000). You're signed in as your
control panel user; Open WebUI is reachable only through the gate.

Every call through `/v1` (apps and Chat) is recorded in `traces.db` and shows up on the
**Training data** page (admins): review answers (👍/👎, corrections, tags) and export them as
fine-tuning JSONL. Turn recording off or set retention per app in **Settings**.

Call it like any OpenAI-compatible provider:

```sh
curl http://127.0.0.1:8081/v1/chat/completions \
  -H "Authorization: Bearer sk-box-…" -H "Content-Type: application/json" \
  -d '{"model": "assistant", "messages": [{"role": "user", "content": "Hello"}]}'
```

Other commands: `boxd users list|reset-password EMAIL`, `boxd apps create|list|disable`,
`boxd aliases list|set`, `boxd policy [default_only|any_installed]`.
`--dev` reads `dev/box1.toml`; `--dev=box2` reads `dev/box2.toml` (fake fleet); `--config PATH` for any file.

UI development with hot reload: `cd web/box-ui && npm run dev` (proxies `/api` and `/v1` to `:8081`).

### Command Center (dev)

The dev Command Center uses SQLite (`dev/cc/cc.db`); production uses Postgres (`deploy/`).

```sh
(cd web/cc-web && npm install && npm run build)
uv run cc-api operators create you@example.com --dev  # prints a temporary password
uv run cc-api serve --dev                             # http://localhost:9000
```

Log in, choose a password (TOTP is optional, in **Settings**), then **New box**: pick the
machine type, client, name, models and settings; it shows a claim code and a printable setup
card. To play the installer without a real machine, `dev/fake-install.py` enrolls a dev box
(both dev boxes have `cc_url` set to the dev CC):

```sh
uv run dev/fake-install.py ACME-XXXX-XXXX --box box1 --hardware this  # or spark|mac|pc
uv run boxd serve --dev                    # syncs config every 5 min, heartbeats every 60 s
uv run dev/fake-install.py BETA-XXXX-XXXX --box box2 --hardware spark
uv run boxd serve --dev=box2               # fake engine, ports 8082/3002
```

The box shows up in **Fleet** within a minute. `--usb-key uek_…` (from **Settings → Generic
USB key**) enrolls an unassigned machine instead; assign it from its page. Other commands:
`cc-api operators list|reset-password EMAIL`, `cc-api usb-key`, `cc-api migrate`.
UI hot reload: `cd web/cc-web && npm run dev` (http://localhost:5174, proxies to `:9000`).
Postgres locally: `podman compose -f deploy/dev.yml up -d` and set `CC_DATABASE_URL`
(`CC_TEST_DATABASE_URL` runs the cc-api tests against it).

Checks: `uv run ruff check . && uv run ruff format --check . && uv run pytest`

Bundles for this machine's platform: `uv run build/bundle.py boxd|box-manager|open-webui` →
`build/out/<component>-<version>-<os>-<arch>.tar.gz`. Bumping Open WebUI: see
[build/open-webui/README.md](build/open-webui/README.md) (re-check its license first).

### Real installer (box-manager), in a throwaway container

Never run the installer on your own machine (SPEC §16): it creates users, rewrites sshd,
ufw and hostname. Test it in the Ubuntu 24.04 + systemd container:

```sh
uv run build/sign.py keygen --out ~/dev-release.key      # once; prints the public key
for c in boxd box-manager open-webui; do uv run build/bundle.py $c --version 0.1.0; done
uv run build/release.py 0.1.0 --out build/out/releases/stable --sign --key-file ~/dev-release.key \
  --ollama ollama-linux-arm64.tgz:0.13.0 --tailscale tailscale_1.90.0_arm64.tgz:1.90.0
cp installer/get.sh build/out/ && (cd build/out && python3 -m http.server 8090) &
podman build -t rd-ubuntu-box installer/test
podman run -d --name rd-box --systemd=always --device /dev/net/tun --cap-add NET_ADMIN \
  --network pasta:-T,9000,-T,8090 -p 127.0.0.1:8088:80 -p 127.0.0.1:2222:22 rd-ubuntu-box
podman exec rd-box bash -c "curl -fsSL http://127.0.0.1:8090/get.sh | \
  BOX_GET_URL=http://127.0.0.1:8090 BOX_CC_URL=http://127.0.0.1:9000 BOX_RELEASE_PUBKEY=<pub> sh -s -- CODE"
```

Set `get_url = "http://127.0.0.1:8090/get.sh"` in the CC config so the wizard shows the
right command. The CC page follows each step live; afterwards the control panel is on
http://127.0.0.1:8088 and `ssh -p 2222 support-ro@127.0.0.1 boxctl status` works with the
operator key from **Settings → Support SSH keys** (if the order granted support access).
On the box: `boxctl status|health|logs|gpu|disk|models|restart`, `box-manager install --resume`.

**Updates in the container:** build the next release the same way (`--version 0.1.1`,
`build/release.py 0.1.1 --out build/out/releases/0.1.1 …`), put
`release_public_keys = ["<pub>"]` in the CC config, import
`http://127.0.0.1:8090/releases/0.1.1/manifest.json` on the CC's **Releases** page, roll it out
to the box's channel, then **Update now** on the box's page (or `sudo boxctl update --now` on
the box; `boxctl update` shows the attempt).

### Publishing a release

Once: make the signing key on your own machine (it never goes into the repo), store it as the
CI secret, and build its public key into box-manager and get.sh:

```sh
uv run build/sign.py keygen --out ~/release-signing.key    # prints the public key
gh secret set RELEASE_SIGNING_KEY < ~/release-signing.key
# add the printed public key to RELEASE_PUBLIC_KEYS (packages/shared/src/remote_deploy_shared/
# signing.py) and to RELEASE_KEYS in installer/get.sh, then commit that
```

Then each release: `git tag v0.2.0 && git push origin v0.2.0` (optional notes in
`docs/releases/0.2.0.md`). `.github/workflows/release.yml` builds, signs and publishes the
GitHub Release; the Command Center imports it within 30 minutes (`CC_RELEASE_REPO`), and you
roll it out from its **Releases** page.
