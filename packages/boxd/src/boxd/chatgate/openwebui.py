"""The built-in "Open WebUI" app and Open WebUI's generated, locked configuration
(SPEC §13.1, ARCHITECTURE §3.7).

boxd writes ``data/open-webui/open-webui.env`` (0600) at every start. It is the only source
of Open WebUI's settings (``ENABLE_PERSISTENT_CONFIG=false``); the ``open-webui`` service
loads it. The app key is only stored hashed, so if the env file is lost the key is rotated.
"""

import os
import re
import secrets
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.auth.api_keys import OPEN_WEBUI_PRESET, create_app, hash_key, rotate_key
from boxd.db.kv import get_setting, set_setting
from boxd.db.tables import App
from boxd.settings import Settings
from remote_deploy_shared import CATEGORY_ALIASES, Category

APP_NAME = "Open WebUI"
OPEN_WEBUI_VERSION = "0.14.0"  # must match build/open-webui/VERSION

# Identity headers the chat gate sets (and strips from clients).
EMAIL_HEADER = "X-Box-User-Email"
NAME_HEADER = "X-Box-User-Name"
ROLE_HEADER = "X-Box-User-Role"
GROUPS_HEADER = "X-Box-User-Groups"
# AF_UNIX socket paths hold at most 107 bytes (108 with the final NUL) on Linux; a longer
# one makes Open WebUI fail to start.
MAX_SOCKET_PATH = 107

# The few settings that protect the box. Everything else is Open WebUI's normal experience
# (FEATURES below), so people get the full app.
LOCKED = {
    "ENABLE_PERSISTENT_CONFIG": "false",  # this file is the only source of settings
    "FROM_INIT_PY": "true",  # needed when started with `uvicorn open_webui.main:app`
    # Models only through boxd (traces, model policy): no direct Ollama, no personal
    # connections that would bypass the box.
    "ENABLE_OLLAMA_API": "false",
    "ENABLE_OPENAI_API": "true",
    "ENABLE_DIRECT_CONNECTIONS": "false",
    # People see only the models shared with their groups (SPEC §13.2; boxd's Open WebUI
    # sync shares them, and boxd checks every Chat request itself too).
    "BYPASS_MODEL_ACCESS_CONTROL": "false",
    "ENABLE_FORWARD_USER_INFO_HEADERS": "true",
    # Accounts come from the chat gate's trusted headers only. Control-panel admins are
    # Open WebUI admins; the gate refuses the admin-panel changes that would go around the
    # box (chatgate.proxy.LOCKED), and these keep other people's chats private.
    "WEBUI_AUTH_TRUSTED_EMAIL_HEADER": EMAIL_HEADER,
    "WEBUI_AUTH_TRUSTED_NAME_HEADER": NAME_HEADER,
    "WEBUI_AUTH_TRUSTED_ROLE_HEADER": ROLE_HEADER,
    "WEBUI_AUTH_TRUSTED_GROUPS_HEADER": GROUPS_HEADER,
    "ENABLE_SIGNUP": "false",
    "DEFAULT_USER_ROLE": "user",
    "ENABLE_ADMIN_CHAT_ACCESS": "false",
    "ENABLE_ADMIN_EXPORT": "false",
    # Admins (and the sync's service admin, which lists every knowledge collection) see
    # all Workspace items. Open WebUI's default, stated because the sync relies on it.
    "BYPASS_ADMIN_ACCESS_CONTROL": "true",
    # Open WebUI's own API keys would be a second way in; apps use boxd's /v1 instead.
    "ENABLE_API_KEYS": "false",
    "USER_PERMISSIONS_FEATURES_API_KEYS": "false",
    # Updates come with box releases, so its "new version" banner would only confuse.
    "ENABLE_VERSION_UPDATE_CHECK": "false",
    "ANONYMIZED_TELEMETRY": "false",
    "SCARF_NO_ANALYTICS": "true",
    "DO_NOT_TRACK": "true",
    # Chat defaults and document search (embedded Chroma, embeddings via boxd).
    "DEFAULT_MODELS": CATEGORY_ALIASES[Category.chat],
    "VECTOR_DB": "chroma",
    "RAG_EMBEDDING_ENGINE": "openai",
    "RAG_EMBEDDING_MODEL": CATEGORY_ALIASES[Category.embed],
}

# Turned on box-wide so people get what an Open WebUI admin would normally enable. Who may
# use which part is per group (below).
FEATURES = {
    # Web search with no API key: Open WebUI's "duckduckgo" provider (the ddgs library, which
    # scrapes search engines). Pinned to the Yahoo backend: tested 2026-12-09 with Open
    # WebUI's own arguments, "auto" returned Brave's relative links (rejected) and the other
    # backends returned nothing. Scraping can break at any time; a keyed provider is the
    # robust option. Queries leave the box; pages are summarized by the box's own models.
    "ENABLE_WEB_SEARCH": "true",
    "WEB_SEARCH_ENGINE": "duckduckgo",
    "DDGS_BACKEND": "yahoo",
    # Voice typing uses local Whisper; its model downloads on first use (needs internet once).
    "OFFLINE_MODE": "false",
    "ENABLE_CHANNELS": "true",
}

# Everyone's default permissions: the strictest level, because Open WebUI combines a
# person's permissions most-permissive-wins, so groups can only add (SPEC §13.2). Kept:
# own chats, files in a chat, web search, voice, notes, memories.
STRICT_DEFAULTS = {
    **{
        f"USER_PERMISSIONS_WORKSPACE_{area}_{perm}": "false"
        for area in ("MODELS", "KNOWLEDGE", "PROMPTS", "TOOLS", "SKILLS")
        for perm in ("ACCESS", "IMPORT", "EXPORT", "ALLOW_SHARING", "ALLOW_PUBLIC_SHARING")
        if not (area == "KNOWLEDGE" and perm in ("IMPORT", "EXPORT"))
    },
    "USER_PERMISSIONS_WORKSPACE_MODELS_HIDDEN": "false",
    "USER_PERMISSIONS_NOTES_ALLOW_SHARING": "false",
    "USER_PERMISSIONS_NOTES_ALLOW_PUBLIC_SHARING": "false",
    "USER_PERMISSIONS_FOLDERS_ALLOW_SHARING": "false",
    "USER_PERMISSIONS_AUTOMATIONS_ALLOW_SHARING": "false",
    "USER_PERMISSIONS_CALENDAR_ALLOW_PUBLIC_SHARING": "false",
    "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING": "false",
    "USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING": "false",
    # Chat controls let people change the system prompt and model settings.
    "USER_PERMISSIONS_CHAT_CONTROLS": "false",
    "USER_PERMISSIONS_CHAT_SYSTEM_PROMPT": "false",
    "USER_PERMISSIONS_CHAT_PARAMS": "false",
    "USER_PERMISSIONS_CHAT_VALVES": "false",
    "USER_PERMISSIONS_CHAT_MULTIPLE_MODELS": "false",
    "USER_PERMISSIONS_FEATURES_CODE_INTERPRETER": "false",
    "USER_PERMISSIONS_FEATURES_IMAGE_GENERATION": "false",
    "USER_PERMISSIONS_FEATURES_TEAMS": "false",
    "USER_PERMISSIONS_FEATURES_ENCRYPTED_CHANNELS": "false",
    "USER_PERMISSIONS_FEATURES_AUTOMATIONS": "false",
    "USER_PERMISSIONS_FEATURES_USER_WEBHOOKS": "false",
}

# The Power users group's permissions (pushed by the Open WebUI sync): the full experience
# of SPEC §13.1, as close to an Open WebUI admin's as the locks allow. Same tree as Open
# WebUI 0.14's DEFAULT_USER_PERMISSIONS; re-check it when bumping the version.
_OFF_FOR_EVERYONE = {
    ("chat", "temporary_enforced"),  # would force every chat to be temporary
    ("features", "api_keys"),  # apps use boxd's /v1 instead
    ("features", "image_generation"),  # no image model on the box
    ("features", "video_generation"),
}
_PERMISSION_TREE = {
    "workspace": (
        "models", "knowledge", "prompts", "tools", "skills", "models_import", "models_export",
        "models_hidden", "prompts_import", "prompts_export", "tools_import", "tools_export",
        "skills_import", "skills_export",
    ),
    "sharing": (
        "models", "public_models", "knowledge", "public_knowledge", "prompts", "public_prompts",
        "tools", "public_tools", "skills", "public_skills", "notes", "public_notes", "folders",
        "automations", "public_chats", "open_chats", "public_calendars",
    ),
    "access_grants": ("allow_users", "allow_groups", "allow_teams"),
    "chat": (
        "controls", "valves", "system_prompt", "params", "file_upload", "web_upload", "delete",
        "delete_message", "continue_response", "regenerate_response", "rate_response", "edit",
        "share", "export", "import", "stt", "tts", "call", "multiple_models", "temporary",
        "side_chat", "temporary_enforced",
    ),
    "features": (
        "api_keys", "notes", "folders", "channels", "teams", "encrypted_channels", "web_search",
        "image_generation", "video_generation", "code_interpreter", "memories", "subagents",
        "automations", "calendar", "webhooks",
    ),
    "settings": ("interface",),
}  # fmt: skip
POWER_USER_PERMISSIONS = {
    section: {key: (section, key) not in _OFF_FOR_EVERYONE for key in keys}
    for section, keys in _PERMISSION_TREE.items()
}


class SocketPathTooLong(ValueError):
    pass


def check_socket_path(path: Path) -> None:
    if len(os.fsencode(path)) > MAX_SOCKET_PATH:
        raise SocketPathTooLong(
            f"Open WebUI's socket path {path} is {len(os.fsencode(path))} bytes; unix sockets "
            f"allow at most {MAX_SOCKET_PATH}. Use a shorter data_dir, or Chat can't start."
        )


async def ensure_open_webui(settings: Settings, session: AsyncSession) -> Path:
    """Make sure the built-in app exists and write Open WebUI's env file. Commits."""
    env_path = settings.open_webui_env_path
    previous = read_env(env_path)
    key = previous.get("OPENAI_API_KEY")

    app = await session.scalar(select(App).where(App.preset == OPEN_WEBUI_PRESET))
    if app is None:
        name = APP_NAME
        if await session.scalar(select(App.id).where(App.name == name)) is not None:
            name = f"{APP_NAME} (built-in)"
        app, key = await create_app(session, name, OPEN_WEBUI_PRESET, builtin=True)
    elif key is None or hash_key(key) != app.key_hash:
        key = rotate_key(app)
    app.disabled = False

    secret = await get_setting(session, "open_webui_secret_key")
    if not secret:
        secret = secrets.token_urlsafe(32)
        await set_setting(session, "open_webui_secret_key", secret)

    if settings.open_webui_socket:
        check_socket_path(settings.open_webui_socket_path)
    write_env(env_path, render_env(settings, key, secret))
    await session.commit()  # after the file: a crash in between just rotates again
    return env_path


def render_env(settings: Settings, app_key: str, secret: str) -> dict[str, str]:
    v1 = f"{settings.local_url}/v1"
    # For the launcher (bin/open-webui, also used by dev/run-open-webui.sh): a unix socket
    # (uvicorn --uds) unless the TCP debugging fallback is configured.
    if settings.open_webui_socket:
        listen = {"OPEN_WEBUI_SOCKET": str(settings.open_webui_socket_path)}
    else:
        listen = {
            "OPEN_WEBUI_HOST": settings.open_webui_host,
            "OPEN_WEBUI_PORT": str(settings.open_webui_port),
        }
    return {
        **listen,
        "DATA_DIR": str(settings.open_webui_dir),
        "WEBUI_SECRET_KEY": secret,
        "OPENAI_API_BASE_URL": v1,
        "OPENAI_API_KEY": app_key,
        "RAG_OPENAI_API_BASE_URL": v1,
        "RAG_OPENAI_API_KEY": app_key,
        **FEATURES,
        **STRICT_DEFAULTS,
        **LOCKED,  # last: a lock always wins
    }


HEADER = (
    "# Generated by boxd at every start. Do not edit: changes are overwritten.\n"
    "# Open WebUI reads all of its settings from this file (SPEC §13.1).\n"
)
_LINE = re.compile(r'^([A-Z][A-Z0-9_]*)="((?:[^"\\]|\\.)*)"$')


def _quote(value: str) -> str:
    """Double-quoted value, valid for both `set -a; . file` and systemd EnvironmentFile."""
    escaped = re.sub(r'(["\\$`])', r"\\\1", value)
    return f'"{escaped}"'


def write_env(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 0700 (owner box) at every start. This also guards Open WebUI's unix socket, which
    # lives here: uvicorn makes the socket itself 0666, so this directory is what keeps
    # other local users from talking to Open WebUI with forged identity headers.
    os.chmod(path.parent, 0o700)
    body = HEADER + "".join(f"{k}={_quote(v)}\n" for k, v in values.items())
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def read_env(path: Path) -> dict[str, str]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    values = {}
    for line in text.splitlines():
        if m := _LINE.match(line):
            values[m[1]] = re.sub(r"\\(.)", r"\1", m[2])
    return values
