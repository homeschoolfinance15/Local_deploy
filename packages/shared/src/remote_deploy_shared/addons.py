"""Add-on packages (SPEC §19, ARCHITECTURE §2): the format every part reads.

An add-on is a folder with ``addon.toml`` (:class:`AddonManifest`) and ``compose.yml`` (a
safe subset of Compose, :class:`ComposeSpec`), packed into one ``<id>-<version>.boxaddon``
file: a tar.gz whose first member is ``addon.toml``, so the Command Center can read it
without unpacking the rest.

Seal: ``<pkg>.sha256`` holds ``"<sha256 hex>  <id>-<version>.boxaddon\\n"`` (sha256sum's
format) and ``<pkg>.sha256.sig`` is an ed25519 signature over that text
(:mod:`remote_deploy_shared.signing`), so a multi-GB package is never read into memory to
check it. Command Center installs need the seal; SSH installs (``boxctl``) don't.

Everything here raises :class:`AddonError` with a message meant for the developer.
"""

import gzip
import hashlib
import os
import re
import shutil
import tarfile
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from remote_deploy_shared import signing
from remote_deploy_shared.release import is_release_version, release_key

MANIFEST_NAME = "addon.toml"
COMPOSE_NAME = "compose.yml"
IMAGES_ARCHIVE = "images.tar"
PACKAGE_SUFFIX = ".boxaddon"
CHECKSUM_SUFFIX = ".sha256"
SIGNATURE_SUFFIX = CHECKSUM_SUFFIX + signing.SIGNATURE_SUFFIX

ID_RE = re.compile(r"[a-z][a-z0-9-]{1,39}")
# Service and volume names become unit, network and folder names on the box.
SERVICE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,29}")
VOLUME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# The box sets these itself (BOX_API_URL, BOX_API_KEY, …).
RESERVED_ENV_PREFIX = "BOX_"

MAX_MANIFEST_BYTES = 64 * 1024
MAX_COMPOSE_BYTES = 256 * 1024
MAX_ICON_BYTES = 256 * 1024
MAX_SERVICES = 10
MAX_VOLUMES = 20
MAX_MEMBERS = 5000
MAX_UNPACK_RATIO = 4  # unpacked size at most 4 times the package
DISK_RESERVE = 2 << 30  # keep 2 GB free when unpacking
CHECKSUM_TEXT_MAX = 512
ICON_TYPES = {".png": "image/png", ".svg": "image/svg+xml"}
# Never packed: version control, local environments and caches, earlier packages.
PACK_SKIP_DIRS = {"__pycache__", "node_modules"}
PACK_SKIP_SUFFIXES = (PACKAGE_SUFFIX, PACKAGE_SUFFIX + CHECKSUM_SUFFIX,
                      PACKAGE_SUFFIX + SIGNATURE_SUFFIX)  # fmt: skip


class AddonError(ValueError):
    """A package or folder that isn't a valid add-on; the message says what to fix."""


# --- addon.toml ------------------------------------------------------------------------


class AddonPermissions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: Literal["none", "lan", "internet"] = "none"
    ai: bool = True  # gets BOX_API_URL + BOX_API_KEY
    memory_mb: int = Field(default=512, ge=64, le=262_144)  # per add-on, shared by services
    cpus: float = Field(default=1.0, ge=0.1, le=256)


def _relative_path(value: str, what: str) -> str:
    p = PurePosixPath(value)
    if not value or p.is_absolute() or ".." in p.parts or "\\" in value or "\0" in value:
        raise ValueError(f"{what} must be a path inside the add-on folder")
    return str(p)


class AddonManifest(BaseModel):
    """``addon.toml``. Unknown keys are refused, so a typo doesn't go unnoticed."""

    model_config = ConfigDict(extra="forbid")

    manifest_version: Literal[1]
    id: str = Field(max_length=40)
    name: str = Field(min_length=1, max_length=60)
    version: str = Field(max_length=48)
    summary: str = Field(default="", max_length=200)
    icon: str | None = Field(default=None, max_length=128)
    # "<service>:<container port>": the piece people open. None = runs in the background.
    open: str | None = Field(default=None, max_length=40)
    health: str = Field(default="/", max_length=200)
    permissions: AddonPermissions = AddonPermissions()

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.fullmatch(v):
            raise ValueError(
                "must be 2-40 characters: lowercase letters, digits and '-', starting with a "
                "letter (for example 'reminder-writer')"
            )
        return v

    @field_validator("name", "summary")
    @classmethod
    def _text(cls, v: str) -> str:
        v = v.strip()
        if any(ord(c) < 32 for c in v):
            raise ValueError("must be one line of plain text")
        return v

    @field_validator("version")
    @classmethod
    def _version(cls, v: str) -> str:
        if not is_release_version(v):
            raise ValueError("must be a version like 1.0.0 or 1.1.0-beta.1")
        return v

    @field_validator("icon")
    @classmethod
    def _icon(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = _relative_path(v, "icon")
        if PurePosixPath(v).suffix.lower() not in ICON_TYPES:
            raise ValueError("must be a .png or .svg file")
        return v

    @field_validator("open")
    @classmethod
    def _open(cls, v: str | None) -> str | None:
        if v is None:
            return None
        service, _, port = v.partition(":")
        if not SERVICE_RE.fullmatch(service) or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("must be '<service>:<container port>', for example 'web:8080'")
        return v

    @field_validator("health")
    @classmethod
    def _health(cls, v: str) -> str:
        if not v.startswith("/") or not v.isascii() or any(c.isspace() for c in v):
            raise ValueError("must be a path on the app, for example '/healthz'")
        return v

    @property
    def open_service(self) -> str | None:
        return self.open.partition(":")[0] if self.open else None

    @property
    def open_port(self) -> int | None:
        return int(self.open.partition(":")[2]) if self.open else None

    @property
    def package_name(self) -> str:
        return package_name(self.id, self.version)


def package_name(addon_id: str, version: str) -> str:
    return f"{addon_id}-{version}{PACKAGE_SUFFIX}"


def image_tag(addon_id: str, service: str, version: str) -> str:
    """The tag a ``build:`` service's image gets (by ``pack --images`` and on the box)."""
    return f"localhost/rd-{addon_id}-{service}:{version}"


def version_key(version: str) -> tuple:
    """Sort key for add-on versions (semver order, as for releases)."""
    return release_key(version)


def _validation_message(where: str, e: ValidationError) -> str:
    lines = []
    for err in e.errors()[:8]:
        loc = ".".join(str(p) for p in err["loc"])
        msg = err["msg"].removeprefix("Value error, ")
        if err["type"] == "extra_forbidden":
            msg = "isn't a known setting (check the spelling)"
        elif err["type"] == "missing":
            msg = "is required"
        lines.append(f"{where}: {loc}: {msg}" if loc else f"{where}: {msg}")
    return "\n".join(lines)


def parse_manifest(data: bytes) -> AddonManifest:
    if len(data) > MAX_MANIFEST_BYTES:
        raise AddonError(f"{MANIFEST_NAME} is larger than {MAX_MANIFEST_BYTES // 1024} KB")
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise AddonError(f"{MANIFEST_NAME} isn't valid TOML: {e}") from e
    try:
        return AddonManifest.model_validate(raw)
    except ValidationError as e:
        raise AddonError(_validation_message(MANIFEST_NAME, e)) from e


# --- compose.yml (the safe subset) -----------------------------------------------------

SERVICE_KEYS = {
    "image", "build", "command", "entrypoint", "environment", "ports", "volumes",
    "depends_on", "working_dir", "user",
}  # fmt: skip
BUILD_KEYS = {"context", "dockerfile"}
# "version" is obsolete in Compose and ignored; allowed so ordinary files don't fail on it.
TOP_KEYS = {"services", "volumes", "version"}
REFUSED_HINTS = {
    "privileged": "add-ons run without extra privileges",
    "network_mode": "the box gives each add-on its own network",
    "networks": "the box gives each add-on its own network",
    "cap_add": "add-ons run without extra capabilities",
    "devices": "add-ons can't use the box's devices",
    "pid": "add-ons can't share the box's processes",
    "ipc": "add-ons can't share the box's memory",
    "extra_hosts": "the box sets up the add-on's network",
    "security_opt": "the box sets the security options",
    "volumes_from": "use named volumes instead",
    "secrets": "use environment values or a named volume",
    "configs": "put the file in the image instead",
    "container_name": "the box names the containers",
    "restart": "the box always restarts add-ons",
    "deploy": "set memory_mb and cpus under [permissions] in addon.toml",
    "mem_limit": "set memory_mb under [permissions] in addon.toml",
    "cpus": "set cpus under [permissions] in addon.toml",
    "env_file": "put the values under 'environment'",
    "healthcheck": "set 'health' in addon.toml",
    "expose": "list the port under 'ports'",
}

EnvValue = str | int | float | bool


class VolumeMount(BaseModel):
    name: str
    path: str
    read_only: bool = False


class ComposeBuild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context: str = "."
    dockerfile: str | None = Field(default=None, max_length=200)

    @field_validator("context")
    @classmethod
    def _context(cls, v: str) -> str:
        return _relative_path(v, "build context") if v != "." else "."

    @field_validator("dockerfile")
    @classmethod
    def _dockerfile(cls, v: str | None) -> str | None:
        return None if v is None else _relative_path(v, "dockerfile")


def _str_or_list(v: Any) -> list[str] | str:
    if isinstance(v, str):
        if len(v) > 4096:
            raise ValueError("is too long")
        return v
    if isinstance(v, list) and len(v) <= 200 and all(isinstance(a, str | int) for a in v):
        return [str(a) for a in v]
    raise ValueError("must be a string or a list of strings")


class ComposeService(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image: str | None = Field(default=None, max_length=256)
    build: ComposeBuild | None = None
    command: list[str] | str | None = None
    entrypoint: list[str] | str | None = None
    environment: dict[str, str] = {}
    ports: list[int] = []  # container ports
    volumes: list[VolumeMount] = []
    depends_on: list[str] = []
    working_dir: str | None = Field(default=None, max_length=256)
    user: str | None = Field(default=None, max_length=64)

    @field_validator("image")
    @classmethod
    def _image(cls, v: str | None) -> str | None:
        if v is not None and (not v or any(c.isspace() for c in v) or not v.isascii()):
            raise ValueError("must be an image reference like 'docker.io/library/postgres:16'")
        return v

    @field_validator("build", mode="before")
    @classmethod
    def _build(cls, v: Any) -> Any:
        return {"context": v} if isinstance(v, str) else v

    @field_validator("command", "entrypoint", mode="before")
    @classmethod
    def _command(cls, v: Any) -> Any:
        return None if v is None else _str_or_list(v)

    @field_validator("environment", mode="before")
    @classmethod
    def _environment(cls, v: Any) -> dict[str, str]:
        if v is None:
            return {}
        if isinstance(v, list):
            pairs = {}
            for item in v:
                if not isinstance(item, str) or "=" not in item:
                    raise ValueError(f"{item!r}: write it as NAME=value")
                name, _, value = item.partition("=")
                pairs[name] = value
            v = pairs
        if not isinstance(v, dict) or len(v) > 200:
            raise ValueError("must be a map of NAME: value (at most 200)")
        env = {}
        for name, value in v.items():
            if not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"{name!r} isn't a valid variable name")
            if name.upper().startswith(RESERVED_ENV_PREFIX):
                raise ValueError(f"{name}: names starting with BOX_ are set by the box")
            if value is None:
                raise ValueError(f"{name}: give it a value (values aren't taken from the host)")
            if not isinstance(value, EnvValue) or len(str(value)) > 8192:
                raise ValueError(f"{name}: the value must be a short string or number")
            env[name] = str(value).lower() if isinstance(value, bool) else str(value)
        return env

    @field_validator("ports", mode="before")
    @classmethod
    def _ports(cls, v: Any) -> list[int]:
        if v is None:
            return []
        if not isinstance(v, list) or len(v) > 20:
            raise ValueError("must be a list of container ports (at most 20)")
        ports = []
        for p in v:
            text = str(p).removesuffix("/tcp") if isinstance(p, int | str) else ""
            if ":" in text:
                raise ValueError(
                    f"{p!r}: host ports aren't allowed; list only the container port "
                    "(the box gives the add-on its own port)"
                )
            if not text.isdigit() or not 0 < int(text) < 65536:
                raise ValueError(f"{p!r} isn't a container port (for example 8080)")
            ports.append(int(text))
        return ports

    @field_validator("volumes", mode="before")
    @classmethod
    def _volumes(cls, v: Any) -> list[Any]:
        if v is None:
            return []
        if not isinstance(v, list) or len(v) > MAX_VOLUMES:
            raise ValueError(f"must be a list of 'name:/path' (at most {MAX_VOLUMES})")
        mounts = []
        for item in v:
            if not isinstance(item, str):
                raise ValueError("write volumes as 'name:/path' or 'name:/path:ro'")
            parts = item.split(":")
            source = parts[0]
            if source.startswith(("/", ".", "~", "$")) or len(parts) == 1:
                raise ValueError(
                    f"{item!r}: folders of the host can't be mounted; use a named volume "
                    "('name:/path', declared under the top-level 'volumes')"
                )
            if len(parts) > 3 or (len(parts) == 3 and parts[2] not in ("ro", "rw")):
                raise ValueError(f"{item!r}: write it as 'name:/path' or 'name:/path:ro'")
            if not VOLUME_RE.fullmatch(source):
                raise ValueError(f"{source!r} isn't a valid volume name")
            path = PurePosixPath(parts[1])
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError(f"{item!r}: the path inside the container must start with /")
            mounts.append({"name": source, "path": str(path),
                           "read_only": len(parts) == 3 and parts[2] == "ro"})  # fmt: skip
        return mounts

    @field_validator("depends_on", mode="before")
    @classmethod
    def _depends_on(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, dict):
            for name, cond in v.items():
                ok = cond is None or (
                    isinstance(cond, dict)
                    and set(cond) <= {"condition"}
                    and cond.get("condition", "service_started") == "service_started"
                )
                if not ok:
                    raise ValueError(
                        f"{name}: only 'condition: service_started' is supported (the box "
                        "starts services in order; wait for your database in your app)"
                    )
            v = list(v)
        if not isinstance(v, list) or not all(isinstance(n, str) for n in v):
            raise ValueError("must be a list of service names")
        return v


class ComposeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    services: dict[str, ComposeService]
    volumes: list[str] = []

    @field_validator("volumes", mode="before")
    @classmethod
    def _top_volumes(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, dict):
            raise ValueError("must be a map of volume names")
        for name, options in v.items():
            if options not in (None, {}):
                raise ValueError(f"{name}: volume options (driver, …) aren't supported")
        return list(v)


class _NoAliasLoader(yaml.SafeLoader):
    """YAML aliases (``*name``) are refused: a tiny file could expand to a huge one."""

    def compose_node(self, parent, index):  # type: ignore[override]
        if self.check_event(yaml.AliasEvent):
            raise AddonError(f"{COMPOSE_NAME}: YAML aliases (*name) aren't supported")
        return super().compose_node(parent, index)


def _refuse_unknown(raw: dict, allowed: set[str], where: str) -> None:
    for key in raw:
        if key not in allowed:
            hint = REFUSED_HINTS.get(str(key))
            why = f" ({hint})" if hint else ""
            raise AddonError(f"{COMPOSE_NAME}: {where}'{key}' isn't allowed in add-ons{why}")


def parse_compose(data: bytes, manifest: AddonManifest | None = None) -> ComposeSpec:
    """Parse and check ``compose.yml`` against the safe subset; with ``manifest``, also the
    rules that join the two (the ``open`` service and port)."""
    if len(data) > MAX_COMPOSE_BYTES:
        raise AddonError(f"{COMPOSE_NAME} is larger than {MAX_COMPOSE_BYTES // 1024} KB")
    try:
        raw = yaml.load(data.decode("utf-8"), Loader=_NoAliasLoader)  # a SafeLoader
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise AddonError(f"{COMPOSE_NAME} isn't valid YAML: {e}") from e
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict):
        raise AddonError(f"{COMPOSE_NAME} needs a 'services' section")
    _refuse_unknown(raw, TOP_KEYS, "")
    services = raw["services"]
    if not services or len(services) > MAX_SERVICES:
        raise AddonError(f"{COMPOSE_NAME}: an add-on has 1 to {MAX_SERVICES} services")
    for name, svc in services.items():
        if not isinstance(name, str) or not SERVICE_RE.fullmatch(name):
            raise AddonError(
                f"{COMPOSE_NAME}: service name {name!r}: use 1-30 lowercase letters, digits and '-'"
            )
        if not isinstance(svc, dict):
            raise AddonError(f"{COMPOSE_NAME}: services.{name} must be a map")
        _refuse_unknown(svc, SERVICE_KEYS, f"services.{name}: ")
        if isinstance(svc.get("build"), dict):
            _refuse_unknown(svc["build"], BUILD_KEYS, f"services.{name}.build: ")
    raw.pop("version", None)
    try:
        spec = ComposeSpec.model_validate(raw)
    except ValidationError as e:
        raise AddonError(_validation_message(COMPOSE_NAME, e)) from e

    if len(spec.volumes) > MAX_VOLUMES:
        raise AddonError(f"{COMPOSE_NAME}: at most {MAX_VOLUMES} volumes")
    for name in spec.volumes:
        if not isinstance(name, str) or not VOLUME_RE.fullmatch(name):
            raise AddonError(f"{COMPOSE_NAME}: volume name {name!r}: use lowercase letters, "
                             "digits, '-' and '_'")  # fmt: skip
    for name, svc in spec.services.items():
        where = f"{COMPOSE_NAME}: services.{name}"
        if svc.image is None and svc.build is None:
            raise AddonError(f"{where}: needs 'image' or 'build'")
        for m in svc.volumes:
            if m.name not in spec.volumes:
                raise AddonError(f"{where}: volume '{m.name}' isn't declared under the "
                                 "top-level 'volumes'")  # fmt: skip
        for dep in svc.depends_on:
            if dep not in spec.services or dep == name:
                raise AddonError(f"{where}: depends_on '{dep}' isn't another service")
    _check_cycles(spec)
    if manifest is not None and manifest.open:
        svc = spec.services.get(manifest.open_service or "")
        if svc is None:
            raise AddonError(f"{MANIFEST_NAME}: open = '{manifest.open}', but {COMPOSE_NAME} "
                             f"has no service '{manifest.open_service}'")  # fmt: skip
        if manifest.open_port not in svc.ports:
            raise AddonError(
                f"{MANIFEST_NAME}: open = '{manifest.open}', but service "
                f"'{manifest.open_service}' doesn't list port {manifest.open_port} under 'ports'"
            )
    return spec


def _check_cycles(spec: ComposeSpec) -> None:
    done: set[str] = set()

    def visit(name: str, path: tuple[str, ...]) -> None:
        if name in path:
            loop = " → ".join((*path[path.index(name) :], name))
            raise AddonError(f"{COMPOSE_NAME}: depends_on goes round in a circle: {loop}")
        if name in done:
            return
        for dep in spec.services[name].depends_on:
            visit(dep, (*path, name))
        done.add(name)

    for name in spec.services:
        visit(name, ())


# --- a whole folder --------------------------------------------------------------------


class AddonFolder(BaseModel):
    manifest: AddonManifest
    compose: ComposeSpec


def _inside(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    if not path.is_relative_to(root.resolve()):
        raise AddonError(f"{rel} points outside the add-on folder")
    return path


def _head(path: Path, limit: int) -> bytes:
    with path.open("rb") as f:
        return f.read(limit)


def check_icon(data: bytes, name: str) -> str:
    """The icon's media type; raises if it isn't a small PNG or SVG."""
    if len(data) > MAX_ICON_BYTES:
        raise AddonError(f"icon {name} is larger than {MAX_ICON_BYTES // 1024} KB")
    kind = ICON_TYPES[PurePosixPath(name).suffix.lower()]
    if kind == "image/png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AddonError(f"icon {name} isn't a PNG image")
    if kind == "image/svg+xml" and b"<svg" not in data[:4096]:
        raise AddonError(f"icon {name} isn't an SVG image")
    return kind


def check_folder(folder: Path) -> AddonFolder:
    """Validate an add-on folder (a developer's, or an unpacked package)."""
    if not folder.is_dir():
        raise AddonError(f"{folder} isn't a folder")
    manifest_file = folder / MANIFEST_NAME
    if not manifest_file.is_file():
        raise AddonError(f"{folder} has no {MANIFEST_NAME}")
    manifest = parse_manifest(_head(manifest_file, MAX_MANIFEST_BYTES + 1))
    compose_file = folder / COMPOSE_NAME
    if not compose_file.is_file():
        others = [n for n in ("compose.yaml", "docker-compose.yml", "docker-compose.yaml")
                  if (folder / n).is_file()]  # fmt: skip
        hint = f" (rename {others[0]} to {COMPOSE_NAME})" if others else ""
        raise AddonError(f"{folder} has no {COMPOSE_NAME}{hint}")
    compose = parse_compose(_head(compose_file, MAX_COMPOSE_BYTES + 1), manifest)
    if manifest.icon:
        icon = _inside(folder, manifest.icon)
        if not icon.is_file():
            raise AddonError(f"{MANIFEST_NAME}: icon '{manifest.icon}' isn't in the folder")
        check_icon(_head(icon, MAX_ICON_BYTES + 1), manifest.icon)
    for name, svc in compose.services.items():
        if svc.build is None:
            continue
        context = _inside(folder, svc.build.context)
        if not context.is_dir():
            raise AddonError(f"services.{name}: build context '{svc.build.context}' isn't a "
                             "folder in the add-on")  # fmt: skip
        if svc.build.dockerfile:
            if not _inside(context, svc.build.dockerfile).is_file():
                raise AddonError(f"services.{name}: dockerfile '{svc.build.dockerfile}' "
                                 f"isn't in '{svc.build.context}'")  # fmt: skip
        elif not any((context / n).is_file() for n in ("Containerfile", "Dockerfile")):
            raise AddonError(f"services.{name}: no Dockerfile in '{svc.build.context}'")
    return AddonFolder(manifest=manifest, compose=compose)


def icon_bytes(folder: Path, manifest: AddonManifest) -> tuple[bytes, str] | None:
    """The icon and its media type, from a checked folder."""
    if not manifest.icon:
        return None
    data = _inside(folder, manifest.icon).read_bytes()
    return data, check_icon(data, manifest.icon)


# --- checksums and seals ---------------------------------------------------------------


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def checksum_text(sha256_hex: str, name: str) -> str:
    """The ``.sha256`` file's content (what the seal signs)."""
    return f"{sha256_hex}  {name}\n"


def parse_checksum_text(text: str) -> tuple[str, str]:
    """``(sha256 hex, file name)`` from a ``.sha256`` file."""
    m = re.fullmatch(r"([0-9a-f]{64})  ([^\s/]{1,200})\n?", text[:CHECKSUM_TEXT_MAX])
    if not m or len(text) > CHECKSUM_TEXT_MAX:
        raise AddonError("not a .sha256 file ('<sha256>  <file name>')")
    return m[1], m[2]


def verify_seal(sha256_hex: str, manifest: AddonManifest, signature: str | bytes,
                keys: list[str] | tuple[str, ...]) -> str:  # fmt: skip
    """Check a package's seal: the signature over its checksum text, rebuilt from the hash
    and the manifest (so renaming the file doesn't matter). Returns the key id."""
    text = checksum_text(sha256_hex, manifest.package_name)
    try:
        return signing.verify(text.encode(), signature, keys)
    except signing.SignatureError as e:
        raise AddonError(f"the package's seal doesn't check out: {e}") from e


# --- reading and unpacking packages ----------------------------------------------------


def _member_path(name: str) -> PurePosixPath:
    clean = name.removeprefix("./")
    p = PurePosixPath(clean)
    if (not clean or p.is_absolute() or ".." in p.parts or "\\" in name
            or any(ord(c) < 32 for c in name)):  # fmt: skip
        raise AddonError(f"the package has an unsafe file name: {name[:200]!r}")
    return p


def read_manifest(package: Path) -> AddonManifest:
    """The manifest from the package's first member, without unpacking the rest."""
    try:
        with tarfile.open(package, "r|gz") as tar:
            first = tar.next()
            if first is None or str(_member_path(first.name)) != MANIFEST_NAME:
                raise AddonError(f"not an add-on package: {MANIFEST_NAME} must come first "
                                 "(make it with `build/addon.py pack`)")  # fmt: skip
            if not first.isreg() or first.size > MAX_MANIFEST_BYTES:
                raise AddonError(f"the package's {MANIFEST_NAME} isn't a small file")
            f = tar.extractfile(first)
            assert f is not None
            return parse_manifest(f.read())
    except (tarfile.TarError, EOFError, OSError) as e:
        raise AddonError(f"not an add-on package (a .tar.gz): {e}") from e


def _free_bytes(path: Path) -> int:
    p = path
    while not p.exists():
        p = p.parent
    return shutil.disk_usage(p).free


def safe_unpack(package: Path, dest: Path, *, reserve: int = DISK_RESERVE,
                free_bytes: Callable[[Path], int] = _free_bytes) -> int:  # fmt: skip
    """Unpack a package into ``dest`` (which must not exist yet), refusing anything but
    regular files and folders: no links, devices, absolute paths or ``..``; at most
    :data:`MAX_MEMBERS` entries; unpacked at most 4 times the package and free disk minus
    ``reserve``. Returns the unpacked size. On any refusal ``dest`` is removed again."""
    if dest.exists():
        raise AddonError(f"{dest} already exists")
    limit = min(package.stat().st_size * MAX_UNPACK_RATIO, free_bytes(dest.parent) - reserve)
    total = 0
    dest.mkdir(parents=True, mode=0o755)
    try:
        with tarfile.open(package, "r|gz") as tar:
            for count, member in enumerate(tar, 1):
                rel = _member_path(member.name)
                if count == 1 and str(rel) != MANIFEST_NAME:
                    raise AddonError(f"not an add-on package: {MANIFEST_NAME} must come first")
                if count > MAX_MEMBERS:
                    raise AddonError(f"the package has more than {MAX_MEMBERS} files")
                target = dest / rel
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True, mode=0o755)
                    continue
                if not member.isreg():
                    raise AddonError(f"the package has a link or special file: {rel} (only "
                                     "regular files and folders are allowed)")  # fmt: skip
                total += member.size
                if total > limit:
                    raise AddonError(
                        "the package unpacks to more than 4 times its size, or more than the "
                        "free disk space allows"
                    )
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                mode = 0o755 if member.mode & 0o111 else 0o644
                src = tar.extractfile(member)
                assert src is not None
                try:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 mode)  # fmt: skip
                except FileExistsError as e:
                    raise AddonError(f"the package has {rel} twice") from e
                with os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
    except BaseException as e:
        shutil.rmtree(dest, ignore_errors=True)
        if isinstance(e, tarfile.TarError | EOFError | OSError):
            raise AddonError(f"the package can't be unpacked: {e}") from e
        raise
    return total


# --- packing ---------------------------------------------------------------------------


def _pack_files(folder: Path) -> list[Path]:
    """The folder's files to pack, relative, in a stable order (manifest and compose file
    first). Hidden entries (``.git``, ``.env``, ``.venv``), ``node_modules``,
    ``__pycache__`` and earlier packages are left out; links are refused."""
    files: list[Path] = []
    for root, dirs, names in os.walk(folder, followlinks=False):
        here = Path(root)
        for d in list(dirs):
            if d.startswith(".") or d in PACK_SKIP_DIRS:
                dirs.remove(d)
            elif (here / d).is_symlink():
                raise AddonError(f"{(here / d).relative_to(folder)} is a link; links can't "
                                 "be packed (copy the files instead)")  # fmt: skip
        dirs.sort()
        for n in sorted(names):
            path = here / n
            rel = path.relative_to(folder)
            if n.startswith(".") or n.endswith(PACK_SKIP_SUFFIXES):
                continue
            if str(rel) == IMAGES_ARCHIVE:
                raise AddonError(f"{IMAGES_ARCHIVE} is made by `pack --images`; remove it "
                                 "from the folder")  # fmt: skip
            if path.is_symlink() or not path.is_file():
                raise AddonError(f"{rel} is a link or special file; only regular files can "
                                 "be packed")  # fmt: skip
            files.append(rel)
    first = [Path(MANIFEST_NAME), Path(COMPOSE_NAME)]
    return first + [f for f in files if f not in first]


def _tarinfo(name: str, path: Path) -> tarfile.TarInfo:
    """Fixed owner, time and modes, so the same folder packs to the same files."""
    info = tarfile.TarInfo(name)
    info.size = path.stat().st_size
    info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def pack(folder: Path, out_dir: Path, images_tar: Path | None = None) -> Path:
    """Write ``<id>-<version>.boxaddon`` and its ``.sha256`` into ``out_dir``; returns the
    package path. ``images_tar`` (from ``podman save``) goes in last as ``images.tar``."""
    checked = check_folder(folder)
    files = _pack_files(folder)
    if len(files) + (1 if images_tar else 0) > MAX_MEMBERS:
        raise AddonError(f"the folder has more than {MAX_MEMBERS} files to pack")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / checked.manifest.package_name
    tmp = target.with_name(target.name + ".part")
    unpacked = 0
    try:
        # mtime=0 and no file name in the gzip header too, for the same reason.
        with (
            tmp.open("wb") as raw,
            gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar,
        ):
            for rel in files:
                path = folder / rel
                with path.open("rb") as f:
                    info = _tarinfo(rel.as_posix(), path)
                    unpacked += info.size
                    tar.addfile(info, f)
            if images_tar:
                with images_tar.open("rb") as f:
                    info = _tarinfo(IMAGES_ARCHIVE, images_tar)
                    unpacked += info.size
                    tar.addfile(info, f)
        if unpacked > tmp.stat().st_size * MAX_UNPACK_RATIO:
            raise AddonError("the package would unpack to more than 4 times its size, which "
                             "boxes refuse; leave out large, very compressible files")  # fmt: skip
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    checksum = target.with_name(target.name + CHECKSUM_SUFFIX)
    checksum.write_text(checksum_text(sha256_file(target), target.name))
    return target
