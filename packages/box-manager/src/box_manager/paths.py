"""On-disk layout (ARCHITECTURE §4.2). Absolute machine paths; ``System.path`` maps them
under its root."""

from pathlib import PurePosixPath as P

INSTALL_ROOT = P("/opt/remote-deploy")
DATA = INSTALL_ROOT / "data"  # owner box: box.db, traces.db, settings.toml, device.json…
MODELS = INSTALL_ROOT / "models"  # OLLAMA_MODELS, owner box
STATE = INSTALL_ROOT / "manager" / "state"  # root only (0700): install + manager state
INSTALL_STATE = STATE / "install.json"
MANAGER_STATE = STATE / "manager.json"
DOWNLOADS = INSTALL_ROOT / "manager" / "downloads"
# Database copies taken before each update (root only: box can't tamper with what a
# rollback restores). The newest two are kept.
BACKUPS = INSTALL_ROOT / "manager" / "backups"
# box-manager's own previous version, for a self-update that doesn't come up: the
# box-manager-rollback unit (plain shell, no Python) points current back at it while
# SELF_UPDATE_PENDING exists (SPEC §11.3 step 5).
MANAGER_PREVIOUS = INSTALL_ROOT / "manager" / "previous"
SELF_UPDATE_PENDING = INSTALL_ROOT / "manager" / "self-update-pending"
# Extra trusted release public keys (dev, the test container): written only by
# `box-manager install --release-pubkey`; root-owned. Production keys are built in
# (remote_deploy_shared.signing.RELEASE_PUBLIC_KEYS).
KEYS_DIR = INSTALL_ROOT / "keys"
RELEASE_KEYS = KEYS_DIR / "release_pubkeys"
# ManagerStatus as JSON, world-readable (no secrets): boxctl status for support-ro.
PUBLIC_STATUS = INSTALL_ROOT / "manager" / "status.json"

BOXD_SETTINGS = DATA / "settings.toml"
DEVICE_IDENTITY = DATA / "device.json"
OPEN_WEBUI_ENV = DATA / "open-webui" / "open-webui.env"
# Open WebUI listens only here (no TCP port): boxd's chat gate is its one client. Root
# (health checks) can traverse the box-owned 0700 directory.
OPEN_WEBUI_SOCKET = DATA / "open-webui" / "open-webui.sock"
# The databases an update backs up first and restores on rollback (owner box).
DATABASES = (DATA / "box.db", DATA / "traces.db", DATA / "open-webui" / "webui.db")

SYSTEMD = P("/etc/systemd/system")
SSHD_DROPIN = P("/etc/ssh/sshd_config.d/10-remote-deploy.conf")
SSH_KEYS_DIR = P("/etc/ssh/remote-deploy")  # authorized keys for support, support-ro
SUDOERS = P("/etc/sudoers.d/remote-deploy")
ISSUE = P("/etc/issue.d/remote-deploy.issue")  # console status screen (SPEC §7.5)
NETPLAN_WIFI = P("/etc/netplan/60-remote-deploy-wifi.yaml")

SOCKET = P("/run/box-manager.sock")

BOX_USER = "box"
ADMIN_USER = "admin"
SUPPORT_USER = "support"
SUPPORT_RO_USER = "support-ro"

# Components installed from a release, each as <component>/versions/<v>/ + current →
COMPONENTS = ("box-manager", "boxd", "open-webui", "ollama", "tailscale")


def versions_dir(component: str) -> P:
    return INSTALL_ROOT / _dir(component) / "versions"


def current(component: str) -> P:
    return INSTALL_ROOT / _dir(component) / "current"


def _dir(component: str) -> str:
    return "manager" if component == "box-manager" else component


def boxd_bin() -> P:
    return current("boxd") / "bin" / "boxd"


def box_manager_bin() -> P:
    return current("box-manager") / "bin" / "box-manager"


def boxctl_bin() -> P:
    return current("box-manager") / "bin" / "boxctl"


def tailscale_bin() -> P:
    return current("tailscale") / "tailscale"
