"""The operator's model catalog (SPEC §8.4, §14.1).

Entries live in ``catalog_entries``; the suggested defaults and the catalog version in
``cc_settings``. Only published entries reach boxes (``GET /device/catalog``) and the New
box wizard. Any change boxes would see bumps the version (``cc-<n>``); boxd notices the new
``catalog_version`` in its config and fetches the catalog. The table starts as a copy of the
seed catalog shipped with the code.
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api.db import utcnow
from cc_api.db.tables import CatalogEntryRow, CCSetting
from remote_deploy_shared.catalog import (
    MAX_ENTRIES,
    Catalog,
    CatalogEntry,
    Category,
    normalize_ref,
)

VERSION_KEY = "catalog_version"
DEFAULTS_KEY = "catalog_defaults"


class CatalogError(ValueError):
    pass


async def _get(session: AsyncSession, key: str):
    row = await session.get(CCSetting, key)
    return row.value if row else None


async def _put(session: AsyncSession, key: str, value) -> None:
    row = await session.get(CCSetting, key)
    if row is None:
        session.add(CCSetting(key=key, value=value))
    else:
        row.value = value


async def seed_if_empty(session: AsyncSession, seed: Catalog) -> bool:
    """First start (or first start after milestone 9): copy the seed catalog, published.
    Commits. Returns whether it seeded."""
    if await session.scalar(select(func.count()).select_from(CatalogEntryRow)):
        return False
    for i, e in enumerate(seed.entries):
        row = CatalogEntryRow(ref=normalize_ref(e.ref), entry=e.model_dump(mode="json"))
        row.published, row.position = True, i
        session.add(row)
    await _put(
        session,
        DEFAULTS_KEY,
        {c.value: [normalize_ref(r) for r in refs] for c, refs in seed.defaults.items()},
    )
    if await _get(session, VERSION_KEY) is None:
        await _put(session, VERSION_KEY, seed.version)
    await session.commit()
    return True


async def version(session: AsyncSession) -> str:
    return await _get(session, VERSION_KEY) or "none"


async def _bump(session: AsyncSession) -> None:
    current = await version(session)
    n = int(current[3:]) if current.startswith("cc-") and current[3:].isdigit() else 0
    await _put(session, VERSION_KEY, f"cc-{n + 1}")


async def entries(session: AsyncSession) -> list[CatalogEntryRow]:
    query = select(CatalogEntryRow).order_by(CatalogEntryRow.position, CatalogEntryRow.id)
    return list(await session.scalars(query))


async def defaults(session: AsyncSession) -> dict[str, list[str]]:
    return await _get(session, DEFAULTS_KEY) or {}


async def published(session: AsyncSession) -> Catalog:
    """What boxes and the wizard see."""
    live = [CatalogEntry.model_validate(r.entry) for r in await entries(session) if r.published]
    refs = {normalize_ref(e.ref): e.category for e in live}
    wanted = {
        Category(c): [r for r in rs if refs.get(r) == c]
        for c, rs in (await defaults(session)).items()
        if c in Category.__members__
    }
    return Catalog(version=await version(session), entries=live, defaults=wanted)


async def save_entry(
    session: AsyncSession,
    entry: CatalogEntry,
    published_: bool,
    row: CatalogEntryRow | None = None,
) -> CatalogEntryRow:
    """Add (``row`` None) or change an entry. Raises CatalogError. Flushes."""
    ref = normalize_ref(entry.ref)
    clash = await session.scalar(select(CatalogEntryRow).where(CatalogEntryRow.ref == ref))
    if clash is not None and clash is not row:
        raise CatalogError(f"{entry.ref} is already in the catalog.")
    in_defaults = row is not None and _is_default(await defaults(session), row.ref)
    if in_defaults and not published_:
        raise CatalogError("It's a suggested default: take it out of the defaults first.")
    if in_defaults and (ref != row.ref or entry.category != row.entry.get("category")):
        raise CatalogError("It's a suggested default: its model and category can't change.")
    visible = published_ or (row is not None and row.published)
    if row is None:
        count = await session.scalar(select(func.count()).select_from(CatalogEntryRow))
        if count >= MAX_ENTRIES:
            raise CatalogError(f"The catalog can hold at most {MAX_ENTRIES} models.")
        last = await session.scalar(select(func.max(CatalogEntryRow.position)))
        row = CatalogEntryRow(position=(last or 0) + 1)
        session.add(row)
    row.ref = ref
    row.entry = entry.model_dump(mode="json")
    row.published = published_
    row.updated_at = utcnow()
    if visible:
        await _bump(session)
    await session.flush()
    return row


def _is_default(current: dict[str, list[str]], ref: str) -> bool:
    return any(ref in refs for refs in current.values())


async def delete_entry(session: AsyncSession, row: CatalogEntryRow) -> None:
    if _is_default(await defaults(session), row.ref):
        raise CatalogError("It's a suggested default: take it out of the defaults first.")
    if row.published:
        await _bump(session)
    await session.delete(row)


async def set_defaults(session: AsyncSession, wanted: dict[Category, list[str]]) -> None:
    """Per category, published models of that category, best first; categories left out
    keep theirs. Raises CatalogError."""
    live = {r.ref: r.entry.get("category") for r in await entries(session) if r.published}
    out = dict(await defaults(session))
    for category, refs in wanted.items():
        clean: list[str] = []
        for ref in refs:
            ref = normalize_ref(ref)
            if live.get(ref) != category.value:
                raise CatalogError(f"{ref} isn't a published {category.value} model.")
            if ref not in clean:
                clean.append(ref)
        out[category.value] = clean
    await _put(session, DEFAULTS_KEY, out)
    await _bump(session)
