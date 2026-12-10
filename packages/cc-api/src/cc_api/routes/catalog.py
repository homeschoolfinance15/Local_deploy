"""Catalog page (SPEC §14.1): add, edit, publish and remove models; pick the suggested
defaults. Boxes pick up published changes on their next config check."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api import catalog as cc_catalog
from cc_api.catalog import CatalogError
from cc_api.db.tables import Box, CatalogEntryRow
from cc_api.deps import current_operator, db_session
from remote_deploy_shared.catalog import CatalogEntry, Category

router = APIRouter(dependencies=[Depends(current_operator)])


class EntryIn(BaseModel):
    entry: CatalogEntry
    published: bool = False


class DefaultsIn(BaseModel):
    defaults: dict[Category, list[str]]


def _row_json(row: CatalogEntryRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "published": row.published,
        "updated_at": row.updated_at,
        "entry": row.entry,
    }


@router.get("/catalog")
async def get_catalog(session: AsyncSession = Depends(db_session)) -> dict[str, Any]:
    version = await cc_catalog.version(session)
    boxes = list(await session.scalars(select(Box).where(Box.status == "ready")))
    return {
        "version": version,
        "entries": [_row_json(r) for r in await cc_catalog.entries(session)],
        "defaults": await cc_catalog.defaults(session),
        # Ready boxes that report this catalog version (they fetch it on their next check).
        "boxes": {
            "total": len(boxes),
            "current": sum(1 for b in boxes if (b.versions or {}).get("catalog") == version),
        },
    }


async def _row(session: AsyncSession, entry_id: int) -> CatalogEntryRow:
    row = await session.get(CatalogEntryRow, entry_id)
    if row is None:
        raise HTTPException(404, "No such catalog entry.")
    return row


@router.post("/catalog", status_code=201)
async def add_entry(body: EntryIn, session: AsyncSession = Depends(db_session)) -> dict:
    try:
        row = await cc_catalog.save_entry(session, body.entry, body.published)
    except CatalogError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return _row_json(row)


@router.put("/catalog/defaults")
async def set_defaults(body: DefaultsIn, session: AsyncSession = Depends(db_session)) -> dict:
    try:
        await cc_catalog.set_defaults(session, body.defaults)
    except CatalogError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return {"defaults": await cc_catalog.defaults(session)}


@router.put("/catalog/{entry_id}")
async def edit_entry(
    entry_id: int, body: EntryIn, session: AsyncSession = Depends(db_session)
) -> dict:
    row = await _row(session, entry_id)
    try:
        await cc_catalog.save_entry(session, body.entry, body.published, row)
    except CatalogError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return _row_json(row)


@router.delete("/catalog/{entry_id}")
async def delete_entry(entry_id: int, session: AsyncSession = Depends(db_session)) -> dict:
    row = await _row(session, entry_id)
    try:
        await cc_catalog.delete_entry(session, row)
    except CatalogError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return {"ok": True}
