"""The model catalog. The seed catalog lives in ``remote_deploy_shared`` (the Command
Center starts from the same file). Once enrolled, the box uses the CC's published catalog
(fetched by the sync service, kept in ``sync_state``)."""

from remote_deploy_shared.catalog import SEED_CATALOG, load_catalog, seed_catalog

__all__ = ["SEED_CATALOG", "load_catalog", "seed_catalog"]
