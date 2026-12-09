"""SSH accounts, operator support access and the support sessions log (SPEC §7.2, §7.3).

- ``admin``: the client's account; sudo; password (set by the client), only from the LAN.
- ``support``: the operator; sudo without password; key only, and only while granted.
- ``support-ro``: the operator / their AI agent; read-only ``boxctl`` via a forced command.

The operator's keys live in root-owned files under /etc/ssh/remote-deploy/ that sshd reads
for the two support users; revoking empties them. The firewall (``Linux.firewall``) limits
SSH to private networks and Tailscale.
"""

import json
from collections.abc import Iterable
from datetime import UTC, datetime

from box_manager import paths
from box_manager.platform.linux import LAN, Linux
from box_manager.system import CommandError, System
from remote_deploy_shared.device import is_ssh_public_key
from remote_deploy_shared.manager import SupportSession

SUPPORT_USERS = (paths.SUPPORT_USER, paths.SUPPORT_RO_USER)


def sshd_dropin() -> str:
    keys = paths.SSH_KEYS_DIR
    return f"""\
# Managed by remote-deploy box-manager (SPEC §7.3); changes here are overwritten.
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
# Key fingerprints in the log (support sessions log).
LogLevel VERBOSE

Match User {paths.SUPPORT_USER},{paths.SUPPORT_RO_USER}
    AuthorizedKeysFile {keys}/%u.keys

Match User {paths.SUPPORT_RO_USER}
    ForceCommand {paths.boxctl_bin()} --ssh-restricted
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTunnel no

Match User {paths.ADMIN_USER} Address {",".join(LAN)}
    PasswordAuthentication yes
"""


SUDOERS = f"""\
# Managed by remote-deploy box-manager. The operator's support account (key-only login,
# only while the client grants support access). Commands are logged by sudo.
{paths.SUPPORT_USER} ALL=(ALL) NOPASSWD:ALL
"""


class Access:
    def __init__(self, system: System, linux: Linux):
        self.sys = system
        self.linux = linux

    def setup_accounts(self) -> None:
        self.linux.install_packages(["openssh-server"])
        self.linux.ensure_login_user(paths.ADMIN_USER, groups=("sudo",))
        self.linux.ensure_login_user(paths.SUPPORT_USER)
        # Logs for boxctl (journal) without sudo.
        self.linux.ensure_login_user(paths.SUPPORT_RO_USER, groups=("systemd-journal", "adm"))
        self._install_sudoers()
        self.sys.mkdir(paths.SSH_KEYS_DIR, 0o755)
        for user in SUPPORT_USERS:
            keyfile = paths.SSH_KEYS_DIR / f"{user}.keys"
            if not self.sys.exists(keyfile):
                self.sys.write(keyfile, "", 0o644)
        previous = self.sys.read(paths.SSHD_DROPIN)
        self.sys.write(paths.SSHD_DROPIN, sshd_dropin(), 0o644)
        # sshd -t needs its privilege separation dir, which ssh.service only creates when it
        # starts (Ubuntu 24.04 socket-activates ssh, so on a fresh box it may never have run).
        self.sys.mkdir("/run/sshd", 0o755)
        try:
            self.sys.run("sshd", "-t")  # never leave a config that locks everyone out
        except CommandError:
            if previous is None:
                self.sys.remove(paths.SSHD_DROPIN)
            else:
                self.sys.write(paths.SSHD_DROPIN, previous, 0o644)
            raise
        # Ubuntu 24.04 socket-activates sshd (ssh.socket starts ssh.service on the first
        # connection); older releases and custom setups run ssh.service directly. Either
        # way: make sure port 22 listens, and a running sshd picks up the new config.
        if self.sys.ok("systemctl", "is-enabled", "--quiet", "ssh.socket"):
            self.sys.run("systemctl", "enable", "--now", "ssh.socket", check=False)
            self.sys.run("systemctl", "try-reload-or-restart", "ssh.service", check=False)
        else:
            self.sys.run("systemctl", "enable", "--now", "ssh.service", check=False)
            self.sys.run("systemctl", "reload-or-restart", "ssh.service", check=False)

    def _install_sudoers(self) -> None:
        tmp = paths.SUDOERS.with_name(".remote-deploy.new")  # sudo ignores dotted names
        self.sys.write(tmp, SUDOERS, 0o440)
        try:
            self.sys.run("visudo", "-cf", str(tmp))
        finally:
            self.sys.remove(tmp)
        self.sys.write(paths.SUDOERS, SUDOERS, 0o440)

    def set_admin_password(self, password: str) -> None:
        if len(password) < 10:
            raise CommandError(["chpasswd"], 1, "The password must be at least 10 characters.")
        self.linux.set_password(paths.ADMIN_USER, password)

    def grant(self, keys: list[str]) -> None:
        if not keys:
            raise CommandError(
                ["support"], 1, "No operator key yet: the Command Center hasn't sent one."
            )
        # The check-in already refuses malformed keys; checked again right before they
        # reach sshd, so no line can add key options or a second key.
        if bad := [k for k in keys if not is_ssh_public_key(k)]:
            raise CommandError(["support"], 1, f"Not an SSH public key: {bad[0][:60]!r}")
        text = "".join(f"{k}\n" for k in keys)
        for user in SUPPORT_USERS:
            self.sys.write(paths.SSH_KEYS_DIR / f"{user}.keys", text, 0o644)

    def revoke(self) -> None:
        for user in SUPPORT_USERS:
            self.sys.write(paths.SSH_KEYS_DIR / f"{user}.keys", "", 0o644)
        # End open support sessions too: revoked means no access now.
        for user in SUPPORT_USERS:
            self.sys.run("pkill", "--uid", user, "--signal", "HUP", check=False)

    def granted(self) -> bool:
        return any(
            (self.sys.read(paths.SSH_KEYS_DIR / f"{u}.keys") or "").strip() for u in SUPPORT_USERS
        )

    def sessions(self, days: int = 30) -> list[SupportSession]:
        r = self.sys.run(
            "journalctl", "--no-pager", "-o", "json", f"--since=-{days}d",
            # Same-field matches are ORed. OpenSSH ≥ 9.8 logs sessions as sshd-session.
            "SYSLOG_IDENTIFIER=sshd", "SYSLOG_IDENTIFIER=sshd-session", "SYSLOG_IDENTIFIER=sudo",
            check=False, timeout=60,
        )  # fmt: skip
        return parse_sessions(r.stdout.splitlines())


SSHD_COMMS = {"sshd", "sshd-session"}


def _trusted(e: dict, ident: str) -> bool:
    """Anyone can log with ``logger -t sshd``; journald's own fields (``_UID``, ``_EXE``,
    ``_COMM``) can't be forged. sshd logs these lines from its root process; sudo from
    its own binary."""
    comm = e.get("_COMM")
    if ident == "sudo":
        exe = str(e.get("_EXE", ""))
        return comm == "sudo" and (e.get("_UID") == "0" or exe.rsplit("/", 1)[-1] == "sudo")
    return comm in SSHD_COMMS and e.get("_UID") == "0"


def parse_sessions(lines: Iterable[str], limit: int = 100) -> list[SupportSession]:
    """Pair sshd's "Accepted publickey for support…" with "session closed for user
    support" (same sshd PID); attach sudo commands run by ``support`` in between."""
    open_: dict[str, SupportSession] = {}
    done: list[SupportSession] = []
    commands: list[tuple[datetime, str]] = []
    for line in lines:
        try:
            e = json.loads(line)
            if not isinstance(e, dict):
                continue
            at = datetime.fromtimestamp(int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6, UTC)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        msg = e.get("MESSAGE")
        if not isinstance(msg, str):
            continue
        pid = str(e.get("_PID", ""))
        ident = e.get("SYSLOG_IDENTIFIER", "")
        if not _trusted(e, ident):
            continue
        if ident == "sudo":
            user, _, rest = msg.partition(" : ")
            if user.strip() == paths.SUPPORT_USER and "COMMAND=" in rest:
                commands.append((at, rest.split("COMMAND=", 1)[1].strip()))
            continue
        if msg.startswith("Accepted publickey for "):
            words = msg.split()
            user = words[3] if len(words) > 3 else ""
            if user in SUPPORT_USERS:
                ip = words[5] if len(words) > 5 and words[4] == "from" else ""
                open_[pid] = SupportSession(user=user, from_ip=ip, started_at=at)
        elif "session closed for user " in msg and pid in open_:
            s = open_.pop(pid)
            s.ended_at = at
            done.append(s)
    sessions = done + list(open_.values())
    for s in sessions:
        if s.user == paths.SUPPORT_USER:
            end = s.ended_at or datetime.max.replace(tzinfo=UTC)
            s.commands = [c for t, c in commands if s.started_at <= t <= end]
    sessions.sort(key=lambda s: s.started_at, reverse=True)
    return sessions[:limit]
