import json
from datetime import UTC, datetime

import httpx
import pytest
from bm_testing import TEST_PUBKEY, FakeRunner, make_release, write_manifest

from box_manager import paths
from box_manager.access import Access, parse_sessions, sshd_dropin
from box_manager.platform.linux import Linux
from box_manager.release import (
    ReleaseError,
    ReleaseSource,
    install_component,
    installed_version,
    platform_keys,
    trusted_keys,
)
from box_manager.system import CommandError, System
from remote_deploy_shared import signing
from remote_deploy_shared.hardware import HardwareProfile


def test_platform_keys():
    cuda = HardwareProfile(os="linux", arch="arm64", accelerator="cuda")
    assert platform_keys(cuda, "boxd") == ["linux-arm64"]
    assert platform_keys(cuda, "ollama") == ["linux-arm64-cuda", "linux-arm64-cpu"]
    cpu = HardwareProfile(os="linux", arch="amd64", accelerator="cpu")
    assert platform_keys(cpu, "ollama") == ["linux-amd64-cpu"]


def test_release_from_url_and_reinstall(tmp_path):
    rel = make_release(tmp_path / "rel")

    def handler(request: httpx.Request) -> httpx.Response:
        f = rel / request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=f.read_bytes()) if f.exists() else httpx.Response(404)

    src = ReleaseSource("https://get.test/releases/stable/", keys=[TEST_PUBKEY],
                        transport=httpx.MockTransport(handler))  # fmt: skip
    assert src.manifest_url == "https://get.test/releases/stable/manifest.json"
    hw = HardwareProfile(os="linux", arch="arm64", accelerator="cuda")
    art = src.artifact("ollama", hw)  # CUDA build missing → the CPU one
    assert art is not None and art.version == "0.13.0"
    archive = src.download(art, tmp_path / "dl")
    system = System(tmp_path / "root")
    assert install_component(system, "ollama", archive, art.version)
    assert not install_component(system, "ollama", archive, art.version)  # already current
    assert installed_version(system, "ollama") == "0.13.0"
    assert (
        src.artifact("boxd", HardwareProfile(os="darwin", arch="arm64", accelerator="metal"))
        is None
    )


def test_release_errors(tmp_path):
    keys = [TEST_PUBKEY]
    with pytest.raises(ReleaseError, match="Can't read the release manifest"):
        ReleaseSource(str(tmp_path / "nowhere"), keys=keys).manifest()
    write_manifest(tmp_path, {"release": "1"})
    with pytest.raises(ReleaseError, match="not valid"):
        ReleaseSource(str(tmp_path), keys=keys).manifest()


def test_release_signature_is_checked_before_anything_else(tmp_path):
    rel = make_release(tmp_path / "rel")
    keys = [TEST_PUBKEY]
    assert ReleaseSource(str(rel), keys=keys).manifest().release == "0.1.0"
    # changed after signing
    (rel / "manifest.json").write_text((rel / "manifest.json").read_text() + " ")
    with pytest.raises(ReleaseError, match="signature check failed: signature doesn't match"):
        ReleaseSource(str(rel), keys=keys).manifest()
    # signed with another key
    other, _ = signing.generate()
    write_manifest(rel, {"release": "0.1.0", "components": {}, "catalog": "x"}, key=other)
    with pytest.raises(ReleaseError, match="doesn't match any trusted"):
        ReleaseSource(str(rel), keys=keys).manifest()
    # no signature at all, or no trusted key configured
    (rel / "manifest.json.sig").unlink()
    with pytest.raises(ReleaseError, match="Can't read the release signature"):
        ReleaseSource(str(rel), keys=keys).manifest()
    write_manifest(rel, {"release": "0.1.0", "components": {}, "catalog": "x"})
    with pytest.raises(ReleaseError, match="no release public key"):
        ReleaseSource(str(rel), keys=[]).manifest()
    # oversized manifest: refused before verifying or parsing
    (rel / "manifest.json").write_bytes(b" " * ((1 << 20) + 1))
    with pytest.raises(ReleaseError, match="too large"):
        ReleaseSource(str(rel), keys=keys).manifest()


def test_trusted_keys_built_in_plus_install_file(tmp_path):
    system = System(tmp_path)
    assert trusted_keys(system) == [TEST_PUBKEY]  # conftest: the "built-in" key
    _, dev = signing.generate()
    system.write(paths.RELEASE_KEYS, dev + "\n")
    assert trusted_keys(system) == [TEST_PUBKEY, dev]


def test_sshd_dropin_rules():
    text = sshd_dropin()
    assert "PasswordAuthentication no" in text.split("Match")[0]
    admin = text.split("Match User admin")[1]
    assert "192.168.0.0/16" in admin and "PasswordAuthentication yes" in admin
    ro = text.split("Match User support-ro\n")[1].split("Match")[0]
    assert f"ForceCommand {paths.boxctl_bin()} --ssh-restricted" in ro
    assert "AllowTcpForwarding no" in ro
    assert "AuthorizedKeysFile /etc/ssh/remote-deploy/%u.keys" in text


def test_grant_revoke(tmp_path):
    runner = FakeRunner()
    system = System(tmp_path, runner)
    access = Access(system, Linux(system))
    with pytest.raises(CommandError, match="No operator key"):
        access.grant([])
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD op"
    access.grant([key])
    assert access.granted()
    assert system.read(paths.SSH_KEYS_DIR / "support-ro.keys") == key + "\n"
    # Regression: never a key line with options or a smuggled second line.
    for bad in (f'command="sh" {key}', f"{key}\nssh-ed25519 AAAAevil x", f"{key}\n"):
        with pytest.raises(CommandError, match="Not an SSH public key"):
            access.grant([bad])
    assert system.read(paths.SSH_KEYS_DIR / "support-ro.keys") == key + "\n"
    access.revoke()
    assert not access.granted()
    assert runner.ran("pkill", "--uid", "support")  # open sessions end too
    with pytest.raises(CommandError, match="at least 10"):
        access.set_admin_password("short")
    access.set_admin_password("long-enough-pw")
    assert runner.input_of("chpasswd") == "admin:long-enough-pw\n"


def _j(t: int, msg: str, pid: int = 100, ident: str = "sshd", **trusted: str) -> str:
    """A journal entry; journald's own fields default to the real sshd / sudo."""
    real = {"_UID": "0", "_COMM": ident, "_EXE": f"/usr/sbin/{ident}" if ident == "sshd"
            else "/usr/bin/sudo"}  # fmt: skip
    return json.dumps({"__REALTIME_TIMESTAMP": str(t * 1_000_000), "MESSAGE": msg,
                       "_PID": str(pid), "SYSLOG_IDENTIFIER": ident} | real | trusted)  # fmt: skip


def test_parse_sessions():
    t0 = 1_765_000_000
    lines = [
        _j(t0, "Accepted publickey for support from 100.64.0.2 port 51234 ssh2: ED25519 SHA256:x"),
        _j(
            t0 + 5,
            "support : TTY=pts/0 ; PWD=/home/support ; USER=root ; "
            "COMMAND=/usr/bin/systemctl restart boxd",
            pid=200,
            ident="sudo",
        ),
        _j(t0 + 60, "pam_unix(sshd:session): session closed for user support"),
        _j(t0 + 100, "Accepted password for admin from 192.168.1.5 port 1 ssh2", pid=300),
        _j(t0 + 200, "Accepted publickey for support-ro from 100.64.0.2 port 2 ssh2", pid=400),
        "not json",
        _j(t0 + 300, "support : COMMAND=/usr/bin/true", pid=500, ident="sudo"),  # outside
    ]
    sessions = parse_sessions(lines)
    assert [s.user for s in sessions] == ["support-ro", "support"]  # newest first; no admin
    ro, sup = sessions
    assert ro.ended_at is None and ro.from_ip == "100.64.0.2"
    assert sup.duration_s == 60 and sup.started_at == datetime.fromtimestamp(t0, UTC)
    assert sup.commands == ["/usr/bin/systemctl restart boxd"]


def test_parse_sessions_ignores_forged_and_odd_entries():
    t0 = 1_765_000_000
    forged = dict(_UID="1001", _COMM="logger", _EXE="/usr/bin/logger")  # logger -t sshd
    lines = [
        _j(t0, "Accepted publickey for support from 6.6.6.6 port 1 ssh2", **forged),
        _j(t0 + 1, "support : COMMAND=/bin/fake", ident="sudo", **forged),
        _j(t0 + 2, "Accepted publickey for "),  # was an IndexError
        _j(t0 + 3, "Accepted publickey for support"),  # no "from": no IP, still a session
        json.dumps({"__REALTIME_TIMESTAMP": "soon", "MESSAGE": "x"}),
        json.dumps(["not", "an", "object"]),
    ]
    sessions = parse_sessions(lines)
    assert [(s.user, s.from_ip) for s in sessions] == [("support", "")]
    assert sessions[0].commands == []


def test_sshd_dropin_restored_when_sshd_rejects_it(tmp_path):
    runner = FakeRunner()
    runner.on("sshd", rc=255, err="bad config")
    system = System(tmp_path, runner)
    access = Access(system, Linux(system))
    with pytest.raises(CommandError):
        access.setup_accounts()
    assert not system.exists(paths.SSHD_DROPIN)  # none before: none after
    system.write(paths.SSHD_DROPIN, "# known good\n")
    with pytest.raises(CommandError):
        access.setup_accounts()
    assert system.read(paths.SSHD_DROPIN) == "# known good\n"


def test_password_with_control_characters_is_refused(tmp_path):
    runner = FakeRunner()
    system = System(tmp_path, runner)
    access = Access(system, Linux(system))
    for bad in ("Xx123456789\nroot:Owned12345", "Xx123456789\r", "Xx1234567\x0089"):
        with pytest.raises(CommandError, match="control characters"):
            access.set_admin_password(bad)
    assert not runner.ran("chpasswd")


def test_manifest_names_must_be_plain(tmp_path):
    rel = make_release(tmp_path / "rel")
    m = json.loads((rel / "manifest.json").read_text())
    good = m["components"]["boxd"]["linux-arm64"]
    hw = HardwareProfile(os="linux", arch="arm64", accelerator="cpu")
    system = System(tmp_path / "root")
    src = ReleaseSource(str(rel), keys=[TEST_PUBKEY])
    archive = src.download(src.artifact("boxd", hw), tmp_path / "dl")
    for version in ("../../../etc", "1.0/../../x", ".hidden", ""):
        with pytest.raises(ReleaseError, match="invalid boxd version"):
            install_component(system, "boxd", archive, version)
    m["components"]["boxd"]["linux-arm64"] = good | {"url": "sub/.."}
    write_manifest(rel, m)
    src = ReleaseSource(str(rel), keys=[TEST_PUBKEY])
    with pytest.raises(ReleaseError, match="invalid file name"):
        src.download(src.artifact("boxd", hw), tmp_path / "dl2")
