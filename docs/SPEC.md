# Remote Deploy — Product & Technical Spec (v1)

Status: milestones 1-8 built (forms since removed); milestone 8 follow-ups: model settings, usage and documents per assistant done (§13.2); milestone 9 in progress: the operator's catalog and GGUF upload done (§8.4, §14.1); the lab is postponed; Ubuntu USB and AMD GPUs next. Last updated: 2026-12-09 (control-panel admins are Chat admins, §13.1; assistants with documents, §13.2; GGUF upload on the box; operator catalog synced to boxes; forms removed; model settings and usage per assistant, §13.2; milestone 7 updates: §11, §12.3, §15; decisions on §18 Q2, Q3, Q12, Q13).
Internals (modules, schemas, algorithms): see [ARCHITECTURE.md](ARCHITECTURE.md).
Placeholders: `<domain>` = the operator's company domain (e.g. `yourco.com`).

---

## 1. What this is

A **local AI appliance** that an operator sets up and manages for client businesses.

- The operator picks a machine (custom PC, DGX Spark, Mac mini), configures it in their **Command Center**, runs one install command, and ships it.
- The client **plugs it in** (power + network) and, from any computer in the office, opens a web UI (the **control panel**) to manage models, create API keys, and review/export their recorded AI traffic ("training data"), and opens **Chat** (Open WebUI, with one login) to chat with the models and their documents.
- Any app that supports a **custom OpenAI-compatible base URL** (Hermes Agent, OpenClaw, a self-made harness, their own code) can use the box as its AI provider. Everything that goes through the box is recorded **per app, per model**, so the client can later fine-tune a model and deploy it back onto the box.
- The operator maintains every box remotely: monitoring, model catalog, software updates, and hands-on troubleshooting over Tailscale (by person or by AI coding agent), with the client's consent.

Business model: the client pays for a managed, private, on-premises AI that keeps improving. Client data never leaves the building unless the client exports it (or uses Chat's web search, which sends search queries out).

---

## 2. Glossary

| Term | Meaning |
|---|---|
| **Box** | A client machine running this software |
| **Command Center (CC)** | The operator's hosted dashboard + API |
| **`boxd`** | Main service on the box: client web UI, OpenAI-compatible gateway, traces, sync |
| **`box-ui`** | The client control panel (React), served by `boxd` |
| **Open WebUI** | Third-party chat app on the box (§13.1). Uses models only through `boxd`; keeps its own chat history |
| **Chat gate** | Part of `boxd`: the login-checking reverse proxy in front of Open WebUI (port 3000) |
| **`box-manager`** | Root service on the box: installer, updater, and a fixed list of admin actions. Not an AI agent |
| **`boxctl`** | Command-line tool on the box for status/health/logs, used by humans and AI agents over SSH |
| **App** | Anything calling the box API; identified by its own API key |
| **Alias** | Stable model name apps use (`assistant`), pointing at the current default model |
| **Trace / session** | A recorded API call / a group of calls forming one agent task or conversation |
| **Release** | A signed, tested set of component versions for every platform |
| **Claim code** | Single-use code linking a freshly installed machine to its config in the CC |
| **Group** | A set of the client's user accounts ("Front desk"); decides which assistants they get (§13.2) |
| **Assistant** | A ready-made chatbot the client's admin builds: base model + instructions, served by `boxd` as its own model name (§13.2) |
| **Power users** | Built-in group with the full Chat experience and the plain default model (§13.2) |

---

## 3. Platforms & hardware

Two operating systems only: **Linux** and **macOS**. No Windows.

| Machine | OS on the box | Engine | Install path | When |
|---|---|---|---|---|
| Custom PC / server, NVIDIA GPU | Ubuntu Server 24.04 (from generic USB) | Ollama (CUDA) | USB → install runs automatically | v1, first |
| Custom PC, AMD GPU (incl. Strix Halo) | Ubuntu Server 24.04 | Ollama (ROCm) | same | v1 |
| Custom PC, no GPU | Ubuntu Server 24.04 | Ollama (CPU) | same | v1 (small models) |
| NVIDIA DGX Spark (ARM64, 128 GB unified) | DGX OS (keep it) | Ollama (CUDA, arm64) | install command | v1 |
| Existing Ubuntu/Debian machine, cloud GPU VM | existing | Ollama | install command | v1 |
| Mac mini / Mac Studio (Apple Silicon) | macOS | Ollama (Metal), native | install command after Apple setup | v1, after Linux |

All code is shared; only a thin platform layer differs (`linux.py` / `darwin.py`: service manager, network, hostname, SSH users, firewall).

---

## 4. Technology & packaging

| Part | Tech |
|---|---|
| `boxd`, `box-manager`, `boxctl`, Command Center API | **Python 3.12**, FastAPI, httpx (async streaming), SQLAlchemy + Alembic, Pydantic |
| Box storage | SQLite (`box.db`, `traces.db`) |
| CC storage | Postgres |
| `box-ui`, CC web | React + TypeScript + Vite |
| Chat | **Open WebUI** (pinned upstream release, own bundle; §13.1) |
| Shared contract | `shared` Python package: Pydantic models for config, heartbeat, hardware profile, release manifest, catalog |
| Dependencies | `uv` with a locked `uv.lock` |
| Checks | ruff, pytest; frontend lint/tests |
| Builds | GitHub Actions |

**Native, not containers, on the box.** Everything runs as normal services (systemd on Linux, launchd on macOS) from versioned folders, updated Chrome-style by `box-manager`. Containers are reserved for later engines that need them (e.g. vLLM). The CC itself may run in Docker Compose.

**Self-contained Python bundles.** A box never uses the system Python and never installs from PyPI at the client's site. CI builds one bundle per platform (`linux-amd64`, `linux-arm64`, `darwin-arm64`): standalone Python (python-build-standalone) + locked dependencies + app code + built `box-ui` files. The Python code is identical everywhere; only the bundle differs. `box-manager` has its own bundle, separate from `boxd`'s, so it can replace `boxd` safely. **Open WebUI** has its own bundle too: standalone Python + upstream's locked package list for the pinned release, **without PyTorch** (all AI runs in Ollama through `boxd`), frontend source maps removed. About 1.8 GB installed / 430 MB download per platform (measured on linux-arm64, v0.14.0). Ollama is downloaded as the official build per platform + accelerator (CUDA / ROCm / Metal / CPU), version pinned by the release.

---

## 5. System overview

```
┌──────────────────────── CLIENT BOX ──────────────────────────┐
│  Browser ─┐        Client apps (Hermes, own harness…) ─┐     │
│           ▼                                            ▼     │
│  boxd (unprivileged user "box", port 80)                     │
│    /          box-ui (control panel)                         │
│    /api/ui/*  backend for box-ui                             │
│    :3000      chat gate → Open WebUI (login checked)         │
│    /v1/*      OpenAI-compatible gateway → records traces     │
│      │ localhost:11434                │ local socket         │
│      ▼                                ▼                      │
│  Ollama (localhost only)        box-manager (root)           │
│  Open WebUI (localhost only; models via boxd /v1)            │
│                                 install · update · admin     │
│  tailscaled · sshd (LAN + Tailscale only) · boxctl           │
│  data/: box.db · traces.db · settings · certs                │
└───────────────┬──────────────────────────────┬──────────────┘
   outbound HTTPS only (device token)          ║ Tailscale (operator → box)
                ▼                              ║
┌───── COMMAND CENTER (VPS) ──────┐   ┌──── OPERATOR LAPTOP ─────────┐
│ Fleet · New box · Catalog · Lab │   │ ssh support@<box>            │
│ Releases · Clients · Settings   │   │ AI coding agent via SSH      │
│ Postgres · Tailscale API        │   └──────────────────────────────┘
└─────────────────────────────────┘
```

**Who talks to whom:**
- Client browser and apps → `boxd`, over the office network. Works with no internet.
- Browser → chat gate (`boxd`, port 3000) → Open WebUI on localhost. Open WebUI → `boxd` `/v1` (its own app key) for chat and embeddings; it never talks to Ollama.
- `boxd` → Ollama on localhost. Ollama is never reachable from the network.
- `boxd` → `box-manager` over a local socket, for admin actions only.
- Box → CC: outbound HTTPS only (enroll, config sync, heartbeat, update check-in). The CC never connects into boxes and cannot run commands on them.
- Operator (or operator's AI agent) → box: SSH over Tailscale, only with the support key the client granted.

---

## 6. Provisioning: dashboard → shipped box

### 6.1 New box wizard (CC)
Operator enters:
- Client, **box name** (slug: `acme-dental` → `acme-dental.local`)
- **Machine type**: Custom PC / DGX Spark / Mac mini (the model list is filtered to what fits)
- **Models to preload** and the **default per category**, with a live memory/disk budget
- Optional custom model upload (GGUF) *(not built: upload it on the box's Models page instead, §8.4)*
- Network: Ethernet only, or Ethernet + Wi-Fi (name + password)
- Client admin email (temp password generated)
- Defaults: health sharing on/off, trace recording on/off, model policy (§8.3), support access granted at order time yes/no. These are **defaults**: once the client changes a setting on the box, the client's choice wins and later CC changes to it are ignored.
- Update channel + update window, feature flags

**Create** → config stored in the CC, a **claim code** generated (e.g. `ACME-7K2Q-M4XD`: client prefix + 8 unambiguous characters, single-use, 7-day expiry; a new code replaces the old one; a hardware mismatch doesn't burn it), and the CC shows **step-by-step instructions for the chosen machine** plus a printable **setup card + sticker** (box name, URL, QR code, admin email, temp password), printed from the browser.

### 6.2 Per machine
- **DGX Spark:** finish NVIDIA first-boot setup → Terminal → paste `curl -fsSL https://get.<domain> | sudo sh -s -- ACME-7K2Q`
- **Mac mini:** finish Apple setup screens → Terminal → same command
- **Custom PC:** boot the **one generic USB** (never customised per client). It installs Ubuntu unattended, then runs the installer in *unassigned* mode, enrolling with the fleet-wide **USB enrollment key** baked into the USB (rotated in CC Settings; rotating means rebuilding the USB); the machine appears in the CC as "New machine, unassigned" with its detected hardware; the operator clicks **Assign → client** and types the short **assign code** the machine shows on its screen (and in the install output), which proves it's the machine on their bench and not a look-alike enrolled with a leaked USB key. (Or install Ubuntu manually and paste the command.)
- **Bench checklist (custom PCs):** set BIOS "Restore on AC power loss → Power On".

The CC shows **live install progress** until **✅ Ready to ship**.

### 6.3 What the install does
`get.sh` is tiny: detect OS/arch → download the `box-manager` bundle → verify its signature → run `box-manager install --claim <code>`. `box-manager` then (each step idempotent, resumable after reboot):
1. Detect hardware (OS, CPU arch, GPU type, RAM, VRAM/unified memory, disk) → **hardware profile**.
2. **Enroll** with the claim code → receives device ID, **device token**, box config, one-time Tailscale key. Aborts if the hardware doesn't match the chosen machine type. Claim code is burned.
3. Prerequisites: NVIDIA driver if missing (`ubuntu-drivers`), AMD kernel driver check; nothing on DGX OS/macOS.
4. Create the directory layout and the `box` service user; install the assigned release (`boxd`, Ollama, Open WebUI, catalog).
5. Hostname + mDNS name `<box-name>.local`.
6. **Tailscale**: install `tailscaled` as a system service, join the operator's tailnet with the one-time key, hostname `<box-name>`, tag `tag:box`, key expiry disabled.
7. **Wi-Fi** if provided: saved as a NetworkManager profile if NetworkManager runs, otherwise as a netplan file; it connects at the client's site.
8. **SSH + accounts** (§7.3): client `admin` account, `support` and `support-ro` accounts; operator's support keys (CC **Settings → Support SSH keys**) installed only if support access was granted at order time (otherwise the client grants it later in Settings); firewall allows SSH only from the LAN and Tailscale.
9. **Always-on settings** (§10).
10. Client admin account in `boxd` with the temp password (must change on first login).
11. Download preload models (on the operator's fast bench internet), set aliases, load defaults.
12. **Self-test**: chat through the gateway, UI reachable, Open WebUI healthy behind the chat gate, Tailscale up, heartbeat accepted.
13. Report **Ready to ship**. The CC then deletes the Wi-Fi password and the admin temp password from its database (the Tailscale key is never stored: it's minted at enrollment and handed straight to the box).

**Required vs optional steps.** Only what the client needs to use the box is required: hardware detection, directory layout and services, `boxd` + Ollama, the client admin account, always-on settings, and the chat self-test. Everything else is **optional and never aborts the install**: Tailscale, Wi-Fi, SSH support key, model downloads beyond the first default, and enrollment with the CC (when the CC is unreachable or not set up yet, the install runs in **local mode** from a config file and enrolls later).
- A failed or skipped optional step is recorded with its error, and the result is **✅ Ready** or **⚠️ Ready with warnings** (e.g. "Remote access not set up: no Tailscale credentials in the CC").
- `box-manager` **retries** optional steps in the background (it asks the CC for a Tailscale key at every check-in until it has joined, so setting up Tailscale credentials in the CC is enough; no per-box button). A failed required step stops the install; re-running the same command (or `box-manager install --resume`) continues from that step.
- `boxctl status` and the client's Settings show each optional component as `ok / not set up / failed`.

### 6.4 At the client
- Plug in power + Ethernet (recommended; zero steps). Wi-Fi works if configured at the bench.
- The box reconnects to Tailscale and the CC by itself.
- Client opens `http://<box-name>.local` (or scans the QR) → logs in → sets a new password. **Open Chat** takes them to `http://<box-name>.local:3000`, already logged in.
- If `.local` doesn't work on their network: plug a screen into the box, and the status screen (§7.5) shows its IP address.

---

## 7. Access & networking

### 7.1 Two paths
1. **Client path — office network.** Control panel (port 80), API (`/v1`, port 80), Chat (port 3000), and the client's own SSH. No VPN, no accounts elsewhere. Works from day one.
2. **Operator path — Tailscale.** A private encrypted network between the operator's devices and every box, working through any router with no port forwarding. Used **only for hands-on access** (SSH by the operator or the operator's AI agent). Health reports, config and updates go over normal HTTPS, not Tailscale.

No inbound ports are opened on the client's router. Nothing on the box is reachable from the public internet.

### 7.2 Client controls (Settings → Access)
| Control | Effect |
|---|---|
| **Grant / Revoke support access** | Installs / removes the operator's SSH public key. Revoked = operator can't log in; tunnel stays up |
| **Disconnect / Reconnect tunnel** | Turns Tailscale off/on. Off = no path to the box at all; updates and health reports still work. Reconnect needs no new setup |
| **Change SSH password** | For the client's own `admin` SSH account |
| **Support sessions log** | When the operator connected and for how long |

The CC Fleet page shows `Support access: granted / revoked` and `Tunnel: connected / off` for each box.

### 7.3 SSH accounts on the box
| Account | Who | Auth | Rights |
|---|---|---|---|
| `admin` | Client (or their IT person) | Password set by client | sudo (with a UI note that manual changes may be overwritten by updates) |
| `support-ro` | Operator / operator's AI agent | Operator SSH key (when granted) | Read-only: `boxctl status/health/logs/gpu/disk/models` |
| `support` | Operator / operator's AI agent | Operator SSH key (when granted) | sudo: fixes, restarts, updates |

- SSH is reachable only from the LAN (private address ranges) and Tailscale, enforced by the firewall (ufw, default deny); password login allowed only for `admin`, and only from the LAN.
- All SSH sessions are logged (who, when, how long; commands for `support` accounts) and shown to the client as the support sessions log.
- The client's Settings shows their connection details (`ssh admin@<box-name>.local`, copy button).

### 7.4 AI agent troubleshooting
The operator can point an AI coding agent (e.g. Claude Code on their laptop, which is on the tailnet) at a box: *"Acme says chat is slow; SSH into `acme-dental` and find out why."*
- The agent uses the operator's SSH key; it starts as `support-ro` and only uses `support` for changes the operator approves.
- **`boxctl`** gives agents (and humans) structured answers instead of digging through the OS:
  `boxctl status` · `boxctl health` · `boxctl logs <service>` · `boxctl gpu` · `boxctl disk` · `boxctl models` · `boxctl restart <service>` · `boxctl update --now`. Every command supports `--json`.
- **Later:** a "fleet" MCP server on the operator's laptop exposing tools (`list_boxes`, `box_status`, `box_logs`, `box_health`, `restart_service`) built on the CC API (for metrics) and SSH over Tailscale (for actions). It does not give the CC command rights.

### 7.5 Screen & keyboard (optional, rarely needed)
- **Custom PC (Ubuntu Server, no desktop):** the console shows a **status screen**: box name, `http://<box-name>.local`, LAN IP, service status, default model, network/tunnel status, version, followed by a login prompt for `admin`.
- **DGX Spark / Mac mini:** the normal desktop; a shortcut opens the web UI.
- No desktop is installed on custom PCs.

### 7.6 HTTPS names (milestone 11)
- `https://<box-name>.boxes.<domain>`: public DNS record pointing at the box's LAN IP (reported in heartbeats); certificate via Let's Encrypt DNS-01, obtained by the CC and pushed to the box.
- Caveat: some routers block public names that resolve to private IPs (DNS-rebind protection) → fallback `http://<box-name>.local`.

### 7.7 Later
Wi-Fi setup hotspot (`AI-Box-Setup` + captive page), "find my box" page (`setup.<domain>`), client remote use from outside the office (employees reaching their assistants from home included: out of scope for milestone 8).

---

## 8. Gateway, models & engines (`boxd`)

### 8.1 OpenAI-compatible API
Base URL `http://<box-name>.local/v1` (HTTPS name later). Auth: `Authorization: Bearer <app key>`.

| Endpoint | v1 |
|---|---|
| `POST /v1/chat/completions` (streaming, tool calls) | ✅ |
| `POST /v1/completions` | ✅ |
| `POST /v1/embeddings` | ✅ |
| `GET /v1/models` (aliases + callable models) | ✅ |
| `POST /v1/audio/transcriptions` (dictation) | later (whisper.cpp) |
| `POST /v1/audio/speech` | later |

Ollama does the inference. `boxd` is the front door: it checks the key, identifies the app, resolves the model, forwards to Ollama, streams the answer back, records the trace, and adds `X-Box-Call-Id`. Ollama listens on localhost only, because on its own it has no authentication and its API would let anyone on the network delete or download models.

### 8.2 One API, three identifiers
| | Identifies | Example |
|---|---|---|
| Base URL | The box (same for every app) | `http://acme-dental.local/v1` |
| API key | **Which app** is calling (one key per app) | Hermes key, My Harness key |
| `model` field | **Which model** answers (per request) | `assistant`, `llama3.1:8b` |

Aliases in v1: `assistant` (chat) and `embed` (embeddings; required for document search in Chat); later `dictation`, `voice`. Apps use the alias, so changing the default model never requires reconfiguring apps. Custom models have their own names.

### 8.3 Model states & policy
- **Available** (catalog) → **Installed** (on disk) → **Running** (in memory).
- The default model per category is **always loaded** (pinned at boot, `keep_alive: -1`).
- **Model policy** (per box; operator sets the default, client can change it):
  - **Default only** (default value): only aliases are callable; other installed models are ready to become the default.
  - **Any installed model**: apps may request any installed model by name; Ollama loads it on demand (first call slower) and unloads idle models when memory is needed.
- Models page shows a memory bar of what's currently loaded.

### 8.4 Adding models
- **Catalog** (operator-verified): one click.
- **Ollama library**: by name.
- **Hugging Face**: GGUF repos via `hf.co/<user>/<repo>:<quant>`. Non-GGUF is out of scope (operator can convert as a service).
- **Upload**: GGUF file (e.g. their fine-tune), from the admin's browser on the Models page, under a name they choose (not a catalog model's name, not one already installed). Only files that start like a GGUF file are accepted. The box needs free disk for about twice the file's size plus 2 GB while it imports it; one upload at a time. Progress: the upload in the browser, then an install job (copy into Ollama, Ollama reads the file). The uploaded copy is deleted when the job ends (and at startup, if one was interrupted). The first model of a category becomes its default, as with downloads.
- **Fine-tunes (LoRA)** are delivered merged: a LoRA add-on can't be installed on its own, because the Ollama the boxes ship (0.40.21) no longer supports adapters (checked 2026-12-09: `/api/create` with `adapters` answers "LoRA adapters are no longer supported"). The operator merges the LoRA into its base model on their own machine (llama.cpp's `llama-export-lora`, or merge before converting to GGUF) and uploads the result as a whole model.
- Pre-checks: disk space and memory fit vs. the hardware profile.
- Labels: **Verified** (catalog) vs **Added by you** (best-effort support).
- **Where the catalog comes from:** a seed catalog ships with the code; the Command Center starts from a copy of it and the operator edits it there (§14.1). Only published entries leave the CC. Each published change gives the catalog a new version (`cc-1`, `cc-2`, …); a box sees the version in its config and fetches the new catalog (`GET /device/catalog`) on its next check, keeps it, and uses it after restarts. Boxes not connected to a CC keep the seed catalog. Removing a model from the catalog only changes its label on boxes that have it installed (it keeps working).

### 8.5 Engines
An engine interface lets new engines slot in behind the same API (ARCHITECTURE §3.1). v1: Ollama. Later: whisper.cpp (dictation), a TTS engine, **vLLM** as a "high-traffic" option for boxes with many concurrent users/agents on NVIDIA (chosen per box in the CC, invisible to apps).

---

## 9. Data on the box

### 9.1 Where everything lives
`data/` directory (Linux `/opt/remote-deploy/data`, macOS `/Library/Application Support/RemoteDeploy/data`), outside version folders, never touched by updates, backed up locally before each update.
- `box.db`: users, login sessions, apps/keys, aliases, settings, groups, assistants, usage counts
- `open-webui/`: Open WebUI's own data: chat history (`webui.db`), uploaded files, vector index (Chroma), its generated config (`open-webui.env`)
- `traces.db`: all recorded API traffic
- `models/`: model files

### 9.2 Chat history (Open WebUI)
- Chats live in **Open WebUI's own database** (`data/open-webui/webui.db`); each user sees only their own.
- Every model call Open WebUI makes goes through `boxd` with its app key, so it is also recorded as **traces** under the app "Open WebUI" (training data). Open WebUI forwards the user and chat ID (`X-OpenWebUI-User-Email`, `X-OpenWebUI-Chat-Id`), which `boxd` uses for session grouping.
- Open WebUI's background calls (title generation, search-query generation) are also recorded; Training data labels them so they can be filtered out.
- Deleting a chat in Open WebUI removes it from chat history only; its traces follow trace retention.

### 9.3 Trace recording
**Every text-model API call through the gateway is recorded** (voice later), organised **App → Model → Sessions**.
- Recorded: full request (messages, tools, params), full response (streams reassembled), tool calls, token usage, latency, status, app, alias + actual model, timestamps, session, tags, feedback.
- **App identification = API key.** Clients create one key per app in **API → Connect an app**: presets (Hermes Agent, OpenClaw, …) with paste-in instructions, or **Other** with a custom name (e.g. a self-made harness). Chat is the built-in app "Open WebUI" (created automatically; its key is managed by `boxd`). Requests without a valid key are rejected. Renaming an app relabels its traces. The UI warns that sharing one key between apps mixes their traces.
- Only apps that allow a custom OpenAI-compatible base URL are supported. Others are out of scope.
- Recording is **on by default** per app; the client can turn it off per app. Retention per app (30 days / 1 year / forever).
- **Session grouping:** `X-Session-Id` / `X-Trace-Id` header if sent (Chat: Open WebUI's chat id); otherwise automatic prefix matching (agents resend the conversation so far; a call extending a recent call's conversation from the same app is the same session).
- Embedding calls are recorded too (input text, not the vectors) but belong to no session; Training data shows their count per model.
- **Optional headers** for self-made harnesses: `X-Session-Id`, `X-Box-Tags: a,b`, `X-Box-Agent: planner` (sub-label shown as a sub-folder).
- **No redaction or masking.** Traces are stored and exported exactly as recorded.

### 9.4 Training data page & export
- Tree **App → Model → Sessions**; session detail shows every step (prompts, tool calls, results, answer).
- Filters: app, model, date, tag, rating, text in the first message; Chat background tasks (titles, tags, follow-ups) hidden unless asked for. Stats: sessions, reviewed, marked good, marked bad.
- Review: 👍/👎, correct an answer, add tags, delete a session. Feedback API: `POST /v1/box/feedback {call_id | session_id, rating, correction?}` (`session_id` may be the app's own `X-Session-Id`; without `call_id` a correction replaces the session's last answer).
- **Export** any filter as fine-tuning JSONL (OpenAI chat format incl. tool calls; corrections replace originals) or raw JSON. What the client does with it (fine-tune, give to the operator, share, sell) is their choice.

### 9.5 Fine-tune loop (later)
Export → LoRA fine-tune (operator service on rented GPU; on-box for small models later) → compare new vs current on held-out traces → upload as custom model → set as default (apps keep using `assistant`) → old model kept for undo.

### 9.6 Backups (later)
v1 keeps everything on one disk. Roadmap: backup to a USB drive / office NAS, and optional client-encrypted off-site backup.

---

## 10. Always-on behaviour

| | Linux | macOS |
|---|---|---|
| Start at boot, no login, restart on crash | systemd units (`Restart=always`, enabled) | LaunchDaemons (`RunAtLoad`, `KeepAlive`) |
| Services | `ollama`, `boxd`, `open-webui`, `box-manager`, `tailscaled` | same; Ollama **CLI server** (not the menu-bar app), Tailscale **`tailscaled` daemon** (not the App Store app) |
| Never sleep | mask sleep/suspend/hibernate targets | `pmset` sleep 0 (display may sleep), wake on network |
| Power back after outage | BIOS setting (bench checklist) | `pmset autorestart 1` |
| OS updates | security patches automatic (`unattended-upgrades`); kernel + NVIDIA driver **held**, shipped via releases; reboots only in the update window | macOS security responses allowed; macOS upgrades off, shipped via releases |
| Disk encryption (optional) | LUKS with **TPM auto-unlock** (boots unattended) | FileVault **off by default** (it blocks unattended boot); on request with the caveat explained; planned restarts use authenticated restart |
| Self-healing | systemd watchdog; `box-manager` health checks restart services; journald size capped | `box-manager` health checks; log rotation |

To verify early on real hardware: Ollama's Metal GPU access when running as a LaunchDaemon with no user logged in (fallback: auto-login hidden service user).

---

## 11. Updates

### 11.1 Build & publish
Push a tag `v<semver>` (`v0.2.0`, `v0.3.0-rc.1`) → **GitHub Actions** (`release.yml`) runs the tests, builds the `box-manager`, `boxd` and `open-webui` bundles natively on `linux-amd64` and `linux-arm64` (our bundles take the release version; `open-webui` keeps the upstream version, with a `-N` suffix when only our launcher changes) → `build/release.py` writes `manifest.json` and **signs it** with the operator's ed25519 key (the `RELEASE_SIGNING_KEY` CI secret; never in the repo or on the CC; CI refuses a key boxes don't trust) → a **GitHub Release** in this repo with the manifest, its `.sig` and the bundles (decided 2026-12-09, §18 Q3). A tag with `-` becomes a GitHub pre-release. Release notes: `docs/releases/<version>.md`. The CC pulls new releases from the GitHub API every 30 min (or on **Check GitHub now**), verifies the signature and stores them at stage "none"; nothing is offered to boxes until an operator stages it. A release can also be imported by URL (dev, other hosting).

Signatures: ed25519 over the exact file bytes, base64 in `<file>.sig`. The public keys are built into `box-manager` (`RELEASE_PUBLIC_KEYS`) and `get.sh`; more than one may be listed, so a new key can be rolled in before the old one is dropped. The signing key is made once on the operator's laptop (`uv run build/sign.py keygen`).

### 11.2 Manifest
```json
{
  "release": "1.6.0",
  "components": {
    "box-manager": { "linux-amd64": {}, "linux-arm64": {} },
    "boxd":        { "linux-amd64": {}, "linux-arm64": {} },
    "open-webui":  { "linux-amd64": {}, "linux-arm64": {} },
    "ollama":      { "linux-amd64-cuda": {}, "linux-amd64-cpu": {},
                     "linux-arm64-cuda": {}, "linux-arm64-cpu": {} },
    "tailscale":   { "linux-amd64": {}, "linux-arm64": {} }
  },
  "catalog": "v23",
  "min_protocol": 1,
  "notes": "## What's new\n…"
}
```
Each entry: `{version, url, sha256, size}`. `url` is relative to the manifest (our bundles, stored in the same release) or absolute: Ollama and Tailscale are upstream's official builds, downloaded from upstream with the SHA-256 and size pinned in `build/upstream.toml` (Ollama's builds are larger than a GitHub Release file may be; `box-manager` unpacks its `.tar.zst`). `box-ui` is one build, embedded in every `boxd` bundle. `open-webui` entries carry the **upstream version** (e.g. `0.14.0`); bumping it is a deliberate release step that includes re-checking its license (§13.1). The `box-manager` bundle is also under a fixed name, `box-manager-<os>-<arch>.tar.gz`, with a signed `.sha256` file, for `get.sh`. macOS (`darwin-arm64`) entries come with milestone 10.

### 11.3 On the box (`box-manager`)
1. Every 15 min: check in with the CC: "I'm on 1.5.0, here is my last update attempt; what should I run?" The **CC decides** (stages, pins, window).
2. A newer target (**never a downgrade**: database migrations only go forward) inside the box's update window (local time, e.g. 02:00–05:00 in the box's time zone; may cross midnight) → download the manifest and **verify its signature** with the keys built into `box-manager` before reading it → download this platform's changed components → **verify size and SHA-256** → unpack into `versions/<v>/` next to the running one (nothing running is touched; not enough disk → fail before anything stops).
3. Note which health checks pass now → stop Open WebUI and `boxd` (and any other changed service) → **back up the databases** (`box.db`, `traces.db`, `open-webui/webui.db`; root-only, last 2 kept) → switch `current` → start (migrations run on start).
4. Health check (`boxd`, Ollama, Open WebUI, a test chat through the gateway) until every check that passed before the update passes again (and `boxd` always; up to 4 min). Pass → report, prune old versions (2 kept). Fail → switch back, restore the databases, restart, report "rolled back" with the reason.
5. `box-manager` updates itself last: it keeps the previous version linked, switches, and exits; systemd starts the new one, which confirms itself. If the new one keeps failing to start, systemd runs a small rollback unit that switches back to the previous version; it then reports the failure.
6. A failed release is retried after 15 min, doubling up to once a day. **Update now** in the CC skips the window (not the back-off); `sudo boxctl update --now` on the box skips both. `boxctl update` shows the last attempt.

### 11.4 In the CC
**Releases** page: every imported release with its notes, signing key, stage and how many boxes run it or are failing on it. Stages: **none** ("Not rolled out") → **lab** ("Lab boxes") → **beta** ("Lab + beta") → **stable** ("Everyone"). A box follows its update channel (§6.1 config: `lab` follows lab+beta+stable releases, `beta` beta+stable, `stable` stable only) and is offered the newest release at those stages. **Withdraw** stops offering a release (boxes already on it stay; there are no downgrades). Per box (**Box → Updates**): current release, last attempt, pin to a release, **Update now**. A failed update is a box event, and a Fleet alert until the box is on that release or is no longer meant to get it (withdrawn, pinned elsewhere, or a newer release rolled out). After an update the client's admins see **What's new** (the release notes) in the control panel.

---

## 12. Box ↔ Command Center communication

### 12.1 Channels (the box always initiates)
| Channel | From | Frequency | Content |
|---|---|---|---|
| Enroll | `box-manager` | once | claim code + hardware profile → device ID, token, config, Tailscale key |
| Install progress | `box-manager` | during install | step + status for the live wizard view |
| Config sync | `boxd` | every 5 min (ETag); within 60 s when heartbeats run (the heartbeat reply carries the current config ETag) | catalog version, feature flags, settings; the request says whether health sharing is on, so the CC shows "Reporting off" without heartbeats |
| Catalog | `boxd` | when the config's catalog version differs from the box's | the published model catalog (≤ 300 models; ETag = version) |
| Heartbeat | `boxd` | every 60 s, **only if health sharing is on** | see §12.2 |
| Update check-in | `box-manager` | every 15 min, **always** | box ID + current versions → desired release + the operator's current support keys (none for unassigned machines) |
| Remote access | `box-manager` | at each check-in until Tailscale is joined | → one-time Tailscale key, or why there isn't one (rate-limited: 1 key per box per 10 min) |
| Assignment | `box-manager` | during install of an unassigned machine (USB key) | polls until the operator assigns it → box config |
| Lab jobs | `boxd` on lab boxes | polling | model verification jobs + results |

### 12.2 Heartbeat contents
Release, uptime, CPU/RAM/GPU/VRAM/disk usage, loaded and default models, request counts, latencies, errors, trace storage **size**, LAN IP, tunnel status, support-access status. **Never prompts, responses, chats, traces, or documents.**
Client Settings → **Share health info** off → heartbeats stop; the CC shows "Reporting off". The page states plainly that the update check-in (box ID + version only) continues, because it's needed for updates and security fixes.

### 12.3 Security
- **HTTPS** for everything; the box verifies the CC's certificate.
- **Device token** per box: random, issued at enrollment, stored 0600 on the box (owned by the `box` service user, because unprivileged `boxd` syncs with it), stored **hashed** in the CC, revocable from the CC.
- **Minimal data:** health numbers only.
- **The CC can't control boxes:** it can only state desired release, flags, catalog, and settings (schema-validated). No command execution. Combined with signed releases, a compromised CC cannot run code on boxes: it can only offer releases the operator signed, and boxes never move to an older one (so it can't push a box back onto a release with a known flaw). **One exception:** the CC delivers the operator's support SSH keys, so on boxes where the client has granted support access, whoever controls the CC can add a key and log in as `support` (sudo). Boxes accept only plain single-line public keys (no `command=`/`from=` options, no extra lines). Open question 13: pin or sign the operator keys.
- Later: per-box certificates (mutual TLS) instead of tokens.

---

## 13. Client UI (`box-ui`)

| Page | Contents |
|---|---|
| First run | Log in with temp password → set new password → welcome |
| Home | Everyone lands here: cards for the assistants their groups give them (§13.2) and tiles for the add-ons shared with them (§19.2) |
| Open Chat | Button/link to Chat (Open WebUI, §13.1) at `http://<box-name>.local:3000`, already logged in |
| Models | Catalog by category with plain-language cards (good for, speed, quality, memory, context in pages, languages, license); fits / tight / won't fit for this box; install with progress; set default; remove; Add model (Ollama / Hugging Face / upload); memory bar |
| API | Base URL; **Connect an app** (preset or Other → named key); copy buttons; examples (curl, Python, JS); optional headers; feedback API |
| Training data | §9.4 |
| Assistants | Admin page to build them and choose which groups get them (§13.2) |
| Add-ons | Admin page: every add-on on the box, its status, where it came from, who can use it, logs, restart, turn off/on (§19.2) |
| Settings | Users (admin / user roles); **Groups** (§13.2); **Access** (§7.2: support access, tunnel, SSH password + connection details, sessions log); Share health info; trace recording + retention per app; model policy; Wi-Fi; box info (name, version, hardware) |
| What's new | Release notes after updates |

Roles: **admin** (everything) and **user** (Home, Open Chat, API docs). What a user gets in Chat depends on their groups (§13.2). Feature flags from the CC can show/hide features.

### 13.1 Chat: Open WebUI
Chat is **[Open WebUI](https://github.com/open-webui/open-webui)**, run as its own service instead of a chat screen we build. It gives clients a mature chat app: history, search, file upload and document chat (RAG), knowledge collections, tools, and agent features.

**How it connects**
- Listens only on a unix socket in the `box`-owned data directory (no TCP port). Browsers reach it through the **chat gate** in `boxd` on port 3000.
- Uses models **only through `boxd`**: `OPENAI_API_BASE_URL` = `boxd` `/v1`, with the key of the built-in app "Open WebUI". Its Ollama connection is turned off. So every chat and embedding call is recorded as traces and follows the model policy.
- Sees only chat aliases (`assistant`; `embed` is hidden from its model list). Default model `assistant`.

**Documents & RAG** (all local, all models via `boxd`)
- Text extraction (PDF, Word, Excel, PowerPoint, OCR of scans) runs inside Open WebUI.
- Embeddings: `RAG_EMBEDDING_ENGINE=openai` → `boxd` alias `embed` (an Ollama embedding model). No PyTorch and no model downloads inside Open WebUI.
- Vector index: **Chroma**, embedded (files in `data/open-webui/vector_db`). No separate database service.
- Verified with v0.14.0: PDF upload → extraction → Chroma → answer, every AI call through `boxd`.
- Every box therefore needs an embedding model installed and the `embed` alias set (catalog default).

**Single sign-on** (Open WebUI "trusted header" mode)
- The chat gate checks the `boxd` login cookie (cookies are shared across ports on the same host). Not logged in → redirect to the control panel login, then back to Chat. Temp password not changed yet → redirect to the control panel.
- Logged in → the gate strips any incoming `X-Box-User-*` headers and adds `X-Box-User-Email`, `X-Box-User-Name`, `X-Box-User-Role` (`admin` for control-panel admins, else `user`). Open WebUI creates the account on first visit and applies the role at every sign-in; the sync (§13.2) also applies it to sessions already open.
- Accounts map **by email**. Users are managed in the control panel.
- **Control-panel admins are Open WebUI admins** (decided 2026-12-09): the office's admin gets Open WebUI's admin panel too (its settings pages, admin-only Functions, an overview of users and Workspace items). Three things keep the box in charge:
  - **Other people's chats stay private:** `ENABLE_ADMIN_CHAT_ACCESS=false` and `ENABLE_ADMIN_EXPORT=false` (no reading or exporting others' chats), and the chat gate refuses the admin lists of ratings (a rating carries a copy of the chat) and the per-person activity page.
  - **Nothing goes around the box:** the chat gate refuses changes to AI connections (OpenAI/Ollama, direct connections), connectors and tool servers, remote machines, code execution, pipelines, image/video/voice services, the document settings (embedding engine, extraction services, resets) and config import. Open WebUI would otherwise apply them until its next restart.
  - **The control panel stays in charge of people:** the gate refuses adding, editing or deleting accounts, sign-in settings, default permissions and groups or their members in Open WebUI; the sync undoes role, group and assistant changes made there anyway.
  - Other admin-panel settings work, but only until Open WebUI restarts (box restart or update), because the generated env file is the only source of its settings. Functions run Python on the box like tools (§13.1, accepted risk §18 Q12) and can call outside services, like tools.
  - Verified with Open WebUI 0.14.0 on 2026-12-10: the office admin signs in to Chat as admin and staff as users; the admin can't open, list or export a staff member's chat; adding an outside AI connection, changing default permissions or making someone admin in Chat is refused; banners, Functions and reading the settings work; demoting an admin in the control panel takes away Chat's admin pages on their already-open session.
- If the browser's Open WebUI session belongs to a different email than the `boxd` login, Open WebUI rejects it and signs in again. Signing out of Chat also signs out of `boxd`, except when the Chat session being signed out is someone else's (that's Open WebUI clearing a previous person's session on a shared browser): the gate asks Open WebUI first.
- Password changes inside Open WebUI are disabled (trusted-header mode); passwords live in `boxd`.

**Full Open WebUI experience, a few locks.** `boxd` generates `data/open-webui/open-webui.env`, the only source of Open WebUI's settings (`ENABLE_PERSISTENT_CONFIG=false`: anything changed in its UI is reset on restart). **Power users** (§13.2) get everything an Open WebUI admin would normally switch on (decided 2026-12-09: as close to the normal experience as possible): Workspace (custom models, knowledge collections, prompts, **tools, skills**, with import/export and sharing), web search, channels, notes, memories, automations, code interpreter, voice typing (local Whisper; its model downloads once on first use) and read-aloud. Only these stay locked, because they protect the box: models only through `boxd` (`ENABLE_OLLAMA_API=false`, `ENABLE_DIRECT_CONNECTIONS=false`), models only when shared with the person's groups (`BYPASS_MODEL_ACCESS_CONTROL=false`, §13.2), accounts only from the chat gate (`ENABLE_SIGNUP=false`; only control-panel admins are Open WebUI admins, with the locks above), no Open WebUI API keys (`ENABLE_API_KEYS=false`; apps use `boxd` `/v1`), `ENABLE_FORWARD_USER_INFO_HEADERS=true`, no update banner or telemetry. Not available: image generation (no image model on the box); admin-only Functions are for control-panel admins. Everyone else gets the locked-down Chat of §13.2.

- **Web search** uses Open WebUI's keyless provider (the `ddgs` library, pinned to its Yahoo backend). It scrapes search engines, which often block it; in testing it worked intermittently. Reliable search needs a search API provider (e.g. Brave Search API, Tavily, or a SearXNG instance), configured by the operator: open question 8. Search queries leave the box.
- **Tools and skills run Python on the box** (as the Open WebUI service user). Only Power users (§13.2) can add them. Open WebUI runs as the same OS user as `boxd` (`box`), so a tool can read and change `boxd`'s data (`box.db`, traces, the device token) and reach box-manager's socket: in effect a Power user can make themselves a control-panel admin, and an admin can get root through the client's SSH account. **Accepted (decided 2026-12-09, §18 Q12):** Power user is meant for the client's own admin, the person who runs the box for their office and already controls it, so this gives them nothing they don't have. The control panel warns about it on Settings → Groups, so nobody else is made a Power user by accident. A separate OS user for Open WebUI stays possible later.

**License** (checked for v0.14.0, 2026-12-09). BSD-3-Clause plus a branding clause: the "Open WebUI" name and logo must not be removed, changed or obscured, except for deployments under 50 users per 30 days or with an enterprise license. Selling boxes that include it is allowed. Our obligations:
- Keep its branding visible; no rebranding, theming that hides it, or embedding that crops it (we link to it as its own page; `WEBUI_NAME` stays default).
- Ship its `LICENSE`, `LICENSE_HISTORY`, `LICENSE_NOTICE` and third-party licenses in the bundle and show them on the control panel's About page.
- Don't use its name to imply endorsement of our product.
- **Re-check the license before every version bump**; if it changes for the worse, stay on the last acceptable version or switch chat apps (it only depends on the OpenAI-compatible API).

**Later:** dictation/voice through `boxd` (`/v1/audio/*`, recorded as traces; today Open WebUI transcribes locally itself), a reranker through `boxd`, trimming unused packages from the bundle (e.g. Playwright, which the default web loader doesn't need).

### 13.2 Assistants and groups (milestone 8)

The client's admin builds ready-made AI helpers for their employees **in the control panel** (never in Open WebUI) and decides who gets which. Employees log in and see only what their groups give them.

**Groups** (Settings → Groups)
- Name (plain ASCII, no commas, at most 64 characters: it travels in an HTTP header to Chat), optional description, members. A user can be in several groups. Accounts themselves are still made in Settings → Users.
- Built-in **Power users**: the full Chat experience of §13.1 (Workspace models, knowledge, prompts, tools, skills, code interpreter, sharing…) and the plain default model `assistant`. It can't be renamed or deleted; its members can be changed. When a box is updated to milestone 8, **every existing user is put in it**, so nothing changes for anyone. A new admin joins it by default (also when promoted); a new user joins no group.
- Everyone else gets the **locked-down Chat**: only the assistants shared with their groups, no Workspace, no code interpreter. Their own chat history, files in a chat, web search, voice, notes and memories stay on.
- Control-panel **admins can always use every assistant**, so they can try what they build.
- Reserved names: "Everyone" (Chat's placeholder, below) and "Admins".

**Assistants** (admin page **Assistants**)
- Fields: **name** (shown in Chat), **id** (lowercase letters, digits and dashes, e.g. `front-desk`; it becomes the model name; fixed after creation; can't be an alias or an installed model's name), **base model** (`assistant`, which follows the default chat model, or any installed chat model), **instructions** (system prompt, up to 20,000 characters), optional **welcome text** and up to **4 starter questions** (shown on a new chat), **groups**, **on/off**, optional **model settings**: temperature (0–2), Top P and the longest answer (tokens); blank = the model's default.
- **Each assistant is its own model served by `boxd`**, like an alias. `boxd` adds the instructions to every request (as the first system message; merged into a system message the request already starts with), puts in its model settings (they replace what the request sends: the admin decides, not the app or the person in Chat) and sends it to the base model. So the instructions live only in `boxd`: Open WebUI never stores them, and every chat with an assistant is recorded as traces labelled with it (agent label `assistant:<id>`, so Training data shows *Open WebUI → model → assistant:front-desk*). Traces store the request as the model saw it, instructions included.
- **Access is checked twice.** Open WebUI only lists a model for people it was shared with (sync, below). And `boxd` refuses a Chat request itself: Open WebUI forwards the person's email (`X-OpenWebUI-User-Email`), and `boxd` answers 403 unless that control-panel user is an admin or in one of the assistant's groups (or, for the plain chat aliases, in Power users). A Chat request without that header is refused for assistants and chat aliases. Other apps (API keys) may call assistants by name: an app key already has the whole API.
- Off, or deleted: not served (404), gone from Chat and from Home. The Models page refuses to remove a model an assistant uses.
- Assistants answer chat completions only (`/v1/completions` and `/v1/embeddings` → 400).

**Documents** (assistants that answer from the office's own files: price lists, procedures, policies; added 2026-12-09)
- Documents live in Chat as Open WebUI **knowledge collections**. An admin or Power user uploads them there (Workspace → Knowledge), e.g. a collection "Office policies". Text extraction, embeddings (alias `embed`, through `boxd`) and the index are Chat's own (§13.1).
- On an assistant's page, **Documents** lists every collection in Chat (name, number of files, owner; the admin sees them all, including ones a Power user kept to themselves) and the admin ticks the ones it uses (at most 20). The control panel only picks collections; files are managed in Chat. A collection deleted in Chat shows as "Deleted in Chat" until it's unticked; it's simply left out meanwhile. If Chat isn't running, the page says so and keeps the assistant's collections as they are.
- In Chat, the assistant **searches its collections on every question** and answers from them, citing its sources (Open WebUI's "legacy" retrieval: the passages go into the prompt; the alternative, letting the model decide when to call a search tool, is skipped by small models).
- Open WebUI only searches a collection for people who may read it, so **ticking a collection shares it read-only with the assistant's groups** (and "Admins"). They can then also see it in Chat (e.g. pick it with `#`). The sync takes back only the sharing it added itself when it's no longer needed (collection unticked, group removed, assistant off or deleted); sharing the owner set up stays as it is.
- **Chat only.** Apps calling `/v1` with the assistant's name get its instructions and settings, not its documents (the search happens in Open WebUI).
- Verified with Open WebUI 0.14.0 and Ollama 0.40.21 (qwen2.5 0.5B, all-minilm) on 2026-12-09: a locked-down staff member asked the assistant a question only the document answers and got the right answer with the collection as its source, every call (embeddings included) through `boxd`. With the model left to decide (Open WebUI's default), the same model didn't search and made an answer up.

**Forms were removed** (2026-12-09). Milestone 8 also had *forms*: fill-in pages (fields + a prompt template) that sent one request to a model. They were dropped as complexity the product doesn't need: assistants in Chat cover the same work. An update removes them from a box (database migration 0007); traces of past form runs stay in Training data under the built-in app "Forms".

**Usage** (on the Assistants admin page)
- Per assistant, the last 30 days: answers, errors, **how many different people** used it, a bar per day, and when it was last used. Totals only: no names, so it's a picture of what's useful, not a way to watch people (the Training data page already shows who asked what, when recording is on).
- Counted by `boxd` for every call, whether or not the app records traces; Chat's background tasks (titles, tags) and refused calls don't count. Calls from apps (API keys) count as answers but not as people. Kept 400 days; deleting an assistant deletes its numbers.

**Home** (the control panel's home page, for everyone; called "My assistants" until add-ons arrived)
- One card per assistant the person may use (admins see all, marked "admin preview" where they aren't in a group for it). An assistant card opens Chat in a new tab with that assistant selected (`http://<box>:3000/?models=<id>`; Open WebUI 0.14 reads `models`, falling back to `model`). Power users and admins also get the plain **Open Chat** card, and everyone gets a tile per add-on shared with them (§19.2). Someone with nothing yet sees "Ask your admin to give you assistants or apps."

**Keeping Chat in line with the control panel** (Open WebUI sync)
- The control panel is the **source of truth**. `boxd` keeps Open WebUI's groups, group members, group permissions, default models and model sharing equal to it, through a **hidden service admin** account in Open WebUI: `boxd` signs in over Open WebUI's private unix socket with the trusted headers and role `admin` (`box-service@box.invalid`). Only control-panel admins are Open WebUI admins (§13.1): the chat gate sends their role, the sync sets it on open sessions, and control-panel accounts can't use the `.invalid` domain.
- It runs at start, right after every change that matters (groups, members, users, roles, assistants), and every 10 minutes; failures retry with back-off, and Chat not running yet is normal.
- What it sets: each person's role (admin for control-panel admins, else user); an Open WebUI group per control-panel group, plus "Admins" (the control-panel admins); members (people who have opened Chat at least once; others get their groups at their first visit); permissions (Power users: everything above; other groups: nothing added); each group's default model (Power users: `assistant`; other groups: their first assistant); a model entry for each chat alias and each assistant (name, welcome text, starter questions, documents), shared read-only with the right groups ("Admins" always); read-only sharing of each assistant's document collections with the same groups (Documents, above). Entries for deleted assistants and groups that aren't in the control panel are removed.
- The chat gate also sends **`X-Box-User-Groups`** (`WEBUI_AUTH_TRUSTED_GROUPS_HEADER`): `Everyone` plus the person's groups. Open WebUI applies it at sign-in. "Everyone" is never a real group; it's there because an empty header would leave old memberships in place. A group change also reaches people who are already signed in to Chat, through the admin API (takes effect on their existing session).
- Open WebUI settings (§13.1): `BYPASS_MODEL_ACCESS_CONTROL=false`; the default user permissions are the **strictest** level (Workspace off, code interpreter off, sharing extras off), because Open WebUI combines a person's permissions most-permissive-wins: groups can only add. The full set moved to the Power users group.

**Switching people on one browser** (fixed 2026-12-09): when a second person logs in to the control panel on the same browser, Open WebUI's page still holds the first person's Chat session; it notices the mismatch and signs that session out. The chat gate now ends the `boxd` session on a Chat sign-out only when Open WebUI confirms the Chat session belongs to the same person (its session check answers with that person's email; it answers "User mismatch" for someone else), so the second person stays logged in and gets their own Chat. **An expired or invalid Chat token** (fixed 2026-12-10) is the same case: Open WebUI signs such a browser out by itself (for example after it restarts), and that no longer ends the box login. Only a confirmed sign-out of the person's own Chat session does.

**Decisions and their open questions** (defaults chosen 2026-12-09; see §18 Q9–Q11)
- **Lockdown is a security boundary**, not just tidiness: that's why `boxd` checks access itself. Not covered: a determined user can still ask an assistant to repeat its instructions, so instructions must not hold secrets; locked-down users still see other users' and groups' names in Chat's sharing dialogs.
- **Only the client's admin builds assistants.** Templates pushed by the operator from the Command Center come later.
- **Office network only.** Reaching assistants from home is out of scope (§7.7).

**Later:** operator templates; documents for apps on `/v1` too (would need document search in `boxd`). (Model settings, usage and documents per assistant: added 2026-12-09.)

---

## 14. Command Center

### 14.1 What it does
| Section | Contents |
|---|---|
| **Fleet** | Every box: online / offline / reporting off; release; hardware; default models; GPU/memory/disk; request volume; errors; tunnel + support-access status; alerts (offline > 1 h, disk > 90 %, GPU errors, engine down, install failed; failed update with milestone 7); box detail with charts |
| **New box** | Wizard (§6.1), claim codes, per-machine instructions, live install progress, setup card/sticker PDF, unassigned machines |
| **Catalog** | Model entries per category (source: Ollama tag or HF GGUF; download size; memory needed; context; languages; license; speed and quality; plain-language copy); draft or published; the suggested defaults per category, best first (a published default can't be unpublished, removed, or change model or category until it's taken out of the defaults); the catalog version and how many ready boxes have it; verification results per hardware type with benchmarks (with the lab) |
| **Lab** | Lab boxes (one per hardware type at the operator's site) run verification jobs: pull, load, test prompts through the gateway, measure speed and memory |
| **Releases** | Releases registered by CI; staged rollouts; pins; update windows; failures |
| **Clients** | Client records, their boxes, notes, feature flags, support-access status and last support session |
| **Settings** | Operator accounts with TOTP 2FA; generic USB enrollment key; Tailscale status (credentials are server config); DNS credentials (later) |

### 14.2 What it does not do
- See chats (Open WebUI's or anyone's), traces, prompts, or documents.
- Run commands on boxes.
- Install unsigned software.
- Replace SSH: hands-on work is the operator or their AI agent over Tailscale with the client-granted key.

### 14.3 Hosting
One VPS, Docker Compose: FastAPI API + React static + Postgres + Caddy (TLS). Daily Postgres backups.

---

## 15. Security summary
- No inbound ports on client networks; SSH only on LAN + Tailscale; firewall default deny.
- `boxd` (network-facing) runs unprivileged; `box-manager` (root) accepts only an allow-list of actions over a local socket.
- Open WebUI listens on localhost only and trusts identity headers only from the chat gate, which strips client-supplied ones. It has no direct model access (Ollama connection off; models only via `boxd` with its own revocable key).
- Employees get only the assistants their groups allow: Open WebUI shares models per group, and `boxd` checks every Chat request again itself (§13.2). Only control-panel admins are Open WebUI admins, and the chat gate refuses the admin-panel changes that would open the lockdown, send data around the box, or show other people's chats (§13.1); `boxd`'s hidden service admin is reachable only over the private socket.
- Claim codes single-use, expiring, rate-limited; unassigned (USB) machines need the assign code from their screen. Tailscale keys single-use. Login attempts (control panel and CC) limited per email+address, per address and per email. Wi-Fi password deleted from the CC after setup.
- Device tokens hashed and revocable. App API keys hashed and revocable.
- Signed release manifests (ed25519) + SHA-256 and size per file; signing key only in a CI secret, never on the CC. `get.sh` checks the signature of the installer's checksum file before running anything. No downgrades. A failed update rolls back, databases included.
- Client temp password must change on first login.
- Operator access only with the client-granted SSH key; client can revoke it or disconnect the tunnel; all support sessions logged and visible to the client.
- Traces stay on the box; export only by the client.

---

## 16. Development & testing
Most of the system can be built and tested on one laptop (the operator's dev machine is ARM64 Linux):
- **Dev mode:** `boxd --dev` reads `./dev/<box>.toml`, keeps all data in `./dev/<box>/`, uses a stub instead of `box-manager` (logs admin actions), talks to a local Ollama and a local CC. Nothing touches the host system.
- **Fake fleet:** several `boxd --dev` instances on different ports sharing one Ollama.
- **CC locally:** `cc-api serve --dev` (SQLite in `./dev/cc/`), optionally Postgres from `deploy/dev.yml`, + Vite dev server. `dev/fake-install.py` plays `box-manager`'s enroll + install progress until milestone 6.
- **Small CPU model** (e.g. `qwen2.5:0.5b`) plus a small embedding model (e.g. `all-minilm`); gateway tests also run against a fake engine, so CI needs no Ollama.
- **Open WebUI locally:** `uv run build/bundle.py open-webui` builds the bundle into `build/out/`; `dev/run-open-webui.sh` runs it with the env file `boxd` generates for the dev box.
- **Updater:** unit-tested against a temp directory with fake releases signed with a test key (switch, backup, rollback, self-update, symlink attacks, windows, back-off); end to end in the throwaway Ubuntu container with real bundles signed with a dev key (`build/release.py --sign --key-file`, `get.sh` with `BOX_RELEASE_PUBKEY`, the dev CC with `release_public_keys`), including a deliberately broken release to test rollback.
- **Installer:** tested in a throwaway Ubuntu container (Podman), never on the host.
- **Real hardware later:** a rented cloud NVIDIA GPU server for driver/CUDA paths; the first real machine before the first client; lab boxes for benchmarks; a Mac for the macOS layer.

---

## 17. Build plan

1. **Skeleton:** uv workspace, `shared`, `boxd` serving the `box-ui` Vite app, CI lint/test, bundle build script.
2. **Gateway:** apps + API keys, aliases, Ollama proxy with streaming, model policy → an external app can chat through `boxd`.
3. **Control panel + Chat:** first run/login, Models (catalog file + Ollama library, install/default/remove), API page, Settings basics (users, model policy, box info); Open WebUI connected (chat gate with SSO, built-in app + key, generated locked config, dev runner, bundle builder).
4. **Traces:** recorder, session grouping, Training data page, feedback, export.
5. **Command Center + provisioning backend:** operators, clients, boxes, New box wizard, claim codes, enroll, config sync, heartbeats, Fleet.
6. **`box-manager` install (Linux):** install chain, admin action socket, Tailscale, SSH accounts + support key, Wi-Fi, always-on settings, status screen, `boxctl`.
7. **Updates:** signed bundles from CI (`boxd`, `box-manager`, `open-webui`), check-in, swap/health/rollback, releases + rollouts UI, What's new.
8. **Assistants + employee lockdown** (§13.2): groups, assistants as `boxd` models with access checks, Open WebUI sync (hidden admin, strict defaults, groups header, Power users), My assistants, forms (removed 2026-12-09).
9. **Catalog & lab; Ubuntu USB; NVIDIA, AMD, DGX Spark paths.**
10. **macOS platform layer.**
11. **HTTPS names.**

**Later:** dictation (whisper.cpp), TTS, embeddings/document search, vLLM option, fleet MCP for AI agents, backups, Wi-Fi hotspot, find-my-box page, fine-tune service + evaluation, client remote access, mutual TLS.

### Repo layout
```
/packages/shared         Pydantic models shared by box and CC
/packages/boxd           box service (gateway, UI backend, traces, sync)
/packages/box-manager    installer, updater, admin actions, boxctl
/packages/cc-api         Command Center API
/web/box-ui              client control panel
/web/cc-web              Command Center web app
/installer/get.sh        bootstrap script
/installer/ubuntu-usb    autoinstall config + ISO build
/build                   per-platform bundle builder (+ pinned Open WebUI lock)
/packages/shared/…/catalog.yaml   seed catalog (YAML; boxd's fallback, and the CC's starting copy)
/deploy                  docker-compose (CC prod + dev)
/docs                    SPEC.md, ARCHITECTURE.md
```

---

## 18. Open questions
1. **First target hardware** for testing milestones 2–6.
2. **Domain name** for `get.<domain>`, `boxes.<domain>`, and the CC. *For now (2026-12-09): placeholders (`<domain>` in `get.sh`, `example.com` in `deploy/.env.example`).*
3. ~~Release storage~~ **Decided 2026-12-09:** GitHub Releases of this repo; the CC pulls them (§11.1).
4. **Tailscale vs Headscale:** recommended Tailscale first; design keeps it swappable.
5. Mac: confirm Ollama Metal access as a LaunchDaemon; if not, the hidden auto-login user fallback.
6. Open WebUI: bundle size per platform (CUDA boxes don't change it: no PyTorch), and which upstream packages can be trimmed safely.
7. Legal review of the Open WebUI license terms before the first sale.
8. Web search provider for Chat: keep the keyless scraper, or an API provider (Brave Search API, Tavily) / a SearXNG instance, set per box by the operator.
9. Assistants lockdown: a security boundary (default, so `boxd` checks access itself) or only a simpler screen for employees? (§13.2)
10. Who builds assistants: the client's admin only (default), or also operator templates pushed from the Command Center (later)?
11. Employees reaching their assistants from outside the office: out of scope for now (default).
12. ~~Open WebUI's own OS user~~ **Decided 2026-12-09:** not needed for now. Power users are the client's own admin (the person who manages the box for the office), so Chat tools running as `boxd`'s user is an accepted risk (§13.1).
13. Operator SSH keys come from the CC (§12.3): pin their fingerprints at install time, or sign them with the release key? *Left as is for now (2026-12-09).*
14. Deleted control-panel users keep their Open WebUI account and chats; someone later given the same email gets them. Delete the Chat account with the user, or keep chats for the business?

---

## 19. Add-ons

An **add-on** is any app a developer packages for boxes: a web app, a database, a game, a background agent, in any language, as long as it runs in containers. It is installed on boxes from the Command Center (to many boxes at once, or a few) or over SSH (`sudo boxctl addon install`). On the box it runs in containers, gets its own port behind the box login, its own AI key, and a tile on Home for the people allowed to use it. Admins see every add-on on the box; the Command Center shows which box has which add-on. Plan and build order: [docs/proposals/addons-implementation-plan.md](proposals/addons-implementation-plan.md) (sections below are added as each step lands).

### 19.1 The package format (built 2026-12-10)

**A folder** with:
- **`addon.toml`**: `manifest_version = 1`, `id` (2-40 lowercase letters, digits and `-`, starting with a letter; never changes), `name` (≤ 60), `version` (semver; updates only go forward), optional `summary` (≤ 200), `icon` (a `.png` or `.svg` in the folder, ≤ 256 KB), `open` (`"<service>:<container port>"`, the piece people open; none = a background add-on with no tile), `health` (a path, default `/`; any answer below 500 is healthy). `[permissions]`: `network` (`none` default, `lan`, `internet`), `ai` (default true: the add-on gets `BOX_API_URL` + `BOX_API_KEY`), `memory_mb` (default 512, shared by its services), `cpus` (default 1.0). Unknown keys are refused, so typos show up.
- **`compose.yml`**: a **safe subset** of Docker Compose. Per service: `image` or `build` (`context`, `dockerfile`; both given = built), `command`, `entrypoint`, `environment` (map or list; names starting with `BOX_` are the box's), `ports` (container ports only: the box assigns the outside port), `volumes` (named volumes only, `name:/path[:ro]`), `depends_on` (`condition: service_started` only), `working_dir`, `user`. Top level: `services`, `volumes` (no options), and the obsolete `version` (ignored). Everything else is refused with a message naming the key and why (`privileged`, `network_mode`, `cap_add`, `devices`, `pid`, `ipc`, host folders, `extra_hosts`, `security_opt`, `volumes_from`, `secrets`, `configs`, `x-` extensions, YAML aliases, …). At most 10 services and 20 volumes; the `open` service must exist and list that port; `depends_on` can't go round in a circle.
- the icon and the build folders.

**The package** (`<id>-<version>.boxaddon`): a tar.gz whose **first file is `addon.toml`** (so the Command Center reads it without unpacking), then `compose.yml`, then the rest; with `--images`, the images as `images.tar` (from `podman save --multi-image-archive`) at the end, for boxes without internet. Packing leaves out hidden files (`.git`, `.env`, `.venv`), `node_modules`, `__pycache__` and earlier packages, refuses links, and fixes owners, times and modes, so the same folder packs to the same bytes.

**Seal** (needed for Command Center installs, not for SSH ones): `<pkg>.sha256` is `"<sha256>  <id>-<version>.boxaddon\n"` (sha256sum's format) and `<pkg>.sha256.sig` an ed25519 signature over that text, by a release key the boxes trust (§11.1). Checkers rebuild the text from the file's hash and its manifest, so renaming the file doesn't matter and a multi-GB package is never read into memory to check it.

**Safe unpack** (box and checks): only regular files and folders; no absolute paths, `..`, links or special files; the first file must be `addon.toml`; at most 5,000 files; unpacked at most 4 times the package and free disk minus 2 GB. A refused package leaves nothing behind.

**The tool** (`build/addon.py`): `check <folder|package> [--pubkey KEY]` validates (and checks the checksum and seal next to a package); `pack <folder> [--images] [--out DIR]` writes the package and its `.sha256` (with `--images` it runs `podman build` for `build:` services, tagged `localhost/rd-<id>-<service>:<version>`, and `podman pull` for `image:` ones, then saves them all); `sign <pkg>.sha256 [--key-file KEY]` writes the seal (key from the file or `RELEASE_SIGNING_KEY`, as `build/sign.py`).

### 19.2 On the box: registry, door, tiles (built 2026-12-10)

- **What the box knows.** Each installed add-on has a row in `boxd`: name, version, summary, icon, status (installing, updating, running, failed, stopped, with a message), **source** (`cc`: installed by the Command Center; `local`: installed on the box over SSH), whether an admin turned it off, and who may use it. box-manager (which runs the containers) keeps it up to date; nothing else installs or removes add-ons.
- **Its door.** An add-on with an `open` service gets **its own port** from 3001-3099, assigned at install and kept for updates (Chat stays on 3000). The box's gate listens on the whole range: people open `http://<box>:<port>/`. The gate is the same one Chat has: it asks for the box login first (and comes back to the add-on after it), checks the person may use the add-on, removes any identity headers a browser sent and adds the box's own: **`X-Box-User-Email`, `X-Box-User-Name`, `X-Box-User-Role`** (`admin` or `user`) and **`X-Box-User-Groups`** (`Everyone`, their groups, and `Admins` for admins). The add-on never sees the box's login cookie. A port with no add-on shows "no app here"; a stopped, failed or turned-off add-on shows "isn't running" (the page retries).
- **Who sees it.** By default **admins only**, until an admin picks groups on the Add-ons page (as for assistants). An install from the Command Center may name groups; it sets them only on the first install, and names the box doesn't have are ignored and reported.
- **Its AI key.** With `ai = true`, each add-on gets its own key to the box AI (an app on the API page, labelled with the add-on's name, that can't be renamed or switched off there). Its calls are recorded under that name in Training data.
- **Control panel.** **Home** shows a tile per add-on the person may open (icon, name, summary; greyed out while it isn't running; admins see the rest marked "admin preview"). The admins' **Add-ons** page lists every add-on with version, status (and each container's state), where it came from (Command Center or installed on the box), who can use it, **Open**, **Logs** (the last 200 lines of each service), **Restart** and **Turn off / on** (turning off stops it and removes its tile; data stays). Add-ons from the Command Center say "Managed by your Command Center"; local ones show how to remove them over SSH (`sudo boxctl addon remove <id>`).
- **The Command Center** gets each add-on's id, version and status in the heartbeat (while health sharing is on).
- **Known limit until HTTPS names** (§7.6): the box, Chat and add-ons share one host name, and browsers share cookies across ports, so an add-on's own page scripts could set cookies for the box's host. Only install add-ons you trust (Command Center installs must be sealed with your release key, §19.1).
