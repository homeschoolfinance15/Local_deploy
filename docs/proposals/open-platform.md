# Proposal: an open platform (run your own Command Center, plug in your own apps)

Status: **proposal for review** (2026-12-10). Nothing here is built yet. Once approved, the
decided parts move into [SPEC.md](../SPEC.md) and [ARCHITECTURE.md](../ARCHITECTURE.md) step by
step, as each one is built.

---

## 0. In plain words

The project becomes something **anyone can run**. One person can run any of these roles, or
several at once:

- **Command Center (CC):** manages boxes. It runs on *your own web address*, sends *your*
  updates, and carries *your* name and logo. An IT company runs one for its clients, and an
  office can run one for itself.
- **Box:** the AI machine in the office. It can be managed by a CC, or run **on its own with
  no CC at all**.
- **Publisher:** anyone who builds something for boxes: a changed version of the box software,
  or an **add-on**.

An **add-on** is an app, a background job or a set of AI tools that plugs into a box. The box
handles the hard parts for it:

- sign-in (the app is told who is using it);
- who may use it (the same groups as assistants);
- access to the box's AI (its own key, recorded in Training data);
- storage and backups;
- health checks and restarts;
- a settings form in the control panel;
- a tile on people's home page.

Each add-on runs in its own sealed compartment (a container). It can't touch the rest of the
box, and it can't reach the internet unless it asks up front and the box's manager allows it.

**One rule keeps this safe:** nothing runs code on a box unless it is sealed (signed) by a key
the box trusts. Command Centers hand things out; they don't vouch for them. So a hacked CC
still can't take over the boxes it manages. This is already how updates work today, and the
design keeps it.

---

## 1. Goals and non-goals

**Goals**
1. Anyone can host a CC on their own domain: one Docker Compose setup, a first-run screen, no
   code edits.
2. Each CC operator ships their own updates: the official ones, their own changed build, or
   both. Boxes only run what the operator signed.
3. A box works with no CC: one install command, updates itself, everything else on the box
   unchanged. It can join a CC later.
4. A developer can build an add-on in any language, try it on their laptop, package it, sign
   it, and have it appear on boxes. Their first one should take under an hour.
5. It scales:
   - a CC manages thousands of boxes;
   - a box runs dozens of add-ons;
   - many independent CCs and publishers exist without asking us for anything.

**Non-goals (for now)**
- A shared, hosted, multi-company CC (SaaS). Each organization runs its own CC; scale comes
  from many CCs, not one big one.
- Add-ons on macOS boxes (Linux first; see §4.4).
- An app store with payments or reviews. A **public index** (a list anyone can host) is
  enough (§4.8).

---

## 2. Roles, keys and trust (the core of the design)

```
                    signs (offline: laptop or CI)
 Publisher key ──► add-on package  ─┐
                                     ├─► CC distributes ─► box verifies before running
 Operator key  ──► release manifest ─┤     (no keys          (trust store, root-only)
               └─► publisher list  ──┘      needed)
```

**Keys** (ed25519, as today):

| Key | Who holds it | Signs | Notes |
|---|---|---|---|
| **Upstream key** | the open-source project | official releases | built into `box-manager` and `get.sh` as today |
| **Operator key** | each CC operator (laptop, CI secret, or hardware key) | their releases, their **trusted-publishers list**, add-ons they vouch for | made with `rd keys create`; the CC only holds the *public* half |
| **Publisher key** | each add-on developer | their add-on packages | can be the same as an operator key |

**The box's trust store** (`manager/state/trust.json`, root-only; replaces today's
`keys/release_pubkeys`):

```json
{ "version": 3,
  "roots":      [{"id": "up-2026", "key": "…", "name": "Upstream", "can": ["release", "addon"]},
                 {"id": "acme-it", "key": "…", "name": "Acme IT",  "can": ["release", "addon", "publishers"]}],
  "publishers": [{"id": "pub-7f…", "key": "…", "name": "Reminder Co", "can": ["addon"],
                  "granted_by": "acme-it"}] }
```

- **Roots** are set once, at install. They come from the install command the CC serves
  (§3.3), and the person running the install sees them printed.
- **Publishers** are added later through a **publisher list signed by a root** that has the
  `publishers` right. The CC delivers that list but can't write one itself. This is how an IT
  partner approves "Reminder Co may ship add-ons to my boxes" without signing every version.
- **Changing roots** (key rotation) needs a statement signed by an existing root: "add key B,
  drop key A after date D". Never just a CC setting.
- **Standalone boxes** (no CC): the box's own admin can add a publisher in the control panel.
  They see the key's fingerprint and type a confirmation. It's their machine, so it's their
  call.
- **Developer mode** (a box setting, off by default, shown as a red banner while on): installs
  unsigned add-ons from a file. Meant for developers' own test boxes.

**What a hacked CC can and can't do** (it holds no private keys):

| A hacked CC can | It can't |
|---|---|
| Offer signed releases and add-ons in a different order, or withhold them | Run new code on any box |
| Change settings, the model catalog, and branding | Downgrade a box (as today) |
| Deliver support SSH keys, but only on boxes where the client granted support access (as today) | Add a publisher or a root key |

**Easy mode** (optional, for an office running everything itself): the operator key can live
on the CC, encrypted with a passphrase that is asked for each time something is published. It
is decrypted in memory only for that request and never stored. The CC setup screen says
plainly what this gives up: whoever takes over the CC while you publish could sign code.

---

## 3. Part 1: run your own Command Center

### 3.1 First-run setup

`docker compose up` → the CC opens a one-time setup page (protected by a token printed in
the logs) that asks for:

1. **Your address:** for example `cc.acme-it.com`, plus the install address
   `get.acme-it.com`. Caddy gets certificates automatically, as today.
2. **Your name, logo and colors**, plus the support contact shown to clients (§3.4).
3. **Your operator public key:** paste the output of `rd keys create`, or choose easy mode.
4. **Where your releases come from** (§3.2): official only (the default), or official plus
   your own.
5. **The first admin account** (with two-factor login, as today).

Every value can still be set with `CC_*` environment variables, for automated setups.

### 3.2 Releases and where they come from

A **release source** is any place that holds a signed `manifest.json`. The CC can follow
several:

| Source | Use |
|---|---|
| Upstream (the project's GitHub releases) | official versions; verified with the upstream key |
| Your GitHub repo (a fork) | your changed build, made by the ready-made workflow in the fork |
| Any HTTPS folder (S3, a web server) | no GitHub needed |
| **Upload** in the CC | drag in a release folder built on your laptop |

- **The manifest gets a new field, `based_on`** (the upstream release a fork builds on), so
  the Releases page can show "Acme build 1.6.0-acme.2, based on 1.6.0".
- **Stages and channels stay as today** (none → lab → beta → stable), across all sources.
- **Files are served from wherever you like.** The manifest pins every file's SHA-256, so the
  download location needn't be trusted. The CC can mirror releases to its own storage (a
  folder or S3) so boxes don't depend on GitHub. Behind a CDN this scales to any number of
  boxes.
- **The `rd` command-line tool** (new, in `build/`, pip-installable) does the release work:
  `rd keys create`, `rd release build`, `rd release sign`, `rd release publish --to <cc|dir|s3>`.
  The GitHub workflow uses the same tool.

**Customizing without forking.** Most operators should never need a fork. Branding (§3.4),
add-ons (§4), the model catalog, defaults and settings cover most needs. A fork is for
changing the core itself.

### 3.3 The install command comes from your CC

Today `get.sh` has the address and keys written into the file. Instead, the CC serves it:

- `GET https://get.<your domain>/` returns `get.sh` with **your** CC address, release address
  and root keys filled in (the template lives in the repo; the CC fills it in when serving
  it).
- The box pages show the full command as today: `curl -fsSL https://get.acme-it.com | sudo sh -s -- ACME-…`.
- `get.sh` checks the installer download against those roots and passes them to
  `box-manager install`, which writes `trust.json`.
- **Claim codes get longer:** 12 random characters instead of 8. The CC also alerts on a
  burst of failed claims across all addresses (the brute-force gap found on 2026-12-10).

### 3.4 Branding

New CC settings: product name, logo, accent color, support contact and help link. They're
sent in `DeviceConfig` like other settings (cached, size-capped, images as data URLs ≤ 64 KB)
and used by:

- the box control panel and login page;
- the setup card;
- the console status screen;
- Chat (Open WebUI's name and logo, within its license: the Open WebUI name must stay
  visible above 50 users).

### 3.5 A box with no Command Center ("standalone")

```
curl -fsSL https://get.<anyone's domain or the project's> | sudo sh -s -- --standalone
```

1. The installer asks three questions on screen, or takes flags: box name, admin email,
   chat model (with a suggestion based on the hardware). It then runs the same steps as
   today. Enroll is skipped, as in today's local mode.
2. **Updates without a CC:** `box-manager` reads a **release feed** directly (`feed.json` next
   to the manifests: `{"stable": "1.6.0", "beta": "1.7.0-rc.1"}`, signed by the root). It uses
   the same update algorithm, window, back-off and rollback (ARCHITECTURE §4.3). Only the
   question "what should I run?" is answered by the feed instead of a CC check-in.
3. **The control panel gains the settings a CC would set:** update channel, update window,
   **Update now**, trusted publishers, and add-on sources.
4. **Joining a CC later:** in the control panel, choose Settings → **Join a Command Center**
   and paste a claim code. The box enrolls and keeps its data. Leaving a CC is the reverse:
   the CC revokes the box and the box goes back to standalone.

### 3.6 Command Center and box on one machine

Both run on the same computer:

- Caddy in front routes by name: `cc.<name>` goes to the CC, and the box's own names go to
  boxd.
- The box installer gets `--http-port` for setups where port 80 is taken.
- Documented as a recipe; no special code paths.

### 3.7 Scaling the Command Center

- **Load:** about 1 heartbeat per box per minute plus 1 check-in per 15 minutes. 10,000 boxes
  ≈ 180 requests/s of small JSON, which one cc-api process with Postgres handles.
- **More processes when needed:** cc-api is already stateless apart from its background
  loops (release polling, retention). Those take a Postgres advisory lock, so any number of
  cc-api processes can run behind Caddy and exactly one does the background work.
- **Heartbeats:** stored in a time-partitioned table (one partition per day; dropping a day
  is instant), replacing row-by-row deletes. Fleet views read a per-box "latest" row, as
  today.
- **Big files** (releases, add-on images) never pass through cc-api: they go through a CDN,
  object storage or a registry.

---

## 4. Part 2: add-ons

### 4.1 What an add-on can be

One manifest, any mix of these parts:

| Part | What it is | Where people see it |
|---|---|---|
| **app** | a web app with pages | a tile on My assistants (to be renamed **Home**), opens signed in |
| **tools** | abilities the AI can use (an MCP server) | in Chat and when making assistants (§4.9) |
| **job** | a background service with no pages (for example, sync a shared drive into Documents) | status in the control panel only |
| **settings** | a form the admin fills in | Control panel → Add-ons → the add-on |

Chat (Open WebUI) is registered as a **built-in app** in the same registry from day one, so
the home page, permissions and Fleet status treat it like any add-on. Moving it to an actual
add-on package is a later step (§6, B6), and it's the test that the framework is good
enough.

### 4.2 The package and its manifest

A package is a `.boxaddon` file: a tar of `addon.toml`, an icon, optional screenshots, and
optionally the container image itself (for boxes with no internet). There is a detached
signature, `addon.toml.sig`.

```toml
manifest_version = 1
id          = "com.reminderco.reminders"      # reverse-DNS, unique, never changes
name        = "Reminder writer"
version     = "1.2.0"                         # semver; updates only go forward
publisher   = "Reminder Co"
summary     = "Writes appointment reminders in your clinic's tone."
icon        = "icon.svg"
requires    = { box = ">=1.7", contract = 1 }  # box release and add-on contract version
platforms   = ["linux-amd64", "linux-arm64"]

[image]                                       # pinned by digest: the signature covers the image
ref = "ghcr.io/reminderco/reminders@sha256:3b1f…"

[app]
port   = 8080                                 # inside the container
health = "/healthz"
admin_path = "/admin"                         # optional: opened from the control panel
tile   = { label = "Reminders", description = "Write a reminder" }

[tools]                                       # optional (§4.9)
mcp = "/mcp"

[permissions]
ai       = true                               # gets its own key to the box AI
network  = "none"                             # none | lan | internet
memory_mb = 512                               # reserved; counted in the model fit (§4.4)
cpus      = 1.0
disk_mb   = 2048                              # its data folder's limit

[[settings]]
key = "clinic_name"   label = "Clinic name"   type = "text"     required = true
[[settings]]
key = "sms_api_key"   label = "SMS API key"   type = "secret"
```

The Pydantic model `AddonManifest` lives in `shared` (the contract, versioned like the device
protocol). Size caps and allowed values are checked on the box and on the CC.

### 4.3 The contract: what the box gives every add-on

**Environment** (set when the container starts):

| Variable | Value |
|---|---|
| `BOX_CONTRACT` | `1` |
| `BOX_ADDON_ID`, `BOX_ADDON_VERSION` | from the manifest |
| `BOX_API_URL` | the box AI for this add-on (OpenAI-compatible `/v1`, as for any app) |
| `BOX_API_KEY` | its own app key (an `apps` row with preset `addon`), so its calls are recorded and labelled in Training data and can be switched off like any app |
| `BOX_PUBLIC_URL` | where people reach it (for links it builds) |
| `BOX_DATA_DIR` | `/data`, its own persistent folder |
| `BOX_SETTINGS_FILE` | `/run/box/settings.json`: the admin's settings, secrets included (mode 0400) |

**On every request through the app gate** (§4.5), the gate removes any client-sent copies of
these headers and adds:

| Header | Meaning |
|---|---|
| `X-Box-User-Email`, `-Name`, `-Role`, `-Groups` | who is using it |
| `X-Box-User-Token` | a short-lived token (60 s) signed by the box, with the same facts, for apps that want to check the headers really came from the gate; the public key is at `BOX_API_URL/../box/keys` |

**Later, by permission** (contract v1 stays small; each addition is a new permission the admin
sees):

- `documents.read`: search the box's document collections;
- `users.read`: list people and groups;
- `notify`: show a message on someone's home page.

**Starter kits** (`addon-kit-python`, `addon-kit-js`) are about 100 lines each: they read the
headers, verify the token and call the AI. Plain HTTP works without them.

### 4.4 Runtime: how add-ons run on the box

- **Podman** (in Ubuntu 24.04 / DGX OS as `podman` 4.9; no Docker daemon) with **Quadlet**:
  each add-on becomes a systemd unit, so systemd's restarts, logs and limits apply as for the
  other services.
- **Only `box-manager` (root) installs, starts or removes add-ons**, through new allow-listed
  actions: `addon_install(package_path)`, `addon_remove(id, keep_data)`,
  `addon_set_enabled(id, on)`, `addon_logs(id, lines)`. `boxd` stays unprivileged and only
  asks.
  - Before anything runs, `box-manager` verifies the signature against `trust.json`, checks
  the manifest, and pulls the image **by digest** (or loads it from the package).
- **Isolation:**
  - each container runs with `UserNS=auto` (its own unprivileged user range, so root inside
    is nobody outside);
  - no extra capabilities, `NoNewPrivileges`, a read-only root filesystem where possible;
  - only its own data folder is mounted (`/opt/remote-deploy/addons/<id>/data`), never
    `data/` of the box.
- **Network**, per the `network` permission:
  - `none`: a private network whose only reachable address is the box AI and box API
    (nftables rule per add-on network);
  - `lan`: adds the office network;
  - `internet`: adds the internet.
  - The container's port is published on `127.0.0.1` only. People reach it through the gate.
- **Limits:** `memory_mb` / `cpus` become cgroup limits, and `disk_mb` is checked by
  box-manager (warn at 90 %, stop the add-on at 100 %).
- **Memory budget:** on unified-memory machines (DGX Spark, Macs), add-ons and models share
  the same memory. The model **fit** calculation subtracts the reserved memory of enabled
  add-ons. Installing an add-on that would push the default models into "won't fit" is
  refused with a plain explanation.
- **macOS:** Podman needs a Linux VM there. Add-ons are Linux-only until the macOS milestone,
  which picks Podman machine or Apple's container framework then.

### 4.5 The app gate (today's chat gate, made general)

Today's chat gate (ARCHITECTURE §3.7) already does exactly what every add-on app needs:

- login check;
- identity headers;
- HTTP and WebSocket proxying;
- logout handling;
- locked paths.

It becomes `boxd/appgate/`, serving **one port per app**:

- **Ports:** Chat stays on 3000, and add-ons get 3001–3099. Ports are assigned at install and
  kept; the firewall rule covers the range from the office network.
  - **Why ports and not paths** (`/apps/x/`): most web apps break when moved under a path.
  - **Why not names yet** (`x.box.local`): `.local` names for each app are unreliable on
    office networks. When HTTPS names arrive (milestone 11), apps move to `x.<box name>.<domain>`
    and the ports stay as a fallback.
- **Per-app access check:** the person must be an admin or share a group with the add-on
  (the same `access.py` as assistants). Otherwise they see a "not available to you" page.
- **What stays Chat-only:** the Chat-specific parts (Open WebUI's locked paths, sign-out
  handling) become a Chat profile of the gate.
- **The stale-token bug found on 2026-12-10** (an expired Chat token ending the control-panel
  session) is fixed in the shared code, so no app can trigger it.

### 4.6 Lifecycle

| Step | What happens |
|---|---|
| Install | verify signature → admin sees permissions in plain words → pull or load the image → create the data folder, app key and port → start → health check → tile appears |
| Settings | the form is built from `[[settings]]`; saving writes the file and restarts the add-on |
| Update | a newer signed version → back up its data folder (copy, the last 2 kept) → start the new image → health check → on failure, go back to the old image and restore the data, the same pattern as box updates. New permissions require the admin to approve them again first |
| Disable | stop it; the tile disappears; data is kept |
| Remove | stop it and delete the unit, port and app key; data deleted unless "keep data" (kept data is removed after 30 days) |
| Box update | add-ons keep running; after the update, each one's health is checked again |

The box reports each add-on's state (version, running or failed, health, memory used) in the
heartbeat, and the CC shows it on the box page and in Fleet alerts.

### 4.7 Where add-ons show up

**Box control panel:**
- **Home** (today's My assistants): tiles for the assistants and apps this person may use,
  Chat included.
- **Add-ons** (admins):
  - *Installed*: status, version, who can use it, permissions, settings, logs (last 200
    lines), update, disable, remove;
  - *Available*: from the CC's catalog, or from the box's own sources when standalone.
- **Settings → Add-on sources** (standalone boxes only): index URLs and trusted publishers.

**Command Center:**
- **Add-ons page:** import a package (by URL, upload, or from an index), see the publisher and
  signature, draft or published, and rollout stages like releases.
- **New box wizard:** default add-ons for new boxes.
- **Box page:** installed add-ons and their status.
- **Fleet:** add-on failures appear as alerts.

### 4.8 How add-ons reach boxes

- **From a CC** (the normal case): the operator publishes an add-on version in the CC, the
  box's config says which add-ons are available, and the box shows them under *Available*.
  The box admin installs them, or the CC installs them for the client (see the decision in §7).
- **Pushed installs** go through the existing check-in: the reply lists the add-ons the box
  should have and their versions, and box-manager reconciles, like releases. Each push shows
  in the box's activity log. A client can switch on "Ask me before my IT partner installs
  add-ons".
- **Indexes** (no central store): an index is a signed `index.json` listing packages and
  their download addresses, hostable on any static site, Git included. A CC or a standalone
  box can follow any number of indexes. The project hosts one community index, and anyone can
  host their own.
- **Images:** pulled by digest from any registry (GHCR, Docker Hub, the operator's own) or
  shipped inside the package. A CC can run a pull-through registry cache later, for many
  boxes on slow links.

### 4.9 AI tools (MCP)

An add-on with `[tools]` serves an MCP server ("streamable HTTP"). The box:

- lists its tools on the add-on's page;
- lets the admin turn them on for **assistants** (a "Tools" list next to Documents in the
  assistant form) and for **Chat** generally (by group);
- registers them with Open WebUI through the sync, as the box already does for models and
  document collections. People can't add tool servers in Chat themselves; the gate keeps
  blocking that, and add-ons are the supported way in;
- records each tool call in Training data as part of the conversation, which matters for
  fine-tuning agents.

To check during that step: the exact Open WebUI 0.14 tool-server settings the sync writes,
and how well small models choose tools (the A5 lesson: `qwen2.5:0.5b` needed "legacy" mode
to search documents reliably).

### 4.10 Developer kit

- **Starter:** `rd addon new` asks for a template (Python FastAPI, Node, static site, MCP
  tools only) and creates a working add-on: a page that greets the signed-in person, a
  button that asks the AI something, a health route, a Containerfile and an `addon.toml`.
- **Local testing:** `rd addon dev` runs it against a dev box (`boxd --dev`). The dev box's
  gate injects identity headers, so the developer sees exactly what production sends. Code
  reloads on save.
- **Packaging:** `rd addon build` builds the image, fills in the digest, writes the package
  and checks the manifest. `rd addon sign` and `rd addon publish --to <cc|index|dir>` finish
  the job.
- **Documentation:** a guide ("your first add-on in 15 minutes"), the contract reference, and
  two example add-ons in the repo:
  - "Hello box", the minimal case;
  - "Shared-drive sync" (a job plus settings: copies a network folder into a Documents
    collection).
- **Compatibility:** add-ons state the contract version they need. The box supports the
  current and previous contract version, so add-ons don't break on box updates.

### 4.11 Security summary for add-ons

- Signed by a key the box trusts, or developer mode on that box.
- Permissions shown in plain words before install, and again when an update asks for more.
- Each add-on has its own user range, no extra capabilities, its own folder, and limited
  memory, CPU and disk.
- No internet unless granted. Never reachable from the network except through the gate.
- Its AI use is recorded under its own app name, and can be switched off.
- Logs readable by admins; activity log for installs, updates and permission changes.

---

## 5. What changes in today's parts

| Part | Change |
|---|---|
| `shared` | `AddonManifest`, `TrustStore`, `PublisherList`, `ReleaseFeed`, `Branding`; `DeviceConfig` gains branding + available add-ons; heartbeat gains add-on status; check-in reply gains desired add-ons. Protocol version 2 (CC answers both 1 and 2 during the move) |
| `box-manager` | trust store (replaces `keys/release_pubkeys`), standalone feed updates, `--standalone`, add-on actions + Quadlet + nftables, add-on update/rollback |
| `boxd` | `chatgate/` → `appgate/` (multi-port, profiles); add-on registry (`addons`, `addon_groups` tables); Home page; Add-ons pages; branding; fit calculation counts add-on memory; standalone settings; join/leave a CC |
| `cc-api` | first-run setup; release sources (several, upload, mirror); served `get.sh`; branding; add-ons catalog + rollout; publisher lists; longer claim codes + global failure alert; advisory lock for background loops; partitioned heartbeats |
| `build/` | becomes the `rd` CLI (keys, release, addon); a fork workflow template |
| `get.sh` | becomes a template the CC fills in; `--standalone` |
| Repo | LICENSE, CONTRIBUTING, docs/self-hosting.md, docs/addons/ |

---

## 6. Build order

Each step is usable on its own, tested, and committed after approval, as today.

**A. Run your own (Part 1)**
- **A1:** License file + CONTRIBUTING; rename anything that assumes one operator.
- **A2:** Trust store in box-manager (roots, publisher lists, rotation) + the CC-served
  install command + 12-character claim codes and the global alert.
- **A3:** The `rd` tool (keys, release build/sign/publish) + several release sources in the
  CC (upstream, own repo, URL, upload, mirror) + `based_on`.
- **A4:** First-run setup page + branding end to end.
- **A5:** Standalone boxes: `--standalone`, feed updates, update settings in the control
  panel, join/leave a CC.
- **A6:** One-machine recipe + docs/self-hosting.md + CC scaling (advisory lock, partitioned
  heartbeats).

**B. Add-ons (Part 2)**
- **B1:** Contract + `AddonManifest` + app gate (chat gate generalized, stale-token fix) +
  Chat as a built-in app + Home tiles.
- **B2:** Runtime: Podman/Quadlet through box-manager, isolation, networks, limits, memory
  budget; Add-ons page; install from file in developer mode; settings, groups, AI key,
  health, logs, remove.
- **B3:** Signed add-ons, publisher lists, update/rollback; `rd addon` (new/dev/build/sign)
  + both examples + the guide.
- **B4:** CC add-ons catalog, rollout, default add-ons in the wizard, pushed installs,
  status in Fleet; indexes.
- **B5:** AI tools (MCP) in Chat and assistants.
- **B6:** Chat (Open WebUI) moved into an add-on package; the community index goes live.

**Then** back to C1 (AMD GPUs), the Ubuntu USB, macOS, and HTTPS names. HTTPS names also move
apps from ports to names.

**Spikes before starting:** a small throwaway trial before each step, so the step's plan rests
on facts.
- **Before B2:** Podman + Quadlet + `UserNS=auto` + the per-add-on nftables rule, on DGX OS
  and Ubuntu 24.04, in the installer test container. Can a `network = "none"` add-on reach
  boxd and nothing else?
- **Before B5:** Open WebUI 0.14 tool servers set by the sync; tool use with the small
  default models.

---

## 7. Decisions needed

| # | Question | Recommendation |
|---|---|---|
| 1 | License | **Apache-2.0** (anyone may use, change and sell it; patent protection). The alternative is AGPL (changed versions run for others must be shared) |
| 2 | Where operator keys live | **Off the CC by default** (laptop/CI via `rd`), with the passphrase "easy mode" as an option. Keeps "a hacked CC can't run code on boxes" |
| 3 | Add-on compartments | **Podman containers**, Linux first; macOS add-ons with the macOS milestone |
| 4 | How people reach add-on apps | **A port per app now** (like Chat), names with HTTPS names (milestone 11) |
| 5 | Can an IT partner install add-ons on a client's box without the client clicking? | **Yes by default**, logged on the box, with a client switch "Ask me first" |
| 6 | Order | **A1–A6, then B1–B6, then C1 (AMD)** |
