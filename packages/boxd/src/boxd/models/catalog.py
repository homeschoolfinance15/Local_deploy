"""The model catalog. The seed catalog lives in ``remote_deploy_shared`` (the Command
Center's New box wizard uses the same file); CC-synced catalog updates come later."""

from remote_deploy_shared.catalog import SEED_CATALOG, load_catalog, seed_catalog

__all__ = ["SEED_CATALOG", "load_catalog", "seed_catalog"]
