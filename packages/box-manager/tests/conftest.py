import pytest
from bm_testing import TEST_PUBKEY

from remote_deploy_shared import signing


@pytest.fixture(autouse=True)
def trust_test_release_key(monkeypatch):
    """Test releases are signed with bm_testing's key; trust it like a built-in one."""
    monkeypatch.setattr(signing, "RELEASE_PUBLIC_KEYS", (TEST_PUBKEY,))
