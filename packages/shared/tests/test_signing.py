import base64

import pytest
from pydantic import ValidationError

from remote_deploy_shared import signing
from remote_deploy_shared.release import ReleaseManifest, is_release_version, newer, release_key


def test_sign_and_verify_round_trip():
    private, public = signing.generate()
    data = b'{"release": "1.0.0"}\n'
    sig = signing.sign(data, private)
    assert sig.endswith("\n") and len(base64.b64decode(sig)) == 64
    assert signing.verify(data, sig, [public]) == signing.key_id(public)
    assert signing.public_key(private) == public


def test_verify_refuses_changed_data_and_unknown_keys():
    private, public = signing.generate()
    _, other = signing.generate()
    sig = signing.sign(b"manifest", private)
    with pytest.raises(signing.SignatureError, match="doesn't match"):
        signing.verify(b"manifest!", sig, [public])
    with pytest.raises(signing.SignatureError, match="doesn't match"):
        signing.verify(b"manifest", sig, [other])
    # Any one trusted key is enough (key rotation: old and new both listed).
    assert signing.verify(b"manifest", sig, [other, public]) == signing.key_id(public)


def test_verify_fails_closed_without_keys_or_with_garbage():
    private, public = signing.generate()
    sig = signing.sign(b"x", private)
    with pytest.raises(signing.SignatureError, match="no release public key"):
        signing.verify(b"x", sig, [])
    with pytest.raises(signing.SignatureError, match="no release public key"):
        signing.verify(b"x", sig, ["", "  "])
    with pytest.raises(signing.SignatureError, match="base64"):
        signing.verify(b"x", "not base64!!", [public])
    with pytest.raises(signing.SignatureError, match="64 bytes"):
        signing.verify(b"x", base64.b64encode(b"short").decode(), [public])
    with pytest.raises(signing.SignatureError, match="too large"):
        signing.verify(b"x", "A" * 1000, [public])
    with pytest.raises(signing.SignatureError, match="public key"):
        signing.verify(b"x", sig, ["AAAA"])


def test_public_pem_is_spki():
    _, public = signing.generate()
    pem = signing.public_pem(public)
    assert pem.startswith("-----BEGIN PUBLIC KEY-----\n")
    der = base64.b64decode("".join(pem.splitlines()[1:-1]))
    assert der[:12].hex() == "302a300506032b6570032100" and der[12:] == base64.b64decode(public)


def test_built_in_release_keys_are_valid():
    for k in signing.RELEASE_PUBLIC_KEYS:
        signing.check_public_key(k)


def test_release_versions_order_like_semver():
    assert is_release_version("1.6.0") and is_release_version("1.7.0-rc.1")
    for bad in ("1.6", "v1.6.0", "01.2.3", "1.2.3/..", "1.2.3-", "1.2.3+build"):
        assert not is_release_version(bad)
    ordered = ["0.9.9", "1.0.0-rc.1", "1.0.0-rc.2", "1.0.0-rc.10", "1.0.0", "1.2.0", "1.10.0"]
    assert sorted(reversed(ordered), key=release_key) == ordered
    assert newer("1.0.0", None) and newer("1.0.0", "garbage") and not newer("1.0.0", "1.0.0")


def test_manifest_requires_a_release_version():
    base = {"components": {}, "catalog": "seed-1"}
    assert ReleaseManifest.model_validate({**base, "release": "1.0.0"}).release == "1.0.0"
    with pytest.raises(ValidationError):
        ReleaseManifest.model_validate({**base, "release": "../x"})
