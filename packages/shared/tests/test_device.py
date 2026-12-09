from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from remote_deploy_shared import seed_catalog
from remote_deploy_shared.catalog import Category, Fit, fit
from remote_deploy_shared.client import DeviceAPIError, DeviceClient, DeviceRevoked
from remote_deploy_shared.device import (
    BoxConfig,
    CheckinResponse,
    DeviceConfig,
    EnrollRequest,
    Heartbeat,
    InstallProgress,
    ModelPlan,
    is_ssh_public_key,
)
from remote_deploy_shared.hardware import HardwareProfile
from remote_deploy_shared.machines import (
    MachineType,
    guess_machine_type,
    hardware_mismatch,
    is_valid_box_name,
    reference_profile,
    slugify,
)

SPARK = HardwareProfile(
    os="linux", arch="arm64", accelerator="cuda", unified_memory=True, ram_bytes=128 * 1024**3
)
MAC = HardwareProfile(os="darwin", arch="arm64", accelerator="metal", unified_memory=True)
PC = HardwareProfile(os="linux", arch="amd64", accelerator="cuda", vram_bytes=24 * 1024**3)


@pytest.mark.parametrize(
    ("machine", "hw", "ok"),
    [
        (MachineType.dgx_spark, SPARK, True),
        (MachineType.dgx_spark, PC, False),
        (MachineType.mac, MAC, True),
        (MachineType.mac, SPARK, False),
        (MachineType.custom_pc, PC, True),
        (MachineType.custom_pc, SPARK, True),  # any Linux machine can be a custom PC
        (MachineType.custom_pc, MAC, False),
    ],
)
def test_hardware_mismatch(machine, hw, ok):
    assert (hardware_mismatch(machine, hw) is None) is ok


def test_guess_machine_type():
    assert guess_machine_type(SPARK) == MachineType.dgx_spark
    assert guess_machine_type(MAC) == MachineType.mac
    assert guess_machine_type(PC) == MachineType.custom_pc


def test_reference_profiles_drive_fit():
    catalog = seed_catalog()
    big = catalog.entry("llama3.3:70b")
    spark = reference_profile(MachineType.dgx_spark)
    assert hardware_mismatch(MachineType.dgx_spark, spark) is None
    assert fit(big, spark).fit == Fit.fits
    small_mac = reference_profile(MachineType.mac, memory_gb=16)
    assert fit(big, small_mac).fit == Fit.wont_fit
    cpu_pc = reference_profile(MachineType.custom_pc, memory_gb=16, accelerator="cpu", vram_gb=8)
    assert cpu_pc.accelerator == "cpu" and cpu_pc.vram_bytes == 0
    gpu_pc = reference_profile(MachineType.custom_pc, memory_gb=64, vram_gb=24)
    assert gpu_pc.dedicated_gpu_memory
    assert catalog.suggested_default(Category.chat, gpu_pc) is not None


@pytest.mark.parametrize(
    ("name", "ok"),
    [("acme-dental", True), ("a", True), ("Acme", False), ("-x", False), ("a--b", False),
     ("x" * 63, True), ("x" * 64, False), ("a_b", False)],
)  # fmt: skip
def test_box_names(name, ok):
    assert is_valid_box_name(name) is ok


def test_slugify():
    assert slugify("Acme Dental, Inc.") == "acme-dental-inc"


def test_model_plan_defaults_must_be_preloaded():
    ModelPlan(preload=["qwen2.5:7b", "all-minilm"], defaults={"chat": "qwen2.5:7b"})
    with pytest.raises(ValidationError):
        ModelPlan(preload=["all-minilm"], defaults={"chat": "qwen2.5:7b"})
    with pytest.raises(ValidationError):
        ModelPlan(preload=["not a ref"])


def test_enroll_needs_exactly_one_credential():
    EnrollRequest(claim_code="ACME-1234-5678", hardware=PC)
    EnrollRequest(enrollment_key="k", hardware=PC)
    with pytest.raises(ValidationError):
        EnrollRequest(hardware=PC)
    with pytest.raises(ValidationError):
        EnrollRequest(claim_code="x", enrollment_key="y", hardware=PC)


def test_box_config_validates_name():
    with pytest.raises(ValidationError):
        BoxConfig(
            config_version=1, box_name="Bad Name", client_name="c", machine_type="mac",
            admin_email="a@b.c",
        )  # fmt: skip


async def test_client_sends_protocol_headers_and_maps_errors():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        if request.url.path == "/device/config":
            if request.headers.get("if-none-match") == '"v1"':
                return httpx.Response(304, headers={"ETag": '"v1"'})
            return httpx.Response(200, json=DeviceConfig().model_dump(), headers={"ETag": '"v1"'})
        if request.url.path == "/device/heartbeat":
            return httpx.Response(401, json={"detail": {"code": "revoked", "message": "gone"}})
        return httpx.Response(500, json={"detail": "boom"})

    async with DeviceClient("http://cc", "tok", transport=httpx.MockTransport(handler)) as c:
        config, etag = await c.get_config(box_version="0.1.0", metrics_enabled=False)
        assert config is not None and etag == '"v1"'
        assert seen["x-protocol-version"] == "1"
        assert seen["authorization"] == "Bearer tok"
        assert seen["x-box-metrics"] == "off"
        assert await c.get_config(etag) == (None, '"v1"')
        with pytest.raises(DeviceRevoked) as e:
            await c.heartbeat(Heartbeat(sent_at=datetime.now(UTC)))
        assert e.value.code == "revoked" and e.value.message == "gone"
        with pytest.raises(DeviceAPIError) as e:
            await c.progress(InstallProgress(step="x", status="ok"))
        assert e.value.status == 500 and e.value.message == "boom"


async def test_client_unreachable():
    def handler(request):
        raise httpx.ConnectError("refused")

    async with DeviceClient("http://cc", transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(DeviceAPIError) as e:
            await c.get_config()
        assert e.value.status == 0


def _config_handler(body: bytes, encoding: str | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"Content-Type": "application/json", "ETag": '"v1"'}
        if encoding:
            headers["Content-Encoding"] = encoding
        # stream=, not content=: httpx would decode a content= body up front.
        return httpx.Response(200, stream=httpx.ByteStream(body), headers=headers)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("encoding", [None, "gzip", "deflate"])
async def test_client_reads_compressed_and_plain_responses(encoding):
    import gzip
    import zlib

    raw = DeviceConfig(client_name="Acme").model_dump_json().encode()
    body = {None: raw, "gzip": gzip.compress(raw), "deflate": zlib.compress(raw)}[encoding]
    async with DeviceClient("http://cc", "t", transport=_config_handler(body, encoding)) as c:
        config, _ = await c.get_config()
    assert config is not None and config.client_name == "Acme"


@pytest.mark.parametrize("encoding", [None, "gzip"])
async def test_client_refuses_oversized_response(encoding):
    """A gzip bomb (or a plain huge body) is cut off at MAX_RESPONSE_BYTES decoded bytes,
    without inflating it all (M12)."""
    import gzip

    from remote_deploy_shared.client import MAX_RESPONSE_BYTES

    raw = b'{"client_name": "' + b"a" * (50 * MAX_RESPONSE_BYTES) + b'"}'
    body = gzip.compress(raw) if encoding else raw
    async with DeviceClient("http://cc", "t", transport=_config_handler(body, encoding)) as c:
        with pytest.raises(DeviceAPIError) as e:
            await c.get_config()
    assert e.value.status == 502 and e.value.code == "invalid_response"


@pytest.mark.parametrize(
    ("body", "encoding"),
    [
        (b"not json", None),
        (b'{"client_name": "' + b"a" * 300 + b'"}', None),  # over max_length
        (b'{"flags": {"x": "maybe"}}', None),
        (b"{}", "br"),  # an encoding the client didn't ask for
        (b"\x1f\x8b garbage", "gzip"),
    ],
)
async def test_client_wraps_invalid_responses(body, encoding):
    async with DeviceClient("http://cc", "t", transport=_config_handler(body, encoding)) as c:
        with pytest.raises(DeviceAPIError) as e:
            await c.get_config()
    assert e.value.status == 502 and e.value.code == "invalid_response"
    assert "invalid response from Command Center" in e.value.message


def test_config_size_limits():
    with pytest.raises(ValidationError):
        DeviceConfig(flags={f"f{i}": True for i in range(65)})
    with pytest.raises(ValidationError):
        DeviceConfig(flags={"x" * 65: True})
    with pytest.raises(ValidationError):
        BoxConfig(
            config_version=1, box_name="ok", client_name="c" * 201, machine_type="mac",
            admin_email="a@b.c",
        )  # fmt: skip


def test_device_reports_are_bounded():
    """Free text a box reports is truncated (never breaks the sender); lists are capped."""
    hb = Heartbeat(
        sent_at=datetime.now(UTC),
        engine_error="e" * 10_000,
        versions={"boxd": "1" * 100},
        gpus=[{"name": "g" * 1000, "error": "x" * 10_000}],
        loaded_models=[{"name": "m" * 1000}],
    )
    assert len(hb.engine_error or "") == 500 and len(hb.versions.boxd or "") == 40
    assert len(hb.gpus[0].name) == 200 and len(hb.gpus[0].error or "") == 500
    assert len(hb.loaded_models[0].name) == 200
    with pytest.raises(ValidationError):
        Heartbeat(sent_at=datetime.now(UTC), gpus=[{"name": "g"}] * 65)
    with pytest.raises(ValidationError):
        Heartbeat(sent_at=datetime.now(UTC), default_models={f"a{i}": "m" for i in range(33)})
    hw = HardwareProfile(
        os="linux", arch="amd64", accelerator="cpu", cpu_model="c" * 5000, gpu_names=["g" * 999]
    )
    assert len(hw.cpu_model) == 200 and len(hw.gpu_names[0]) == 200
    with pytest.raises(ValidationError):
        HardwareProfile(os="linux", arch="amd64", accelerator="cpu", gpu_names=["g"] * 65)
    assert len(InstallProgress(step="x", status="ok", message="m" * 5000).message) == 2000


def test_support_keys_are_single_key_lines():
    """Regression: the box writes these into sshd's key files for the support accounts. A
    hostile or broken CC must not add key options or a second key through them."""
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD op@x"
    assert CheckinResponse(support_keys=[key]).support_keys == [key]
    for bad in (
        f'command="/bin/sh" {key}',
        f"{key}\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD",
        f"{key}\n",
        f"{key}\r",
        "ssh-ed25519 short",
        "not a key",
    ):
        with pytest.raises(ValidationError):
            CheckinResponse(support_keys=[bad])
        assert not is_ssh_public_key(bad)
