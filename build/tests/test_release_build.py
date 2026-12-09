"""build/release.py: the release CI publishes is one box-manager accepts (SPEC §11)."""

import json
import tomllib
from pathlib import Path

import pytest
from bm_testing import tarball
from build_testing import BUILD, OWUI, release_builder

from box_manager.release import ReleaseSource
from remote_deploy_shared import signing

KEY, PUBKEY = signing.generate()


def bundles(tmp_path: Path, release: str, *platforms: str) -> Path:
    d = tmp_path / "bundles"
    d.mkdir(exist_ok=True)
    for key in platforms:
        for component, version in (("box-manager", release), ("boxd", release),
                                   ("open-webui", OWUI)):  # fmt: skip
            top = f"{component}-{version}-{key}"
            tarball(d / f"{top}.tar.gz", {"bin/x": "#!/bin/sh\n"}, top)
    return d


@pytest.fixture
def key_file(tmp_path):
    f = tmp_path / "release.key"
    f.write_text(KEY + "\n")
    return f


def test_dev_release_is_signed_and_installable(tmp_path, key_file):
    src = bundles(tmp_path, "0.2.0", "linux-arm64")
    ollama = tarball(tmp_path / "ollama-linux-arm64.tar.zst", {"bin/ollama": "#!/bin/sh\n"})
    notes = tmp_path / "notes.md"
    notes.write_text("## What's new\n\nFaster answers.\n")
    out = tmp_path / "release"
    rc = release_builder.main(
        ["0.2.0", "--platforms", "linux-arm64", "--bundles", str(src), "--out", str(out),
         "--ollama", f"{ollama}:0.40.21", "--no-tailscale", "--notes-file", str(notes),
         "--sign", "--key-file", str(key_file)]
    )  # fmt: skip
    assert rc == 0
    names = sorted(p.name for p in out.iterdir())
    assert "box-manager-linux-arm64.tar.gz" in names  # fixed name for get.sh
    assert "box-manager-0.2.0-linux-arm64.tar.gz" not in names  # not stored twice

    source = ReleaseSource(str(out), keys=[PUBKEY])
    m = source.manifest()
    assert source.signature_key == signing.key_id(PUBKEY)
    assert m.release == "0.2.0" and m.notes.startswith("## What's new")
    assert set(m.components) == {"box-manager", "boxd", "open-webui", "ollama"}
    bm = m.artifact("box-manager", "linux-arm64")
    assert bm.version == "0.2.0" and bm.url == "box-manager-linux-arm64.tar.gz"
    assert m.artifact("ollama", "linux-arm64-cuda").version == "0.40.21"
    for component in ("box-manager", "boxd", "open-webui"):
        art = m.artifact(component, "linux-arm64")
        f = source.download(art, tmp_path / "dl")  # checks size and SHA-256
        assert f.stat().st_size == art.size
    source.close()

    # get.sh's checksum file is signed too, and names the file it covers.
    sums = out / "box-manager-linux-arm64.tar.gz.sha256"
    assert sums.read_text().endswith("  box-manager-linux-arm64.tar.gz\n")
    sig = (out / "box-manager-linux-arm64.tar.gz.sha256.sig").read_text()
    assert signing.verify(sums.read_bytes(), sig, [PUBKEY])


def test_multi_platform_release_points_at_pinned_upstream(tmp_path, key_file):
    src = bundles(tmp_path, "0.3.0-rc.1", "linux-amd64", "linux-arm64")
    out = tmp_path / "release"
    release_builder.main(
        ["0.3.0-rc.1", "--platforms", "linux-amd64,linux-arm64", "--bundles", str(src),
         "--out", str(out), "--sign", "--key-file", str(key_file)]
    )  # fmt: skip
    m = json.loads((out / "manifest.json").read_text())
    pinned = tomllib.loads((BUILD / "upstream.toml").read_text())
    for component in ("ollama", "tailscale"):
        for key in ("linux-amd64", "linux-arm64"):
            entry = pinned[component][key]
            for k in entry["keys"]:
                art = m["components"][component][k]
                assert art["url"] == entry["url"] and art["url"].startswith("https://")
                assert (art["sha256"], art["size"]) == (entry["sha256"], entry["size"])
                assert art["version"] == pinned[component]["version"]
    assert {"linux-amd64-cpu", "linux-amd64-cuda", "linux-arm64-cpu"} <= set(
        m["components"]["ollama"]
    )
    # Upstream builds aren't copied into the release.
    assert not any(p.name.startswith(("ollama", "tailscale")) for p in out.iterdir())
    assert len(list(out.glob("box-manager-*.tar.gz.sha256.sig"))) == 2


@pytest.mark.parametrize(
    "release, platforms, extra, error",
    [
        ("0.2.0", "linux-amd64", [], "Missing"),  # no bundle for that platform
        ("v0.2", "linux-arm64", [], "Not a release version"),
        ("0.2.0", "linux-arm64", ["--require-trusted"], "not in RELEASE_PUBLIC_KEYS"),
    ],
)
def test_refuses(tmp_path, key_file, release, platforms, extra, error):
    src = bundles(tmp_path, "0.2.0", "linux-arm64")
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as e:
        release_builder.main(
            [release, "--platforms", platforms, "--bundles", str(src), "--out", str(out),
             "--sign", "--key-file", str(key_file), *extra]
        )  # fmt: skip
    assert error in str(e.value)
    assert not (out / "manifest.json.sig").exists()
