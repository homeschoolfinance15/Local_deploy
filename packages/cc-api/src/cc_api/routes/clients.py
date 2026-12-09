"""Clients (SPEC §14.1): records, their boxes, notes, feature flags."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api.db.tables import Box, Client
from cc_api.deps import current_operator, db_session
from remote_deploy_shared.device import Flags
from remote_deploy_shared.machines import slugify

router = APIRouter(prefix="/clients", dependencies=[Depends(current_operator)])


async def create_client(session: AsyncSession, name: str, **fields) -> Client:
    name = name.strip()
    if not name:
        raise HTTPException(400, "Enter the client's name.")
    if await session.scalar(select(Client.id).where(func.lower(Client.name) == name.lower())):
        raise HTTPException(409, f"A client named {name} already exists.")
    base = slugify(name) or "client"
    slug, n = base, 2
    while await session.scalar(select(Client.id).where(Client.slug == slug)):
        slug, n = f"{base[:60]}-{n}", n + 1
    client = Client(name=name, slug=slug, **fields)
    session.add(client)
    await session.flush()
    return client


def client_json(c: Client, box_count: int | None = None) -> dict:
    out = {
        "id": c.id,
        "name": c.name,
        "slug": c.slug,
        "contact_name": c.contact_name,
        "contact_email": c.contact_email,
        "notes": c.notes,
        "flags": c.flags,
        "created_at": c.created_at.isoformat(),
    }
    if box_count is not None:
        out["box_count"] = box_count
    return out


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    contact_name: str = Field(default="", max_length=200)
    contact_email: str = Field(default="", max_length=254)
    notes: str = ""
    flags: Flags = Field(default_factory=dict)


@router.get("")
async def list_clients(session: AsyncSession = Depends(db_session)) -> list[dict]:
    counts = dict(
        (await session.execute(select(Box.client_id, func.count()).group_by(Box.client_id))).all()
    )
    clients = await session.scalars(select(Client).order_by(Client.name))
    return [client_json(c, counts.get(c.id, 0)) for c in clients]


@router.post("", status_code=201)
async def add_client(body: ClientIn, session: AsyncSession = Depends(db_session)) -> dict:
    client = await create_client(
        session,
        body.name,
        contact_name=body.contact_name,
        contact_email=body.contact_email,
        notes=body.notes,
        flags=body.flags,
    )
    await session.commit()
    return client_json(client, 0)


async def _get(session: AsyncSession, client_id: int) -> Client:
    client = await session.get(Client, client_id)
    if client is None:
        raise HTTPException(404, "No such client.")
    return client


@router.get("/{client_id}")
async def get_client(client_id: int, session: AsyncSession = Depends(db_session)) -> dict:
    client = await _get(session, client_id)
    count = await session.scalar(select(func.count()).where(Box.client_id == client.id))
    return client_json(client, count or 0)


@router.put("/{client_id}")
async def update_client(
    client_id: int, body: ClientIn, session: AsyncSession = Depends(db_session)
) -> dict:
    client = await _get(session, client_id)
    name = body.name.strip()
    clash = await session.scalar(
        select(Client.id).where(func.lower(Client.name) == name.lower(), Client.id != client.id)
    )
    if clash:
        raise HTTPException(409, f"A client named {name} already exists.")
    client.name = name
    client.contact_name = body.contact_name
    client.contact_email = body.contact_email
    client.notes = body.notes
    client.flags = body.flags
    await session.commit()
    return client_json(client)


@router.delete("/{client_id}")
async def delete_client(client_id: int, session: AsyncSession = Depends(db_session)) -> dict:
    client = await _get(session, client_id)
    if await session.scalar(select(func.count()).where(Box.client_id == client.id)):
        raise HTTPException(400, "Remove or reassign this client's boxes first.")
    await session.delete(client)
    await session.commit()
    return {"deleted": client.name}
