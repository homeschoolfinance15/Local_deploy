"""Linux (Ubuntu 24.04, DGX OS) system layer: users, packages, systemd, hostname/mDNS,
drivers, Wi-Fi, always-on settings, firewall (SPEC §6.3, §10)."""

import json
import re

from box_manager import paths
from box_manager.system import CommandError, System

APT_ENV = ("env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a")
# The client's network is unknown at the bench and changes when the box ships: allow the
# private ranges rather than the bench subnet. Tailscale traffic arrives on tailscale0.
LAN_V4 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
LAN_V6 = ("fe80::/10", "fc00::/7")
LAN = LAN_V4 + LAN_V6
SLEEP_TARGETS = ("sleep.target", "suspend.target", "hibernate.target", "hybrid-sleep.target")
# Kernel + NVIDIA driver ship with releases, never by unattended-upgrades (SPEC §10).
HOLD = re.compile(r"^(linux-(image|headers|modules|generic|signed)[\w.+-]*|nvidia-[\w.+-]+)$")


class Linux:
    name = "linux"

    def __init__(self, system: System):
        self.sys = system

    # ── users ────────────────────────────────────────────────────────────────

    def ensure_service_user(self) -> None:
        """``box``: no login, home = install root; GPU device groups where they exist."""
        if not self.sys.user_exists(paths.BOX_USER):
            self.sys.run(
                "useradd", "--system", "--user-group", "--home-dir", str(paths.INSTALL_ROOT),
                "--no-create-home", "--shell", "/usr/sbin/nologin", paths.BOX_USER,
            )  # fmt: skip
        for group in ("video", "render"):
            if self.sys.ok("getent", "group", group):
                self.sys.run("usermod", "--append", "--groups", group, paths.BOX_USER)

    def ensure_login_user(self, name: str, groups: tuple[str, ...] = ()) -> None:
        if not self.sys.user_exists(name):
            self.sys.run("useradd", "--create-home", "--shell", "/bin/bash", name)
            self.sys.run("passwd", "--lock", name)  # no password until one is set
        present = [g for g in groups if self.sys.ok("getent", "group", g)]
        if present:
            self.sys.run("usermod", "--append", "--groups", ",".join(present), name)

    def set_password(self, user: str, password: str) -> None:
        # chpasswd reads "user:password" lines: a line break would set another account's
        # password (as root). No control characters at all.
        if any(ord(c) < 32 or ord(c) == 127 for c in password):
            raise CommandError(["chpasswd"], 1, "The password can't contain control characters.")
        self.sys.run("chpasswd", input=f"{user}:{password}\n")
        self.sys.run("passwd", "--unlock", user, check=False)

    # ── packages & drivers ───────────────────────────────────────────────────

    def missing_packages(self, packages: list[str]) -> list[str]:
        missing = []
        for pkg in packages:
            r = self.sys.run("dpkg-query", "-W", "-f=${Status}", pkg, check=False)
            if "install ok installed" not in r.stdout:
                missing.append(pkg)
        return missing

    def install_packages(self, packages: list[str]) -> list[str]:
        missing = self.missing_packages(packages)
        if missing:
            self.sys.run(*APT_ENV, "apt-get", "update", "-q", timeout=600)
            self.sys.run(
                *APT_ENV, "apt-get", "install", "-y", "-q", "--no-install-recommends", *missing,
                timeout=1800,
            )  # fmt: skip
        return missing

    def is_dgx_os(self) -> bool:
        return "DGX" in (self.sys.read("/etc/dgx-release") or "") or self.sys.exists(
            "/etc/dgx-release"
        )

    def nvidia_gpu_present(self) -> bool:
        r = self.sys.run("lspci", "-nn", check=False)
        return any(
            "NVIDIA" in line and ("VGA" in line or "3D" in line) for line in r.stdout.splitlines()
        )

    def nvidia_driver_working(self) -> bool:
        return self.sys.ok("nvidia-smi", "-L")

    def install_nvidia_driver(self) -> None:
        """Ubuntu's recommended driver (DGX OS ships its own and is never touched).
        Needs a reboot before the GPU is usable."""
        self.install_packages(["ubuntu-drivers-common"])
        self.sys.run(*APT_ENV, "ubuntu-drivers", "install", timeout=3600)

    def amd_kfd_present(self) -> bool:
        return self.sys.exists("/dev/kfd")

    # ── systemd ──────────────────────────────────────────────────────────────

    def install_units(self, units: dict[str, str]) -> bool:
        changed = False
        for name, text in units.items():
            changed |= self.sys.write(paths.SYSTEMD / name, text)
        if changed:
            self.sys.run("systemctl", "daemon-reload")
        return changed

    def enable_now(self, *units: str) -> None:
        self.sys.run("systemctl", "enable", "--now", *units, timeout=180)

    def disable(self, *units: str) -> None:
        self.sys.run("systemctl", "disable", *units, check=False)

    def restart(self, *units: str) -> None:
        self.sys.run("systemctl", "restart", *units, timeout=180)

    def stop(self, *units: str) -> None:
        # boxd drains in-flight requests on SIGTERM (TimeoutStopSec=40 in its unit).
        self.sys.run("systemctl", "stop", *units, timeout=180)

    def unit_state(self, unit: str) -> str:
        """active / inactive / failed / activating / … ("unknown" if systemd can't say)."""
        r = self.sys.run("systemctl", "is-active", unit, check=False)
        return (r.stdout.strip() or "unknown").splitlines()[0]

    # ── hostname & mDNS ──────────────────────────────────────────────────────

    def set_hostname(self, name: str) -> None:
        if (self.sys.read("/etc/hostname") or "").strip() != name:
            if not self.sys.ok("hostnamectl", "set-hostname", name):
                self.sys.write("/etc/hostname", name + "\n")
                self.sys.run("hostname", name, check=False)
        hosts = self.sys.read("/etc/hosts") or "127.0.0.1 localhost\n"
        lines = [line for line in hosts.splitlines() if not line.startswith("127.0.1.1")]
        lines.insert(1, f"127.0.1.1 {name}")
        self.sys.write("/etc/hosts", "\n".join(lines) + "\n")

    def enable_mdns(self) -> None:
        """avahi announces ``<hostname>.local`` on the LAN."""
        self.install_packages(["avahi-daemon"])
        self.enable_now("avahi-daemon.service")
        self.sys.run("systemctl", "restart", "avahi-daemon.service", check=False)

    # ── Wi-Fi ────────────────────────────────────────────────────────────────

    def wifi_interfaces(self) -> list[str]:
        net = self.sys.path("/sys/class/net")
        if not net.is_dir():
            return []
        return sorted(p.name for p in net.iterdir() if (p / "wireless").exists())

    def configure_wifi(self, ssid: str, password: str) -> str:
        """Saves the network so the box joins it at the client's site (it's usually not in
        range at the bench, so nothing is activated now). Returns a description."""
        ifaces = self.wifi_interfaces()
        if not ifaces:
            raise CommandError(["wifi"], 1, "No Wi-Fi adapter found")
        if self.unit_state("NetworkManager.service") == "active":
            self.sys.run("nmcli", "connection", "delete", "remote-deploy-wifi", check=False)
            args = ["nmcli", "connection", "add", "type", "wifi", "con-name",
                    "remote-deploy-wifi", "ifname", ifaces[0], "ssid", ssid,
                    "connection.autoconnect", "yes"]  # fmt: skip
            if password:
                args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
            self.sys.run(*args)
            return f"NetworkManager profile for {ssid!r} on {ifaces[0]}"
        self.install_packages(["wpasupplicant"])
        ap = {"password": password} if password else {}
        doc = {
            "network": {
                "version": 2,
                "wifis": {
                    ifaces[0]: {"dhcp4": True, "optional": True, "access-points": {ssid: ap}}
                },
            }
        }
        # JSON is valid YAML; netplan wants the file private (it holds the password).
        self.sys.write(paths.NETPLAN_WIFI, json.dumps(doc, indent=2) + "\n", mode=0o600)
        self.sys.run("netplan", "generate")
        return f"netplan Wi-Fi {ssid!r} on {ifaces[0]} (connects at the client's site)"

    # ── always-on (SPEC §10) ─────────────────────────────────────────────────

    def always_on(self) -> list[str]:
        """Returns warnings (non-fatal parts that didn't work)."""
        warnings = []
        self.sys.run("systemctl", "mask", *SLEEP_TARGETS)
        self.sys.write(
            "/etc/systemd/logind.conf.d/remote-deploy.conf",
            "[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\n"
            "HandleSuspendKey=ignore\nHandleHibernateKey=ignore\nIdleAction=ignore\n",
        )
        if self.sys.write(
            "/etc/systemd/journald.conf.d/remote-deploy.conf",
            "[Journal]\nSystemMaxUse=1G\nMaxRetentionSec=1month\n",
        ):
            self.sys.run("systemctl", "restart", "systemd-journald", check=False)
        try:
            self.install_packages(["unattended-upgrades"])
        except CommandError as e:
            warnings.append(f"unattended-upgrades: {e}")
        self.sys.write(
            "/etc/apt/apt.conf.d/52remote-deploy",
            "// Security patches only; kernel + NVIDIA driver come with box releases.\n"
            'APT::Periodic::Update-Package-Lists "1";\n'
            'APT::Periodic::Unattended-Upgrade "1";\n'
            'Unattended-Upgrade::Automatic-Reboot "false";\n',
        )
        r = self.sys.run("dpkg-query", "-W", "-f=${Package} ${Status}\n", check=False)
        held = [
            line.split()[0]
            for line in r.stdout.splitlines()
            if line.endswith("install ok installed") and HOLD.match(line.split()[0])
        ]
        if held and not self.sys.ok("apt-mark", "hold", *held):
            warnings.append("could not hold kernel / driver packages")
        return warnings

    # ── firewall ─────────────────────────────────────────────────────────────

    def firewall(self) -> None:
        """Default deny inbound. From private networks: SSH, control panel + API (80),
        Chat (3000), mDNS. From Tailscale: SSH only (SPEC §7.1, §15)."""
        self.install_packages(["ufw"])
        ufw = ("ufw", "--force")
        self.sys.run(*ufw, "reset")
        self.sys.run("ufw", "default", "deny", "incoming")
        self.sys.run("ufw", "default", "allow", "outgoing")
        for net in LAN:
            self.sys.run("ufw", "allow", "from", net, "to", "any", "port", "22,80,3000",
                         "proto", "tcp", "comment", "remote-deploy LAN")  # fmt: skip
        for net in LAN:
            self.sys.run("ufw", "allow", "from", net, "to", "any", "port", "5353",
                         "proto", "udp", "comment", "mDNS")  # fmt: skip
        self.sys.run("ufw", "allow", "in", "on", "tailscale0", "to", "any", "port", "22",
                     "proto", "tcp", "comment", "remote-deploy Tailscale SSH")  # fmt: skip
        self.sys.run(*ufw, "enable")
