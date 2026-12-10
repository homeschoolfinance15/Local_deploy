"""Local settings for boxd (paths, ports, engine, Command Center URL).

Sources, highest priority first: a TOML file (``--config`` / ``--dev``), then ``BOXD_*``
environment variables, then the defaults below. Relative paths in a TOML file are resolved
against that file's directory.
"""

import sys
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

if sys.platform == "darwin":
    INSTALL_ROOT = Path("/Library/Application Support/RemoteDeploy")
else:
    INSTALL_ROOT = Path("/opt/remote-deploy")

DEFAULT_CONFIG = INSTALL_ROOT / "data" / "settings.toml"
PACKAGE_STATIC_DIR = Path(__file__).parent / "static"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BOXD_", extra="forbid")

    box_name: str = "box"
    dev: bool = False
    host: str = "0.0.0.0"
    port: int = 80
    data_dir: Path = INSTALL_ROOT / "data"
    # Built box-ui files. Defaults to the copy shipped inside the boxd package.
    static_dir: Path = PACKAGE_STATIC_DIR
    engine: Literal["ollama", "fake"] = "ollama"
    ollama_url: str = "http://127.0.0.1:11434"
    cc_url: str | None = None
    manager_socket: Path = Path("/run/box-manager.sock")
    # Chat (SPEC §13.1): the chat gate listens on chat_port and proxies to Open WebUI.
    # Open WebUI trusts the gate's identity headers, so it listens on a unix socket in
    # data/open-webui (0700, owned by box) that only boxd can open, never on TCP: any
    # local user or a DNS-rebinding page could reach a TCP port. TCP (host/port below) is
    # a fallback for debugging only.
    chat_port: int = 3000
    open_webui_socket: bool = True
    open_webui_host: str = "127.0.0.1"
    open_webui_port: int = 3100  # outside the add-on ports
    # Add-ons (SPEC §19.2): the add-on gate listens on every port of this range ("A-B"),
    # one per add-on, assigned at install. "" = no add-on gate.
    addon_ports: str = "3001-3099"

    @field_validator("addon_ports")
    @classmethod
    def _addon_ports(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return v
        low, sep, high = v.partition("-")
        if not (sep and low.isdigit() and high.isdigit()):
            raise ValueError("addon_ports must look like 3001-3099")
        if not 1024 <= int(low) <= int(high) < 65536 or int(high) - int(low) >= 1000:
            raise ValueError("addon_ports: 1024-65535, at most 1000 ports")
        return f"{int(low)}-{int(high)}"

    @model_validator(mode="after")
    def _ports_apart(self) -> "Settings":
        if {self.port, self.chat_port} & set(self.addon_port_range):
            raise ValueError("addon_ports must not include port or chat_port")
        return self

    @property
    def addon_port_range(self) -> range:
        if not self.addon_ports:
            return range(0)
        low, _, high = self.addon_ports.partition("-")
        return range(int(low), int(high) + 1)

    @property
    def box_db_path(self) -> Path:
        return self.data_dir / "box.db"

    @property
    def traces_db_path(self) -> Path:
        return self.data_dir / "traces.db"

    @property
    def open_webui_dir(self) -> Path:
        return self.data_dir / "open-webui"

    @property
    def open_webui_env_path(self) -> Path:
        return self.open_webui_dir / "open-webui.env"

    @property
    def open_webui_socket_path(self) -> Path:
        """Open WebUI's unix socket (box-manager's health check uses the same path)."""
        return self.open_webui_dir / "open-webui.sock"

    @property
    def open_webui_url(self) -> str:
        """Open WebUI over TCP (only when ``open_webui_socket`` is off)."""
        return f"http://{self.open_webui_host}:{self.open_webui_port}"

    @property
    def local_url(self) -> str:
        """How processes on this machine (Open WebUI) reach boxd."""
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{host}:{self.port}"

    @classmethod
    def load(cls, config: Path | None = None) -> "Settings":
        if config is None:
            return cls()
        with config.open("rb") as f:
            data = tomllib.load(f)
        base = config.parent.resolve()
        for key in ("data_dir", "static_dir", "manager_socket"):
            if key in data and not Path(data[key]).is_absolute():
                data[key] = base / data[key]
        return cls(**data)


def dev_config_path(name: str) -> Path:
    """``--dev box2`` → ``./dev/box2.toml``."""
    return Path("dev") / f"{name}.toml"
