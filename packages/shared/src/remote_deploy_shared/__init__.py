"""The contract between a box and the Command Center.

Changing a model here is a protocol change: bump PROTOCOL_VERSION (``device.py``) when a
change is not backwards compatible (removed/renamed fields, changed meaning).
"""

from remote_deploy_shared.catalog import (
    CATEGORY_ALIASES,
    CATEGORY_CAPABILITY,
    Catalog,
    CatalogEntry,
    Category,
    Fit,
    FitResult,
    fit,
    is_valid_model_ref,
    seed_catalog,
)
from remote_deploy_shared.device import PROTOCOL_VERSION
from remote_deploy_shared.hardware import Accelerator, Arch, HardwareProfile, OSName
from remote_deploy_shared.machines import MachineType, is_valid_box_name
from remote_deploy_shared.release import ComponentArtifact, ReleaseManifest

__all__ = [
    "CATEGORY_ALIASES",
    "CATEGORY_CAPABILITY",
    "PROTOCOL_VERSION",
    "Accelerator",
    "Arch",
    "Catalog",
    "CatalogEntry",
    "Category",
    "ComponentArtifact",
    "Fit",
    "FitResult",
    "HardwareProfile",
    "MachineType",
    "OSName",
    "ReleaseManifest",
    "fit",
    "is_valid_box_name",
    "is_valid_model_ref",
    "seed_catalog",
]
