"""installer/get.sh: it runs box-manager only from a release signed with a trusted key.

Runs the real script (sh, curl, openssl) against a file:// release that build/release.py
made; a fake ``id`` passes the root check and the fake box-manager records its arguments.
"""

import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest
from bm_testing import tarball
from build_testing import OWUI, release_builder

from remote_deploy_shared import signing

ROOT = Path(__file__).resolve().parents[2]
GET_SH = ROOT / "installer" / "get.sh"
KEY, PUBKEY = signing.generate()
OTHER_KEY, OTHER_PUBKEY = signing.generate()

pytestmark = pytest.mark.skipif(
    platform.system() != "Linux" or not all(map(shutil.which, ("curl", "openssl", "sh"))),
    reason="get.sh runs on Linux with curl and openssl",
)
KEY_PLATFORM = "linux-" + {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), "")


@pytest.fixture
def release(tmp_path) -> Path:
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    for component, version in (("box-manager", "0.2.0"), ("boxd", "0.2.0"), ("open-webui", OWUI)):
        top = f"{component}-{version}-{KEY_PLATFORM}"
        script = '#!/bin/sh\nprintf "%s\\n" "$@" > "$GET_SH_ARGS"\n'
        tarball(bundles / f"{top}.tar.gz", {"bin/box-manager": script}, top)
    key_file = tmp_path / "k"
    key_file.write_text(KEY)
    out = tmp_path / "release"
    ollama = tarball(tmp_path / "ollama.tar.zst", {"bin/ollama": "x"})
    release_builder.main(
        ["0.2.0", "--platforms", KEY_PLATFORM, "--bundles", str(bundles), "--out", str(out),
         "--ollama", f"{ollama}:1.0.0", "--no-tailscale", "--sign", "--key-file", str(key_file)]
    )  # fmt: skip
    return out


def get_sh(tmp_path: Path, release: Path, pubkey: str | None, *args: str):
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    (fake / "id").write_text("#!/bin/sh\necho 0\n")
    (fake / "id").chmod(0o755)
    env = {
        "PATH": f"{fake}:{os.environ['PATH']}",
        "BOX_RELEASE": f"file://{release}/",
        "BOX_CC_URL": "http://cc.test",
        "GET_SH_ARGS": str(tmp_path / "args"),
    }
    if pubkey is not None:
        env["BOX_RELEASE_PUBKEY"] = pubkey
    return subprocess.run(
        ["sh", str(GET_SH), *args], env=env, capture_output=True, text=True, timeout=60
    )


def test_signed_release_runs_box_manager(tmp_path, release):
    r = get_sh(tmp_path, release, PUBKEY, "ACME-7K2Q-M4XD")
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "args").read_text().split()
    assert args[:3] == ["install", "--claim", "ACME-7K2Q-M4XD"]
    assert args[args.index("--release-pubkey") + 1] == PUBKEY  # box-manager trusts it too
    assert args[args.index("--release") + 1] == f"file://{release}/"


@pytest.mark.parametrize("case", ["wrong key", "no key", "bad key", "tampered sums",
                                  "tampered bundle", "unsigned"])  # fmt: skip
def test_refuses(tmp_path, release, case):
    pubkey = {"wrong key": OTHER_PUBKEY, "no key": None, "bad key": "x y"}.get(case, PUBKEY)
    name = f"box-manager-{KEY_PLATFORM}.tar.gz"
    if case == "tampered sums":  # points at a different bundle; signature no longer matches
        (release / f"{name}.sha256").write_text(f"{'0' * 64}  {name}\n")
    if case == "tampered bundle":
        with (release / name).open("ab") as f:
            f.write(b"\0")
    if case == "unsigned":
        (release / f"{name}.sha256.sig").unlink()
    r = get_sh(tmp_path, release, pubkey, "ACME-7K2Q-M4XD")
    assert r.returncode != 0
    assert not (tmp_path / "args").exists()  # box-manager never ran
    expected = {
        "wrong key": "signature is not valid",
        "tampered sums": "signature is not valid",
        "no key": "no release key",
        "bad key": "not a base64 key",
        "tampered bundle": "checksum mismatch",
        "unsigned": "download failed",
    }[case]
    assert expected in r.stderr
