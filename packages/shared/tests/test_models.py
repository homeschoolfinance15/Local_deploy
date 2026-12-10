import pytest
from pydantic import ValidationError

from remote_deploy_shared import HardwareProfile, ReleaseManifest

SHA = "a" * 64


def test_platform_keys():
    hw = HardwareProfile(os="linux", arch="arm64", accelerator="cuda")
    assert hw.platform_key == "linux-arm64"
    assert hw.engine_platform_key == "linux-arm64-cuda"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"accelerator": "cuda", "vram_bytes": 24, "ram_bytes": 64}, 24),
        ({"accelerator": "cpu", "vram_bytes": 0, "ram_bytes": 64}, 64),
        ({"accelerator": "cuda", "unified_memory": True, "ram_bytes": 128}, 128),
    ],
)
def test_model_memory(kwargs, expected):
    hw = HardwareProfile(os="linux", arch="amd64", **kwargs)
    assert hw.model_memory_bytes == expected


def test_manifest_lookup_and_sha_validation():
    m = ReleaseManifest(
        release="1.0.0",
        catalog="v1",
        components={"boxd": {"linux-arm64": {"version": "1.0.0", "url": "u", "sha256": SHA}}},
    )
    assert m.artifact("boxd", "linux-arm64").version == "1.0.0"
    assert m.artifact("boxd", "darwin-arm64") is None
    with pytest.raises(ValidationError):
        ReleaseManifest(
            release="1",
            catalog="v1",
            components={"boxd": {"x": {"version": "1", "url": "u", "sha256": "nope"}}},
        )


# ── catalog & fit ────────────────────────────────────────────────────────────
from remote_deploy_shared import Catalog, CatalogEntry, Fit, fit, is_valid_model_ref  # noqa: E402

GiB = 1024**3


def _entry(ref="m:7b", size="5GB", mem="6GB", category="chat") -> CatalogEntry:
    return CatalogEntry(
        ref=ref, name=ref, category=category, summary="", size_bytes=size, min_memory_bytes=mem
    )


def test_catalog_sizes_parse_human_units():
    e = _entry(size="4.7GB", mem="2GiB")
    assert e.size_bytes == 4_700_000_000
    assert e.min_memory_bytes == 2 * GiB


@pytest.mark.parametrize(
    ("hw", "mem", "expected"),
    [
        # CPU box, 16 GiB RAM: budget = 13 GiB (3 GiB reserved for the system)
        ({"accelerator": "cpu", "ram_bytes": 16 * GiB}, "6GiB", Fit.fits),
        ({"accelerator": "cpu", "ram_bytes": 16 * GiB}, "11GiB", Fit.tight),
        ({"accelerator": "cpu", "ram_bytes": 16 * GiB}, "14GiB", Fit.wont_fit),
        # 24 GiB GPU on a 64 GiB machine: VRAM decides
        (
            {"accelerator": "cuda", "vram_bytes": 24 * GiB, "ram_bytes": 64 * GiB},
            "30GiB",
            Fit.wont_fit,
        ),
        ({"accelerator": "cuda", "vram_bytes": 24 * GiB, "ram_bytes": 64 * GiB}, "12GiB", Fit.fits),
        # DGX Spark: 128 GiB unified
        ({"accelerator": "cuda", "unified_memory": True, "ram_bytes": 128 * GiB}, "48GB", Fit.fits),
    ],
)
def test_fit_memory(hw, mem, expected):
    profile = HardwareProfile(os="linux", arch="amd64", **hw)
    assert fit(_entry(mem=mem), profile).fit == expected


def test_fit_disk_only_matters_before_install():
    hw = HardwareProfile(
        os="linux", arch="amd64", accelerator="cpu", ram_bytes=64 * GiB, disk_free_bytes=GiB
    )
    result = fit(_entry(size="5GB"), hw)
    assert result.fit == Fit.wont_fit and "disk" in result.reason
    assert fit(_entry(size="5GB"), hw, installed=True).fit == Fit.fits


def test_catalog_lookup_and_suggested_default():
    catalog = Catalog(
        version="t",
        entries=[_entry("big:70b", mem="48GB"), _entry("mid:14b", mem="11GiB"), _entry("small")],
        defaults={"chat": ["big:70b", "mid:14b", "small"]},
    )
    assert catalog.entry("small:latest").ref == "small"
    assert catalog.entry("nope") is None
    hw = HardwareProfile(os="linux", arch="amd64", accelerator="cpu", ram_bytes=16 * GiB)
    assert catalog.suggested_default("chat", hw).ref == "small", "prefers fits over tight"
    tiny = hw.model_copy(update={"ram_bytes": 15 * GiB})
    assert catalog.suggested_default("embed", tiny) is None


def test_catalog_rejects_duplicates_and_stray_defaults():
    with pytest.raises(ValidationError, match="twice"):
        Catalog(version="t", entries=[_entry("small"), _entry("small:latest")])
    with pytest.raises(ValidationError, match="not a chat model"):
        Catalog(version="t", entries=[_entry("small")], defaults={"chat": ["other"]})
    with pytest.raises(ValidationError, match="not a embed model"):
        Catalog(version="t", entries=[_entry("small")], defaults={"embed": ["small"]})
    with pytest.raises(ValidationError):
        Catalog(version="t", entries=[_entry(f"m{i}") for i in range(301)])


def test_model_refs():
    assert is_valid_model_ref("qwen2.5:7b")
    assert is_valid_model_ref("hf.co/bartowski/Llama-3.2-1B-Instruct-GGUF:Q4_K_M")
    for bad in ("http://x/y", "a b", "../x", "hf.co/a/b/c", "", "x" * 201):
        assert not is_valid_model_ref(bad), bad
