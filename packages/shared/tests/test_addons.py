"""Add-on format (SPEC §19): manifest, compose subset, packing, safe unpack, seals."""

import io
import os
import tarfile
from pathlib import Path

import pytest

from remote_deploy_shared import addons, signing
from remote_deploy_shared.addons import AddonError

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32

MANIFEST = """\
manifest_version = 1
id = "hello-box"
name = "Hello box"
version = "1.0.0"
summary = "Says hello."
icon = "icon.png"
open = "web:8080"
health = "/healthz"

[permissions]
network = "none"
memory_mb = 256
"""

COMPOSE = """\
services:
  web:
    build: ./web
    environment:
      GREETING: hi
      DEBUG: false
      PORT: 8080
    ports: ["8080"]
    volumes: [data:/data]
    depends_on: [db]
  db:
    image: docker.io/library/postgres:16
    environment: [POSTGRES_PASSWORD=secret]
    volumes: ["pg:/var/lib/postgresql/data"]
volumes:
  data:
  pg: {}
"""


def make_folder(root: Path, manifest: str = MANIFEST, compose: str = COMPOSE) -> Path:
    folder = root / "hello"
    (folder / "web").mkdir(parents=True)
    (folder / "addon.toml").write_text(manifest)
    (folder / "compose.yml").write_text(compose)
    (folder / "icon.png").write_bytes(PNG)
    (folder / "web" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (folder / "web" / "app.py").write_text("print('hi')\n")
    return folder


def manifest(**changes) -> addons.AddonManifest:
    lines = [ln for ln in MANIFEST.splitlines() if ln.split(" =")[0] not in changes]
    head = [f"{k} = {v}" for k, v in changes.items() if v is not None]
    return addons.parse_manifest("\n".join(head + lines).encode())


# --- manifest --------------------------------------------------------------------------


def test_manifest_parses_with_defaults():
    m = addons.parse_manifest(b'manifest_version = 1\nid = "ab"\nname = "A b"\nversion = "0.1.0"\n')
    assert m.open is None and m.open_service is None and m.health == "/"
    assert m.permissions.network == "none" and m.permissions.ai is True
    assert m.permissions.memory_mb == 512 and m.permissions.cpus == 1.0
    assert m.package_name == "ab-0.1.0.boxaddon"


def test_manifest_open_parts():
    m = manifest()
    assert (m.open_service, m.open_port) == ("web", 8080)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"id": '"Hello"'}, "id: must be 2-40"),
        ({"id": '"1abc"'}, "id: must be 2-40"),
        ({"id": '"a"'}, "id: must be 2-40"),
        ({"version": '"1.0"'}, "version: must be a version"),
        ({"version": '"../1.0.0"'}, "version: must be a version"),
        ({"open": '"web"'}, "open: must be"),
        ({"open": '"web:99999"'}, "open: must be"),
        ({"icon": '"/etc/icon.png"'}, "icon: icon must be a path inside"),
        ({"icon": '"../icon.png"'}, "icon: icon must be a path inside"),
        ({"icon": '"icon.gif"'}, "icon: must be a .png or .svg"),
        ({"health": '"healthz"'}, "health: must be a path"),
        ({"name": '"' + "x" * 61 + '"'}, "name:"),
        ({"manifest_version": "2"}, "manifest_version:"),
        ({"colour": '"red"'}, "colour: isn't a known setting"),
    ],
)
def test_manifest_refusals(changes, message):
    with pytest.raises(AddonError, match=message):
        manifest(**changes)


def test_manifest_refuses_bad_toml_and_size():
    with pytest.raises(AddonError, match="isn't valid TOML"):
        addons.parse_manifest(b"id = ")
    with pytest.raises(AddonError, match="larger than"):
        addons.parse_manifest(b"#" * (addons.MAX_MANIFEST_BYTES + 1))
    with pytest.raises(AddonError, match="id: is required"):
        addons.parse_manifest(b'manifest_version = 1\nname = "x"\nversion = "1.0.0"\n')
    with pytest.raises(AddonError, match="network"):
        addons.parse_manifest((MANIFEST.replace('"none"', '"everything"')).encode())


# --- compose subset --------------------------------------------------------------------


def test_compose_parses_the_subset():
    spec = addons.parse_compose(COMPOSE.encode(), manifest())
    web, db = spec.services["web"], spec.services["db"]
    assert web.build is not None and web.build.context == "web" and web.image is None
    assert web.environment == {"GREETING": "hi", "DEBUG": "false", "PORT": "8080"}
    assert web.ports == [8080] and web.depends_on == ["db"]
    assert web.volumes == [addons.VolumeMount(name="data", path="/data")]
    assert db.environment == {"POSTGRES_PASSWORD": "secret"}
    assert spec.volumes == ["data", "pg"]


def test_compose_long_forms_and_version_key():
    spec = addons.parse_compose(
        b"""
version: "3.8"
services:
  app:
    build: {context: ., dockerfile: docker/App.Dockerfile}
    command: ["node", "server.js", 3]
    entrypoint: /bin/sh -c
    ports: [3000, "9000/tcp"]
    volumes: ["cfg:/etc/app:ro"]
    depends_on: {cache: {condition: service_started}}
    working_dir: /srv
    user: "1000"
  cache:
    image: redis:7
volumes: {cfg: null}
"""
    )
    app = spec.services["app"]
    assert app.build == addons.ComposeBuild(context=".", dockerfile="docker/App.Dockerfile")
    assert app.command == ["node", "server.js", "3"] and app.entrypoint == "/bin/sh -c"
    assert app.ports == [3000, 9000] and app.depends_on == ["cache"]
    assert app.volumes[0].read_only


@pytest.mark.parametrize(
    ("compose", "message"),
    [
        ("services:\n  web:\n    image: x\n    privileged: true\n",
         "services.web: 'privileged' isn't allowed in add-ons \\(add-ons run without"),
        ("services:\n  web:\n    image: x\n    network_mode: host\n", "'network_mode' isn't"),
        ("services:\n  web:\n    image: x\n    cap_add: [NET_ADMIN]\n", "'cap_add' isn't"),
        ("services:\n  web:\n    image: x\n    devices: [/dev/sda]\n", "'devices' isn't"),
        ("services:\n  web:\n    image: x\n    pid: host\n", "'pid' isn't"),
        ("services:\n  web:\n    image: x\n    extra_hosts: [a:1.2.3.4]\n", "'extra_hosts'"),
        ("services:\n  web:\n    image: x\n    security_opt: [x]\n", "'security_opt'"),
        ("services:\n  web:\n    image: x\n    volumes_from: [db]\n", "'volumes_from'"),
        ("services:\n  web:\n    image: x\n    secrets: [s]\n", "'secrets'"),
        ("services:\n  web:\n    image: x\n    build: {context: ., args: {A: 1}}\n",
         "services.web.build: 'args' isn't allowed"),
        ("services:\n  web:\n    image: x\nsecrets: {s: {file: /etc/shadow}}\n",
         "'secrets' isn't allowed"),
        ("services:\n  web:\n    image: x\nx-common: {}\n", "'x-common' isn't allowed"),
        ("services:\n  web:\n    image: x\n    volumes: [/etc:/etc]\n", "folders of the host"),
        ("services:\n  web:\n    image: x\n    volumes: [./data:/data]\n", "folders of the host"),
        ("services:\n  web:\n    image: x\n    volumes: [~/x:/data]\n", "folders of the host"),
        ("services:\n  web:\n    image: x\n    volumes: [/data]\n", "folders of the host"),
        ("services:\n  web:\n    image: x\n    volumes: [d:data]\nvolumes: {d: }\n",
         "must start with /"),
        ("services:\n  web:\n    image: x\n    volumes: [d:/data:z]\nvolumes: {d: }\n",
         "'name:/path:ro'"),
        ("services:\n  web:\n    image: x\n    volumes: [{type: bind, source: /, target: /h}]\n",
         "write volumes as"),
        ("services:\n  web:\n    image: x\n    volumes: [d:/data]\n", "isn't declared"),
        ("services:\n  web:\n    image: x\nvolumes: {d: {driver: local}}\n", "volume options"),
        ("services:\n  web:\n    image: x\n    ports: ['80:8080']\n", "host ports aren't"),
        ("services:\n  web:\n    image: x\n    ports: ['127.0.0.1:80:8080']\n", "host ports"),
        ("services:\n  web:\n    image: x\n    ports: [0]\n", "isn't a container port"),
        ("services:\n  web:\n    image: x\n    environment: {BOX_API_KEY: x}\n",
         "set by the box"),
        ("services:\n  web:\n    image: x\n    environment: [PATH]\n", "NAME=value"),
        ("services:\n  web:\n    image: x\n    environment: {HOME: }\n", "give it a value"),
        ("services:\n  web:\n    image: x\n    environment: {'A B': 1}\n", "valid variable"),
        ("services:\n  web:\n    image: x\n    depends_on: [db]\n", "isn't another service"),
        ("services:\n  web:\n    image: x\n    depends_on: [web]\n", "isn't another service"),
        ("services:\n  web:\n    image: x\n    depends_on: {db: {condition: service_healthy}}\n"
         "  db:\n    image: y\n", "service_started"),
        ("services:\n  a:\n    image: x\n    depends_on: [b]\n  b:\n    image: x\n"
         "    depends_on: [a]\n", "circle: a → b → a"),
        ("services:\n  web: {}\n", "needs 'image' or 'build'"),
        ("services:\n  Web:\n    image: x\n", "service name 'Web'"),
        ("services:\n  web:\n    image: x\n    build: ../outside\n", "path inside"),
        ("services:\n  web:\n    image: 'a b'\n", "image reference"),
        ("services: {}\n", "1 to 10 services"),
        ("volumes: {}\n", "needs a 'services' section"),
        ("services:\n  web: &w\n    image: x\n  db: *w\n", "aliases"),
        ("services: [", "isn't valid YAML"),
    ],
)  # fmt: skip
def test_compose_refusals(compose, message):
    with pytest.raises(AddonError, match=message):
        addons.parse_compose(compose.encode())


def test_compose_caps():
    many = "services:\n" + "".join(f"  s{i}:\n    image: x\n" for i in range(11))
    with pytest.raises(AddonError, match="1 to 10 services"):
        addons.parse_compose(many.encode())
    vols = "services:\n  web:\n    image: x\nvolumes:\n" + "".join(f"  v{i}:\n" for i in range(21))
    with pytest.raises(AddonError, match="at most 20 volumes"):
        addons.parse_compose(vols.encode())
    with pytest.raises(AddonError, match="larger than"):
        addons.parse_compose(b"#" * (addons.MAX_COMPOSE_BYTES + 1))


def test_compose_open_service_must_exist_and_expose_the_port():
    with pytest.raises(AddonError, match="no service 'site'"):
        addons.parse_compose(COMPOSE.encode(), manifest(open='"site:8080"'))
    with pytest.raises(AddonError, match="doesn't list port 9000"):
        addons.parse_compose(COMPOSE.encode(), manifest(open='"web:9000"'))
    # A background add-on (no open) needs no ports.
    addons.parse_compose(b"services:\n  job:\n    image: x\n", manifest(open=None))


# --- folders ---------------------------------------------------------------------------


def test_check_folder(tmp_path):
    checked = addons.check_folder(make_folder(tmp_path))
    assert checked.manifest.id == "hello-box"
    assert set(checked.compose.services) == {"web", "db"}
    data, kind = addons.icon_bytes(tmp_path / "hello", checked.manifest)
    assert data == PNG and kind == "image/png"


def test_check_folder_problems(tmp_path):
    folder = make_folder(tmp_path)
    (folder / "icon.png").write_bytes(b"GIF89a")
    with pytest.raises(AddonError, match="isn't a PNG"):
        addons.check_folder(folder)
    (folder / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * addons.MAX_ICON_BYTES)
    with pytest.raises(AddonError, match="larger than 256 KB"):
        addons.check_folder(folder)
    (folder / "icon.png").unlink()
    with pytest.raises(AddonError, match=r"icon 'icon\.png' isn't in the folder"):
        addons.check_folder(folder)
    (folder / "icon.png").write_bytes(PNG)
    (folder / "web" / "Dockerfile").unlink()
    with pytest.raises(AddonError, match="no Dockerfile in 'web'"):
        addons.check_folder(folder)
    (folder / "web" / "Containerfile").write_text("FROM x\n")
    addons.check_folder(folder)
    (folder / "compose.yml").rename(folder / "docker-compose.yml")
    with pytest.raises(AddonError, match=r"rename docker-compose\.yml to compose\.yml"):
        addons.check_folder(folder)


def test_check_folder_build_context_must_stay_inside(tmp_path):
    folder = make_folder(tmp_path)
    (tmp_path / "outside").mkdir()
    (folder / "web").rename(folder / "real-web")
    (folder / "web").symlink_to(tmp_path / "outside")
    with pytest.raises(AddonError, match="points outside"):
        addons.check_folder(folder)


# --- packing and reading ---------------------------------------------------------------


def members(package: Path) -> list[tarfile.TarInfo]:
    with tarfile.open(package, "r:gz") as tar:
        return tar.getmembers()


def test_pack_layout_and_checksum(tmp_path):
    folder = make_folder(tmp_path)
    (folder / ".env").write_text("SECRET=1\n")
    (folder / ".git").mkdir()
    (folder / ".git" / "HEAD").write_text("x")
    (folder / "web" / "node_modules").mkdir()
    (folder / "web" / "node_modules" / "x.js").write_text("x")
    (folder / "web" / "__pycache__").mkdir()
    (folder / "old-0.9.0.boxaddon").write_bytes(b"x")
    os.chmod(folder / "web" / "app.py", 0o755)

    package = addons.pack(folder, tmp_path / "out")
    assert package.name == "hello-box-1.0.0.boxaddon"
    names = [m.name for m in members(package)]
    assert names[:2] == ["addon.toml", "compose.yml"]
    assert sorted(names[2:]) == ["icon.png", "web/Dockerfile", "web/app.py"]
    by_name = {m.name: m for m in members(package)}
    assert by_name["web/app.py"].mode == 0o755 and by_name["icon.png"].mode == 0o644
    assert all(m.uid == 0 and m.mtime == 0 and m.uname == "" for m in by_name.values())

    checksum = package.with_name(package.name + ".sha256").read_text()
    assert checksum == f"{addons.sha256_file(package)}  hello-box-1.0.0.boxaddon\n"
    assert addons.parse_checksum_text(checksum) == (addons.sha256_file(package), package.name)

    # The same folder packs to the same bytes (stable order, owners, times).
    again = addons.pack(folder, tmp_path / "out2")
    assert again.read_bytes() == package.read_bytes()


def test_pack_with_images_puts_them_last(tmp_path):
    folder = make_folder(tmp_path)
    images = tmp_path / "images.tar"
    images.write_bytes(os.urandom(1000))  # incompressible, like real image layers
    package = addons.pack(folder, tmp_path / "out", images)
    assert [m.name for m in members(package)][-1] == "images.tar"


def test_pack_refusals(tmp_path):
    folder = make_folder(tmp_path)
    (folder / "web" / "link").symlink_to("/etc/passwd")
    with pytest.raises(AddonError, match="web/link is a link"):
        addons.pack(folder, tmp_path / "out")
    (folder / "web" / "link").unlink()
    (folder / "images.tar").write_bytes(b"x")
    with pytest.raises(AddonError, match="made by `pack --images`"):
        addons.pack(folder, tmp_path / "out")
    (folder / "images.tar").unlink()
    (folder / "web" / "zeros.bin").write_bytes(b"\0" * 5_000_000)
    with pytest.raises(AddonError, match="more than 4 times"):
        addons.pack(folder, tmp_path / "out")
    assert not list((tmp_path / "out").iterdir()), "nothing half-written is left"


def test_read_manifest_reads_only_the_first_member(tmp_path):
    package = addons.pack(make_folder(tmp_path), tmp_path / "out")
    assert addons.read_manifest(package).id == "hello-box"


def hostile(tmp_path: Path, entries: list[tuple[tarfile.TarInfo, bytes | None]],
            first_manifest: bool = True) -> Path:  # fmt: skip
    """A tar.gz with the given raw entries (after a valid addon.toml, unless told not to)."""
    path = tmp_path / "evil.boxaddon"
    with tarfile.open(path, "w:gz") as tar:
        if first_manifest:
            info = tarfile.TarInfo("addon.toml")
            info.size = len(MANIFEST)
            tar.addfile(info, io.BytesIO(MANIFEST.encode()))
        for info, data in entries:
            if data is not None:
                info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return path


def entry(name: str, kind: bytes = tarfile.REGTYPE, link: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    return info


def test_read_manifest_refusals(tmp_path):
    with pytest.raises(AddonError, match="must come first"):
        addons.read_manifest(hostile(tmp_path, [(entry("compose.yml"), b"x")], False))
    (tmp_path / "plain.boxaddon").write_bytes(b"not a tar")
    with pytest.raises(AddonError, match="not an add-on package"):
        addons.read_manifest(tmp_path / "plain.boxaddon")


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([(entry("/etc/cron.d/x"), b"x")], "unsafe file name"),
        ([(entry("../../x"), b"x")], "unsafe file name"),
        ([(entry("a/../../x"), b"x")], "unsafe file name"),
        ([(entry("a\\..\\x"), b"x")], "unsafe file name"),
        ([(entry("link", tarfile.SYMTYPE, "/etc/passwd"), None)], "link or special file"),
        ([(entry("hard", tarfile.LNKTYPE, "addon.toml"), None)], "link or special file"),
        ([(entry("dev", tarfile.CHRTYPE), None)], "link or special file"),
        ([(entry("fifo", tarfile.FIFOTYPE), None)], "link or special file"),
        ([(entry("addon.toml"), b"again")], "has addon.toml twice"),
        ([(entry("big"), b"\0" * 2_000_000)], "more than 4 times"),
    ],
)
def test_safe_unpack_refuses_hostile_archives(tmp_path, entries, message):
    dest = tmp_path / "dest"
    with pytest.raises(AddonError, match=message):
        addons.safe_unpack(hostile(tmp_path, entries), dest)
    assert not dest.exists(), "a refused package leaves nothing behind"
    assert not (tmp_path.parent / "x").exists()


def test_safe_unpack_member_and_disk_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(addons, "MAX_MEMBERS", 3)
    many = hostile(tmp_path, [(entry(f"f{i}"), b"x") for i in range(3)])
    with pytest.raises(AddonError, match="more than 3 files"):
        addons.safe_unpack(many, tmp_path / "dest")
    monkeypatch.setattr(addons, "MAX_MEMBERS", 5000)
    with pytest.raises(AddonError, match="free disk space"):
        addons.safe_unpack(many, tmp_path / "dest", free_bytes=lambda _: addons.DISK_RESERVE)
    assert not (tmp_path / "dest").exists()


def test_safe_unpack_round_trip(tmp_path):
    folder = make_folder(tmp_path)
    os.chmod(folder / "web" / "app.py", 0o755)
    package = addons.pack(folder, tmp_path / "out")
    dest = tmp_path / "unpacked"
    size = addons.safe_unpack(package, dest)
    assert size == sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())
    assert (dest / "web" / "app.py").stat().st_mode & 0o777 == 0o755
    assert (dest / "icon.png").stat().st_mode & 0o777 == 0o644
    assert addons.check_folder(dest).manifest.version == "1.0.0"
    with pytest.raises(AddonError, match="already exists"):
        addons.safe_unpack(package, dest)


# --- seals -----------------------------------------------------------------------------


def test_seal_round_trip_and_refusals(tmp_path):
    key, pub = signing.generate()
    _, other = signing.generate()
    package = addons.pack(make_folder(tmp_path), tmp_path / "out")
    sha = addons.sha256_file(package)
    m = addons.read_manifest(package)
    sig = signing.sign(addons.checksum_text(sha, package.name).encode(), key)
    assert addons.verify_seal(sha, m, sig, [pub]) == signing.key_id(pub)
    # Renaming the file doesn't matter: the text is rebuilt from the manifest.
    renamed = package.rename(tmp_path / "download.boxaddon")
    assert addons.verify_seal(addons.sha256_file(renamed), m, sig, [other, pub])
    with pytest.raises(AddonError, match="doesn't match any trusted"):
        addons.verify_seal(sha, m, sig, [other])
    with pytest.raises(AddonError, match="doesn't match any trusted"):
        addons.verify_seal("0" * 64, m, sig, [pub])
    newer = m.model_copy(update={"version": "1.0.1"})
    with pytest.raises(AddonError, match="doesn't match any trusted"):
        addons.verify_seal(sha, newer, sig, [pub])
    with pytest.raises(AddonError, match="no release public key"):
        addons.verify_seal(sha, m, sig, [])


@pytest.mark.parametrize(
    "text", ["", "abc  x.boxaddon\n", "0" * 64 + " x.boxaddon\n", "0" * 64 + "  a/b\n"]
)
def test_checksum_text_refusals(text):
    with pytest.raises(AddonError, match=r"not a \.sha256 file"):
        addons.parse_checksum_text(text)


def test_image_tag_and_version_order():
    assert addons.image_tag("hello-box", "web", "1.0.0") == "localhost/rd-hello-box-web:1.0.0"
    assert addons.version_key("1.10.0") > addons.version_key("1.9.0")
    assert addons.version_key("1.0.0") > addons.version_key("1.0.0-rc.1")
