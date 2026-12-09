"""systemd units box-manager installs (SPEC §10: start at boot, no login, restart on crash).

All paths go through ``current →`` symlinks, so an update swaps a link and restarts. The
units come from box-manager's code: the daemon rewrites them at start, so a new box-manager
version brings its unit changes with it.
"""

from box_manager import paths

COMMON = """\
[Install]
WantedBy=multi-user.target
"""


def ollama() -> str:
    return f"""\
[Unit]
Description=Ollama (remote-deploy inference engine)
After=network-online.target
Wants=network-online.target

[Service]
User={paths.BOX_USER}
Group={paths.BOX_USER}
Environment=OLLAMA_HOST=127.0.0.1:11434
Environment=OLLAMA_MODELS={paths.MODELS}
Environment=HOME={paths.DATA}
ExecStart={paths.current("ollama")}/bin/ollama serve
Restart=always
RestartSec=3

{COMMON}"""


def boxd() -> str:
    return f"""\
[Unit]
Description=boxd (remote-deploy control panel, gateway, chat gate)
After=network-online.target ollama.service
Wants=network-online.target ollama.service

[Service]
User={paths.BOX_USER}
Group={paths.BOX_USER}
# Ports 80 and 3000 without root.
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
ExecStart={paths.boxd_bin()} serve --config {paths.BOXD_SETTINGS}
Restart=always
RestartSec=3
TimeoutStopSec=40

{COMMON}"""


def open_webui() -> str:
    # boxd writes the env file at startup; until it exists the launcher exits and systemd
    # retries.
    return f"""\
[Unit]
Description=Open WebUI (remote-deploy Chat, behind boxd's chat gate)
After=boxd.service
Wants=boxd.service

[Service]
User={paths.BOX_USER}
Group={paths.BOX_USER}
NoNewPrivileges=yes
ExecStart={paths.current("open-webui")}/bin/open-webui {paths.OPEN_WEBUI_ENV}
Restart=always
RestartSec=5

{COMMON}"""


def box_manager() -> str:
    # A new version that keeps crashing (5 starts in 5 minutes) fails the unit, and
    # OnFailure switches back to the previous version (box_manager_rollback).
    return f"""\
[Unit]
Description=box-manager (remote-deploy admin actions, health checks, updates)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5
OnFailure=box-manager-rollback.service

[Service]
ExecStart={paths.box_manager_bin()} run
Restart=always
RestartSec=5

{COMMON}"""


def box_manager_rollback() -> str:
    """Plain shell, no Python: it must work when the new box-manager can't even start.
    Acts only while a self-update is pending (the new version removes the marker once it
    runs), so a box-manager failing for another reason is never switched to an old one."""
    manager = paths.current("box-manager").parent
    # $$ is a literal $ for systemd (which expands $NAME itself).
    script = (
        f'cd {manager} && t=$$(readlink previous) && [ -n "$$t" ] && '
        'ln -sfn "$$t" .current.rollback && mv -T .current.rollback current && '
        "systemctl reset-failed box-manager.service && systemctl start box-manager.service"
    )
    return f"""\
[Unit]
Description=Switch box-manager back to its previous version after a failed self-update
ConditionPathExists={paths.SELF_UPDATE_PENDING}
ConditionPathIsSymbolicLink={paths.MANAGER_PREVIOUS}

[Service]
Type=oneshot
ExecStart=/bin/sh -c '{script}'
"""


def install_resume() -> str:
    """Runs once after a reboot in the middle of an install (e.g. after the NVIDIA
    driver), then the install disables it. It runs the box-manager the ``release`` step put
    under /opt (the bootstrap copy get.sh ran from is in /tmp, gone after the reboot), so
    any step that reboots must come after ``release``."""
    return f"""\
[Unit]
Description=Resume the remote-deploy install after a reboot
After=network-online.target
Wants=network-online.target
ConditionPathExists={paths.INSTALL_STATE}

[Service]
Type=oneshot
ExecStart={paths.box_manager_bin()} install --resume
StandardOutput=journal+console

{COMMON}"""


def tailscaled() -> str:
    return f"""\
[Unit]
Description=Tailscale node agent (remote-deploy operator access)
Wants=network-pre.target
After=network-pre.target NetworkManager.service systemd-resolved.service

[Service]
ExecStart={paths.current("tailscale")}/tailscaled --state=/var/lib/tailscale/tailscaled.state \
--socket=/run/tailscale/tailscaled.sock --port=41641
ExecStopPost={paths.current("tailscale")}/tailscaled --cleanup
Restart=on-failure
RuntimeDirectory=tailscale
RuntimeDirectoryMode=0755
StateDirectory=tailscale
StateDirectoryMode=0700
CacheDirectory=tailscale
CacheDirectoryMode=0750
Type=notify

{COMMON}"""


SERVICES = {
    "ollama.service": ollama,
    "boxd.service": boxd,
    "open-webui.service": open_webui,
    "box-manager.service": box_manager,
}
# Installed but never enabled: started only by OnFailure.
HELPERS = {"box-manager-rollback.service": box_manager_rollback}


def all_units() -> dict[str, str]:
    return {name: make() for name, make in {**SERVICES, **HELPERS}.items()}
