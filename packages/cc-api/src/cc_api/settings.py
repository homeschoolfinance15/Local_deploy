"""Command Center settings.

Sources, highest priority first: ``CC_*`` environment variables, then a TOML file
(``--config`` / ``--dev``), then the defaults below. A relative SQLite path in a TOML file's
``database_url`` is resolved against that file's directory.

Open decisions (SPEC §18) stay configuration: the domain (``public_url``, ``get_url``) and
the remote-access provider (``tailscale_*``; Headscale later via ``tailscale_login_server``).
"""

import os
import tomllib
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_STATIC_DIR = Path(__file__).parent / "static"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CC_", extra="forbid")

    dev: bool = False
    host: str = "0.0.0.0"
    port: int = 9000
    database_url: str = "postgresql+asyncpg://cc:cc@localhost:5432/cc"
    # Built cc-web files. Defaults to the copy shipped inside the cc_api package.
    static_dir: Path = PACKAGE_STATIC_DIR
    # The URL boxes use to reach this CC (their cc_url) and the operator's browser address.
    public_url: str = "https://cc.<domain>"
    # Where get.sh is served (SPEC §6.2: curl -fsSL https://get.<domain> | sudo sh -s -- CODE).
    get_url: str = "https://get.<domain>"
    # Proxies whose X-Forwarded-For is trusted (Caddy in deploy/compose.yml).
    forwarded_allow_ips: str = "127.0.0.1"
    session_days: int = 14
    claim_code_days: int = 7
    heartbeat_retention_days: int = 30
    # Remote access (SPEC §6.3 step 6). Either an API access token or an OAuth client.
    tailscale_tailnet: str = "-"  # "-" = the credentials' default tailnet
    tailscale_api_key: str | None = None
    tailscale_oauth_client_id: str | None = None
    tailscale_oauth_client_secret: str | None = None
    tailscale_tags: list[str] = ["tag:box"]
    tailscale_api_url: str = "https://api.tailscale.com"
    tailscale_login_server: str | None = None  # set for a self-hosted control server
    # Releases (SPEC §11): signed releases are imported from this GitHub repository's
    # Releases ("owner/repo"; empty = only manual imports by URL), checked every
    # release_poll_minutes. Signatures are verified with the built-in release keys plus
    # release_public_keys (dev keys). github_token only raises the API rate limit.
    release_repo: str = ""
    release_public_keys: list[str] = []
    release_poll_minutes: int = 30
    github_api_url: str = "https://api.github.com"
    github_token: str | None = None

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @classmethod
    def load(cls, config: Path | None = None) -> "Settings":
        if config is None:
            return cls()
        with config.open("rb") as f:
            data = tomllib.load(f)
        # CC_* environment variables beat the file (e.g. CC_DATABASE_URL with --dev).
        data = {k: v for k, v in data.items() if f"CC_{k.upper()}" not in os.environ}
        base = config.parent.resolve()
        if "static_dir" in data and not Path(data["static_dir"]).is_absolute():
            data["static_dir"] = base / data["static_dir"]
        url = data.get("database_url", "")
        prefix = "sqlite+aiosqlite:///"
        if url.startswith(prefix) and not url[len(prefix) :].startswith("/"):
            data["database_url"] = prefix + str(base / url[len(prefix) :])
        return cls(**data)


def dev_config_path() -> Path:
    return Path("dev") / "cc.toml"
