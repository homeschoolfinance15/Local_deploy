"""Tailscale on the box (SPEC §6.3 step 6, §7.2): tailscaled from the release's static
build, joined once with the CC's single-use key; the client can disconnect/reconnect.

Headscale later: ``TailscaleJoin.login_server`` is passed as ``--login-server``.

The join flags (never the key) are kept in manager state: ``tailscale up`` refuses to run
again unless every non-default flag is repeated. The key goes to ``tailscale`` as
``--auth-key=file:PATH`` (a root-only file, removed right after), not on the command line.
"""

import json

from box_manager import paths, units
from box_manager.manager_state import ManagerStateStore, TailscaleParams
from box_manager.platform.linux import Linux
from box_manager.system import CommandError, System
from remote_deploy_shared.device import TailscaleJoin, TunnelStatus

AUTH_KEY_FILE = paths.STATE / "tailscale-auth-key"  # 0700 dir; exists only during ``up``


def up_flags(p: TailscaleParams) -> list[str]:
    """Every non-default flag the box sets; the same on join and on reconnect."""
    flags = [f"--hostname={p.hostname}", f"--advertise-tags={','.join(p.tags)}",
             "--accept-dns=false", "--ssh=false"]  # fmt: skip
    if p.login_server:
        flags.append(f"--login-server={p.login_server}")
    return flags


class Tailscale:
    def __init__(self, system: System, linux: Linux):
        self.sys = system
        self.linux = linux
        self.mstore = ManagerStateStore(system)

    @property
    def installed(self) -> bool:
        return self.sys.exists(paths.tailscale_bin())

    def _cli(self, *args: str, check: bool = True, timeout: float = 60):
        return self.sys.run(
            str(paths.tailscale_bin()), "--socket=/run/tailscale/tailscaled.sock", *args,
            check=check, timeout=timeout,
        )  # fmt: skip

    def start_daemon(self) -> None:
        self.linux.install_units({"tailscaled.service": units.tailscaled()})
        self.linux.enable_now("tailscaled.service")

    def join(self, join: TailscaleJoin) -> None:
        params = TailscaleParams(hostname=join.hostname, tags=join.tags,
                                 login_server=join.login_server)  # fmt: skip
        self.sys.mkdir(paths.STATE, 0o700)
        self.sys.write(AUTH_KEY_FILE, join.auth_key, 0o600)
        try:
            self._cli("up", f"--auth-key=file:{self.sys.path(AUTH_KEY_FILE)}",
                      *up_flags(params), "--timeout=90s", timeout=120)  # fmt: skip
        finally:
            self.sys.remove(AUTH_KEY_FILE)
        m = self.mstore.load()
        m.tailscale = params
        self.mstore.save(m)

    def connect(self) -> None:
        """Reconnect after the client disconnected: no new key needed, but the join flags
        must be repeated."""
        if self.status()[0] == TunnelStatus.not_set_up:
            raise CommandError(["tailscale"], 1, "Remote access isn't set up on this box yet.")
        params = self.mstore.load().tailscale or self._params_from_status()
        flags = up_flags(params) if params else []
        self._cli("up", *flags, "--timeout=60s", timeout=90)

    def _params_from_status(self) -> TailscaleParams | None:
        """Boxes joined before the flags were saved: tailscale still knows hostname and
        tags (not the login server, which only Headscale setups change)."""
        r = self._cli("status", "--json", check=False, timeout=15)
        try:
            me = json.loads(r.stdout).get("Self") or {}
        except (ValueError, AttributeError):
            return None
        if not me.get("HostName"):
            return None
        return TailscaleParams(hostname=me["HostName"], tags=me.get("Tags") or [])

    def disconnect(self) -> None:
        self._cli("down")

    def status(self) -> tuple[TunnelStatus, str | None, str | None]:
        """(state, Tailscale IP, MagicDNS name)."""
        if not self.installed:
            return TunnelStatus.not_set_up, None, None
        r = self._cli("status", "--json", check=False, timeout=15)
        try:
            st = json.loads(r.stdout)
        except ValueError:
            return TunnelStatus.unknown, None, None
        backend = st.get("BackendState")
        me = st.get("Self") or {}
        ips = me.get("TailscaleIPs") or []
        name = (me.get("DNSName") or "").rstrip(".") or None
        if backend == "Running":
            return TunnelStatus.connected, (ips[0] if ips else None), name
        if backend == "Stopped":
            return TunnelStatus.off, None, name
        return TunnelStatus.not_set_up, None, None  # NeedsLogin, NoState
