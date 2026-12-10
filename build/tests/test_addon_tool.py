"""build/addon.py: check, pack (with and without images) and seal add-ons (SPEC §19)."""

import tarfile
from pathlib import Path

import pytest
from build_testing import addon_tool

from remote_deploy_shared import addons, signing

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
KEY, PUBKEY = signing.generate()


@pytest.fixture
def folder(tmp_path) -> Path:
    f = tmp_path / "notes"
    (f / "app").mkdir(parents=True)
    (f / "addon.toml").write_text(
        'manifest_version = 1\nid = "notes"\nname = "Notes"\nversion = "1.2.0"\n'
        'icon = "icon.png"\nopen = "app:3000"\n'
    )
    (f / "compose.yml").write_text(
        "services:\n"
        "  app:\n    build: {context: app, dockerfile: Containerfile}\n    ports: [3000]\n"
        "    depends_on: [db]\n"
        "  db:\n    image: docker.io/library/postgres:16\n    volumes: [pg:/var/lib/pg]\n"
        "volumes:\n  pg:\n"
    )
    (f / "icon.png").write_bytes(PNG)
    (f / "app" / "Containerfile").write_text("FROM node:22\n")
    return f


def test_check_folder_and_package(folder, tmp_path, capsys):
    assert addon_tool.main(["check", str(folder)]) == 0
    out = capsys.readouterr().out
    assert "notes 1.2.0: Notes" in out and "build app" in out and "postgres:16" in out
    assert "OK: the folder is a valid add-on." in out

    assert addon_tool.main(["pack", str(folder), "--out", str(tmp_path / "out")]) == 0
    package = tmp_path / "out" / "notes-1.2.0.boxaddon"
    assert package.is_file() and Path(f"{package}.sha256").is_file()
    assert addon_tool.main(["check", str(package)]) == 0
    out = capsys.readouterr().out
    assert "checksum: matches" in out and "seal: none" in out


def test_check_reports_problems(folder, capsys):
    (folder / "compose.yml").write_text("services:\n  app:\n    image: x\n    privileged: true\n")
    assert addon_tool.main(["check", str(folder)]) == 1
    assert "'privileged' isn't allowed in add-ons" in capsys.readouterr().err


def test_check_catches_a_changed_package(folder, tmp_path, capsys):
    addon_tool.main(["pack", str(folder), "--out", str(tmp_path)])
    package = tmp_path / "notes-1.2.0.boxaddon"
    Path(f"{package}.sha256").write_text(addons.checksum_text("0" * 64, package.name))
    assert addon_tool.main(["check", str(package)]) == 1
    assert "doesn't match the package" in capsys.readouterr().err


def test_sign_and_check_the_seal(folder, tmp_path, capsys):
    addon_tool.main(["pack", str(folder), "--out", str(tmp_path)])
    package = tmp_path / "notes-1.2.0.boxaddon"
    key_file = tmp_path / "key"
    key_file.write_text(KEY)
    assert addon_tool.main(["sign", f"{package}.sha256", "--key-file", str(key_file)]) == 0
    sig = Path(f"{package}.sha256.sig").read_text()
    sha = addons.sha256_file(package)
    assert addons.verify_seal(sha, addons.read_manifest(package), sig, [PUBKEY])
    capsys.readouterr()

    assert addon_tool.main(["check", str(package), "--pubkey", PUBKEY]) == 0
    assert "seal: good" in capsys.readouterr().out
    _, other = signing.generate()
    assert addon_tool.main(["check", str(package), "--pubkey", other]) == 1
    assert "seal doesn't check out" in capsys.readouterr().err


def test_sign_refuses_a_stale_checksum(folder, tmp_path, capsys, monkeypatch):
    addon_tool.main(["pack", str(folder), "--out", str(tmp_path)])
    package = tmp_path / "notes-1.2.0.boxaddon"
    package.write_bytes(package.read_bytes() + b"changed")
    monkeypatch.setenv("RELEASE_SIGNING_KEY", KEY)
    assert addon_tool.main(["sign", f"{package}.sha256"]) == 1
    assert "pack it again" in capsys.readouterr().err
    assert not Path(f"{package}.sha256.sig").exists()


def test_pack_with_images_builds_pulls_and_saves(folder, tmp_path):
    calls: list[list[str]] = []

    def runner(cmd):
        calls.append(list(cmd))
        if cmd[1] == "save":
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"image layers" * 10)

    out = tmp_path / "out"
    out.mkdir()
    assert addon_tool.pack(folder, out, with_images=True, runner=runner) == 0
    assert calls == [
        ["podman", "build", "-t", "localhost/rd-notes-app:1.2.0",
         "-f", str(folder / "app" / "Containerfile"), str(folder / "app")],
        ["podman", "pull", "docker.io/library/postgres:16"],
        ["podman", "save", "--multi-image-archive", "-o", calls[2][4],
         "localhost/rd-notes-app:1.2.0", "docker.io/library/postgres:16"],
    ]  # fmt: skip
    with tarfile.open(out / "notes-1.2.0.boxaddon") as tar:
        assert tar.getnames()[-1] == "images.tar"
    assert sorted(p.name for p in out.iterdir()) == [
        "notes-1.2.0.boxaddon",
        "notes-1.2.0.boxaddon.sha256",
    ], "the temporary images.tar is cleaned up"
