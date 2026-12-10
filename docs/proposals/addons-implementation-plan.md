# Add-ons: implementation plan (v1)

Status: **approved direction, ready to build** (2026-12-10). Background and the bigger picture:
[open-platform.md](open-platform.md). Where this plan and that proposal differ (package
format, how installs reach boxes), **this plan wins**. Fold each step into SPEC.md and
ARCHITECTURE.md as it lands.

## What v1 delivers

1. **A developer packages any app** (Python, Node, a database, a game, an agent: anything that
   runs in containers) as an **add-on**. An add-on is a folder with a standard Compose file
   and a short `addon.toml` (name, icon, which piece people open), packed into one
   `.boxaddon` file.
2. **Install it on a box three ways:**
   - **Command Center:** upload once, then roll out to many boxes at once;
   - **SSH:** `sudo boxctl addon install ./my-app` (a folder or a `.boxaddon` file);
   - (the control panel upload comes later).
3. **On the box:** it runs in containers, gets a door (a port with the box login in front),
   an AI key, and a tile on Home for the people allowed to use it. Admins see every add-on
   on the box: version, status, where it came from, who can use it, and logs.
4. **On the Command Center:**
   - **Add-ons page:** upload versions, roll out to everyone, a tag, clients or single boxes,
     and remove from them;
   - **status matrix:** which box has which add-on, at which version, running or failed;
   - **box page:** that box's add-ons and its tags;
   - **Fleet:** an alert when an add-on fails.

## Decisions taken (defaults; change only with the user)

| Topic | Decision |
|---|---|
| Runtime | Podman + Quadlet (systemd units), Linux only. Run as root by box-manager with `UserNS=auto`. |
| Format | Folder with `addon.toml` + `compose.yml` (a **safe subset** of Compose, §1.2) + icon; packed as `.boxaddon` (tar.gz). |
| Seals | **CC installs:** the package must be signed by a key the box already trusts for releases (`release.trusted_keys`: built-in + `keys/release_pubkeys`). The CC checks it on upload and the box checks it again. **SSH installs:** no seal needed (sudo = full control already). Publisher keys / trust store come later (open-platform A2). |
| Door | One port per add-on from **3001–3099**, assigned at install, kept for updates. boxd's gate listens on the whole range from startup; unknown port → 404 page. Chat stays on 3000. |
| Who sees it | Default **admins only**, until an admin picks groups in the control panel. A CC rollout may name groups (by name; unknown names are ignored and reported). |
| CC vs local | Each installed add-on has a `source`: `cc` or `local`. The CC only installs, updates or removes `cc` add-ons. A CC rollout for an id that's installed locally is **skipped and reported** ("installed locally"). |
| Timing | Installs, updates and removals from the CC apply at the next check-in (≤ 15 min). The box checks in again right after finishing, so the CC sees the result quickly. Not tied to the update window in v1. |
| Running | Always on (start-when-opened comes later). |
| Not in v1 | settings forms, AI tools (MCP), link add-ons, one copy per person, start-when-opened, control-panel upload, publisher keys/indexes, memory-budget enforcement (v1 only checks disk), macOS. |

---

## 1. The format (shared contract)

### 1.1 `addon.toml`
```toml
manifest_version = 1
id      = "reminder-writer"          # ^[a-z][a-z0-9-]{1,39}$, never changes
name    = "Reminder writer"          # ≤ 60 chars
version = "1.0.0"                    # semver; updates only go forward
summary = "Writes appointment reminders."   # optional, ≤ 200
icon    = "icon.png"                 # optional; png/svg in the folder, ≤ 256 KB
open    = "web:8080"                 # optional "<service>:<container port>"; none = no tile (background)
health  = "/healthz"                 # optional; default "/" (any answer < 500 = healthy)

[permissions]
network   = "none"                   # none | lan | internet   (default none)
ai        = true                     # default true: gets BOX_API_URL + BOX_API_KEY
memory_mb = 512                      # per add-on total, applied per service as a share (default 512)
cpus      = 1.0                      # default 1.0
```
Pydantic model `AddonManifest` in `packages/shared/src/remote_deploy_shared/addons.py`, with a
TOML loader (`tomllib`) and size caps.

### 1.2 `compose.yml`: the safe subset
**Allowed per service:**
- `image` or `build` (`context`, `dockerfile`);
- `command`, `entrypoint`;
- `environment` (map or list);
- `ports`: container ports only, as `"8080"` or `8080`; a host port is an error;
- `volumes`: **named volumes only**, `name:/path[:ro]`;
- `depends_on` (list or map with `condition: service_started`);
- `working_dir`, `user`.

**Top level:** `services`, `volumes` (named, no driver options).

**Everything else is refused** with a clear message naming the key: `privileged`,
`network_mode`, `cap_add`, `devices`, `pid`, `ipc`, bind mounts / host paths, `extra_hosts`,
`security_opt`, `volumes_from`, `secrets`/`configs` with files, …

**Caps:** ≤ 10 services, ≤ 20 volumes. The `open` service must exist and expose that port.

Model `ComposeSpec` in the same module.

### 1.3 The package (`.boxaddon`)
- A tar.gz whose **first member is `addon.toml`**, so the CC can read it without unpacking
  the rest. Then `compose.yml`, the icon, build contexts, and optionally `images.tar` (an
  OCI multi-image archive from `podman save --multi-image-archive`) for offline boxes.
- **Signature:**
  - `<pkg>.sha256` is a text file, `"<sha256 hex>  <file name>\n"`;
  - `<pkg>.sha256.sig` is ed25519 over that text, the same pattern `get.sh` uses for the
    box-manager bundle (`remote_deploy_shared.signing`);
  - so a multi-GB package is never read into memory to verify it.
- **Safe unpack** (one shared helper, tested with hostile archives): regular files and
  directories only, no absolute paths, no `..`, no links, ≤ 5,000 members, unpacked size
  ≤ 4× the package and ≤ free disk − 2 GB.

### 1.4 Packing tool: `build/addon.py`
- `check <folder|pkg>`: validates `addon.toml` + `compose.yml`.
- `pack <folder> [--images] [--out DIR]`:
  - writes `<id>-<version>.boxaddon` + `.sha256`;
  - with `--images`, it runs `podman build` for `build:` services and `podman pull` for
    `image:` ones, then `podman save` into `images.tar`.
- `sign <pkg>.sha256 --key-file KEY`: reuses `build/sign.py`'s key handling.

---

## 2. boxd: registry, door, UI

**2.1 Data.** Migration `0009_addons`:
```
addons(id TEXT PK, name, version, summary, icon BLOB NULL, icon_type, port INT UNIQUE NULL,
       open_service NULL, app_id → apps NULL, source 'cc'|'local', status, status_message,
       installed_at, updated_at)
addon_groups(addon_id → addons CASCADE, group_id → groups CASCADE) PK both
```
- New app preset `addon`: created and deleted only with its add-on. It can't be renamed or
  disabled from the API page, and its traces are labelled with the add-on name.

**2.2 CLI** (run by box-manager as `box`, like `boxd users create`):
- `boxd addons register --id … --name … --version … --source … [--icon FILE] [--open] [--groups "A,B"]`
  - prints JSON `{port, api_key}`;
  - the key is printed only on the first register or when rotated;
  - re-registering keeps the port and the key.
- `boxd addons set-status ID running|failed|stopped|installing [--message …]`
- `boxd addons unregister ID`: deletes the row, app and groups; frees the port.

**2.3 The gate.** Split `boxd/chatgate/proxy.py` into:
- **`boxd/appgate/core.py`** (shared): cookie login, identity headers (`X-Box-User-Email/Name/Role/Groups`,
  client copies stripped), HTTP + WebSocket proxy, re-check of open WebSockets every 60 s.
- **A Chat profile** (Open WebUI locks, sign-out handling, the env file, the sync). Its
  behaviour stays exactly as today; the existing tests must keep passing unchanged.
- **An add-on profile:**
  - one uvicorn server bound to every port of `settings.addon_ports` (default `3001-3099`;
    dev `3001-3010`);
  - the request's local port → `addons` row (enabled, running) → access check (admin, or
    shares a group; `assistants/access.py`);
  - forwards to `127.0.0.1:<upstream>`, where the upstream port is stored by box-manager in
    the registration;
  - not signed in → login with `next` back here; no access → a plain "not available to you"
    page; unknown or stopped → "This app isn't running" page.
- **Fix the stale-token sign-out bug in the Chat profile** before refactoring (its own
  commit, step 0). An expired or invalid Open WebUI token must not end the box session;
  only a sign-out Open WebUI confirms as this same person's ends it. Write the failing test
  first.

**2.4 Manager actions** (box-manager socket, allow-listed, models in `remote_deploy_shared.manager`):
`addons_status()`, `addon_logs(id, service, lines≤500)`, `addon_restart(id)`,
`addon_set_enabled(id, on)`. The in-memory dev stub implements them.

**2.5 UI** (`web/box-ui`):
- **Home:** tiles for Chat + the add-ons this person may use (icon, name, summary); a click
  opens `http://<host>:<port>/` in a new tab. `GET /api/ui/my` returns them.
- **Add-ons** (admins, new nav item): a table of every add-on with name, version, status,
  source (Command Center / installed on the box), who can use it (group picker, as for
  assistants), Open, Logs (a dialog with the last 200 lines per service), Restart,
  Turn off/on.
  - Remove is shown only for `local` add-ons and says to use `boxctl addon remove`.
  - CC add-ons say "Managed by your Command Center".
- **Heartbeat:** `addons: [{id, version, status}]` (only while health sharing is on; the
  check-in reports state regardless, §4.4).

---

## 3. box-manager: running add-ons

**3.1 Layout:**
```
/opt/remote-deploy/addons/
  state.json                         (root 0600: id → {version, previous, source, port, upstream_port,
                                       status, message, attempts, retry_at, installed_at})
  _downloads/                        (CC downloads, resumable; removed after install)
  <id>/versions/<v>/                 (unpacked package: addon.toml, compose.yml, contexts)
  <id>/data/<volume>/                (named volumes → bind dirs; owner mapped for UserNS)
  <id>/backups/<stamp>/              (data copies before updates; 2 kept)
  <id>/env                           (root 0600: BOX_* + api key; EnvironmentFile)
  _removed/<id>-<stamp>/             (data of removed add-ons; deleted after 30 days)
/etc/containers/systemd/rd-<id>-<service>.container, rd-<id>.network
```

**3.2 Install / update** (`box_manager/addons/`: `package.py`, `compose.py` →
`quadlet.py`, `runtime.py`, `state.py`). Every command goes through `System`, so the whole
flow is unit-tested with the recording runner.
1. Verify: the seal for CC packages; the sha256 for everything. Safe-unpack into
   `versions/<v>/`. Validate the manifest + compose subset. Check the disk.
2. Images: `images.tar` present → `podman load`; else `podman build` per `build:` service
   (tag `localhost/rd-<id>-<svc>:<version>`) and `podman pull` per `image:` (needs internet;
   a failure says so).
3. `runuser -u box boxd addons register …` → port + key. Write `<id>/env`.
4. Write Quadlet files:
   - per service: `Image=`, `Network=rd-<id>.network`, `Volume=<data dir>:<path>[:ro]`,
     `EnvironmentFile=`, `Environment=` from compose, `Exec=`/`Entrypoint=`, `UserNS=auto`,
     `NoNewPrivileges=true`, `PodmanArgs=--memory=… --cpus=…`;
   - the open service only: `PublishPort=127.0.0.1:<upstream>:<port>`;
   - `[Unit] After=/Requires=` from `depends_on`; `[Service] Restart=always`;
     `[Install] WantedBy=multi-user.target`.
   - The network: `rd-<id>.network`, internal unless `network` is `lan`/`internet` (see
     the spike, §3.5).
5. `systemctl daemon-reload` → start all → wait for health (open service: HTTP GET on the
   upstream port, `< 500` within 120 s; background add-ons: units active for 30 s) →
   `boxd addons set-status running`.
6. **Update** = backup data (`cp -a --reflink=auto`) → stop → new files/images → start →
   health. On failure → restore the data + previous version's units → start → report
   `rolled_back`.
7. **Failure** (no previous version) → stop, keep the files, `set-status failed` with the
   reason. Retry CC installs after 15 min, doubling, ≤ 24 h; a new version resets it.

**3.3 Remove:** stop → delete the units + network → `podman rmi` its images → move the data
to `_removed/` → `boxd addons unregister`. The daemon purges `_removed/` entries older than
30 days.

**3.4 `boxctl`** (root for changes; `--json` everywhere):
- `boxctl addon install <folder|file.boxaddon>`: a folder is packed in a temp dir first;
  source `local`; no seal needed.
- `boxctl addon list`, `boxctl addon logs <id> [service]`, `boxctl addon restart <id>`,
  `boxctl addon remove <id>` (local add-ons only; `--force` for CC ones, with a warning that
  the CC will put it back).

**3.5 Spike first** (½ day, in `installer/test/` with nested Podman; findings go into this
file before 3.2 is built). It must answer three questions; record each answer here, then
continue:
1. Quadlet + `UserNS=auto` + named-volume bind dirs work on Ubuntu 24.04 (podman 4.9) for a
   Postgres + Node pair.
2. A `network = "none"` add-on can reach boxd's `/v1` and nothing else. Try in this order:
   - an internal network + boxd also listening on that network's gateway address;
   - a normal network + an nftables rule allowing only the boxd port;
   - **fallback for v1:** `none` behaves like `internet`, and the control panel says so
     plainly.
3. Ubuntu's podman version supports every Quadlet key used. List the minimum.

**3.6 Firewall:** box-manager ensures the ufw rule "3001–3099/tcp from the private ranges",
at install and at every start (so updated boxes get it).

---

## 4. Command Center: upload, rollouts, status

**4.1 Data.** Migration `0005_addons`:
```
addons(id TEXT PK, name, summary, icon BLOB NULL, created_at)
addon_versions(addon_id → addons, version, manifest JSON, size, sha256, signature, key_id,
               path, uploaded_by, uploaded_at, withdrawn BOOL)   PK (addon_id, version)
addon_rollouts(id, addon_id → addons, action 'install'|'remove', version NULL for remove,
               target_kind 'all'|'tag'|'client'|'box', target_id TEXT NULL, groups JSON,
               created_by, created_at)          UNIQUE (addon_id, target_kind, target_id)
box_tags(box_id → boxes CASCADE, tag)          PK both; tag ^[a-z0-9-]{1,32}$
box_addons(box_id → boxes CASCADE, addon_id, version, state, message, source, reported_at)
               PK (box_id, addon_id)
```
- Files live in `CC_DATA_DIR/addons/<id>/<version>.boxaddon`; a new volume goes in
  `deploy/compose.yml`, and the daily backup includes it.

**4.2 Upload:** `PUT /api/addons/upload` streams the raw body to a temp file while hashing
(the box's GGUF upload is the model, `boxd/models/upload.py`).
- The signature comes in the header `X-Addon-Signature` (base64, over the `.sha256` text
  the CC rebuilds).
- Caddy: a path-specific `request_body max_size` for this route (`CC_ADDON_MAX_BYTES`,
  default 8 GB). Every other route stays at 1 MB.
- Checks: the signature against the release keys the CC trusts (`releases.trusted_keys`);
  the first member is `addon.toml` and it's valid; version not already uploaded. Then the
  file moves into place.
- Refusals say how to fix them, e.g. "Sign it: `uv run build/addon.py sign …`".

**4.3 Who gets what:** a pure function `desired_addons(box, client_id, tags, rollouts, versions)`
→ `{addon_id: Desired(version, groups) | REMOVE}`.
- Per add-on, the **most specific** rollout wins: box > client > tag > all. Between two
  tag rollouts, the newer one wins.
- A remove rollout at a more specific level beats an install above it.
- Withdrawn versions are skipped (the box stays where it is).
- One rollout per (add-on, target): a new one replaces it.
- Heavily unit-tested.

**4.4 Device protocol** (additive fields; protocol stays 1 — the models don't forbid extra
fields):
- `CheckinRequest.addons: list[AddonReport]` (id, version, state, message, source), capped
  at 100.
- `CheckinResponse.addons: list[DesiredAddon]` (id, version, url, sha256, size, signature,
  groups) and `addons_remove: list[str]`.
- `GET /device/addons/{id}/{version}`:
  - device token required;
  - only for a version this box is meant to have (add-ons can be private to one client);
  - a streamed file response with Range support, so downloads can resume.
- The check-in stores the reports in `box_addons`.

**4.5 Operator API** (`/api/addons…`, cookie + `X-CC-UI`):
- list, detail (versions, rollouts, per-box status), upload, withdraw a version;
- `PUT /api/addons/{id}/rollouts {target_kind, target_id, action, version, groups}`;
- `DELETE /api/addons/{id}/rollouts/{rid}`;
- `GET /api/addons/{id}/preview?…` (the boxes a rollout would change, with from → to);
- tags: `PUT /api/boxes/{id}/tags`.

**4.6 Screens** (`web/cc-web`):
- **Add-ons page:**
  - the list (name, latest version, how many boxes run it / failing);
  - **Upload**: the package + its `.sig` file;
  - detail: versions, rollouts, and **Roll out…**: pick a version, target (everyone / tags /
    clients / boxes, multi-select makes one rollout per target), and groups → preview
    "changes 7 boxes" → confirm;
  - a **status matrix**: box × version × state, with filters.
- **Box page:** a "Tags" editor and an "Add-ons" section (desired vs installed, state,
  message, "installed locally" ones listed too), with per-box **Add / Remove**
  (= box-level rollouts).
- **Fleet:** an "Add-ons" count column and an alert "add-on failed" (computed on read, like
  the other alerts).

**4.7 box-manager reconcile** (in `checkin_once`, after the release logic; never while a
release update is applying):
- desired vs `state.json` (source `cc` only):
  - install missing ones;
  - update older ones;
  - remove ones in `addons_remove`;
  - groups are applied through `boxd addons register --groups` on install only (afterwards
    the control panel owns them).
- One add-on at a time. Download → verify → §3.2. Check in again right after a change.

---

## 5. Examples, docs, tests

- **`examples/addons/hello-box/`**: Python (FastAPI). It greets the signed-in person from the
  headers and has a button that asks the box AI a question.
- **`examples/addons/notes/`**: Node + Postgres. Shared notes with a database, proving
  multi-service, volumes and `depends_on`.
- **`docs/addons.md`**: the developer guide (the format, the compose subset, what the app
  receives, pack / sign / install by SSH and by CC, troubleshooting). Also SPEC (new
  section), ARCHITECTURE (boxd, box-manager, CC, device API), and README.
- **Tests:**
  - shared: manifest, compose subset, safe unpack;
  - boxd: registry, CLI, gate routing / access / headers, UI routes, migrations;
  - box-manager: package, quadlet generation, install / update / rollback / remove with the
    recording runner, reconcile;
  - cc-api: upload checks, `desired_addons`, device endpoints, rollout API, preview;
  - web: typecheck + build.
- **End to end** (installer test container): the CC in dev, a box installed from a dev
  release, `hello-box` rolled out by tag. Check the tile opens signed in and an AI call
  appears in Training data. Then update to 1.0.1, break it (it rolls back), and remove it.
- Run the CI checks (lint, types, tests) before calling each step done.

## 6. Build order (one commit each, only after the user approves it)

0. Chat gate stale-token sign-out fix (test first).
1. Format + `build/addon.py` (§1).
2. boxd registry, CLI, gate split + add-on door, manager-action stubs, Home tiles, Add-ons
   page (§2). The gate is testable with a plain local web server registered by hand.
3. Spike (§3.5) → box-manager runtime + `boxctl addon` (§3). **SSH install works end to end.**
4. CC data, upload, rollouts, preview, screens (§4.1–4.6).
5. Device protocol + box-manager reconcile (§4.4, §4.7). **CC rollouts work end to end.**
6. Examples, docs, end-to-end test (§5).
