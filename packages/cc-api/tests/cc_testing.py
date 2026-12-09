"""Test helpers shared by the cc-api tests (on pytest's pythonpath)."""

from remote_deploy_shared.hardware import HardwareProfile

GiB = 1024**3
SPARK_HW = HardwareProfile(
    os="linux",
    arch="arm64",
    accelerator="cuda",
    unified_memory=True,
    ram_bytes=128 * GiB,
    gpu_names=["NVIDIA GB10"],
    disk_total_bytes=4000 * GiB,
    disk_free_bytes=3500 * GiB,
)
MAC_HW = HardwareProfile(
    os="darwin", arch="arm64", accelerator="metal", unified_memory=True, ram_bytes=32 * GiB
)
OP_EMAIL, OP_PASSWORD = "op@cc.test", "operator-pass-1"


def wizard_body(**overrides) -> dict:
    body = {
        "new_client_name": "Acme Dental",
        "name": "acme-dental",
        "machine_type": "dgx_spark",
        "admin_email": "Owner@Acme.test",
        "models": {
            "preload": ["qwen2.5:32b", "nomic-embed-text"],
            "defaults": {"chat": "qwen2.5:32b", "embed": "nomic-embed-text"},
        },
        "wifi_ssid": "AcmeWiFi",
        "wifi_password": "hunter22",
        "settings": {"metrics_enabled": True, "model_policy": "any_installed"},
        "flags": {"training_data": False},
    }
    return body | overrides
