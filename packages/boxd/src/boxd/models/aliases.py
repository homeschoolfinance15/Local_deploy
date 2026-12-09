"""Aliases and model policy: which model answers a request (SPEC §8.2-8.3)."""

from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.kv import get_setting, set_setting
from boxd.db.tables import Alias
from boxd.engines.base import Engine, EngineError, normalize_model_name

DEFAULT_ALIAS = "assistant"


class ModelPolicy(StrEnum):
    default_only = "default_only"  # only aliases are callable
    any_installed = "any_installed"  # apps may name any installed model


class ModelNotAllowed(Exception):
    def __init__(self, requested: str, reason: str):
        super().__init__(reason)
        self.requested = requested
        self.reason = reason


async def list_aliases(session: AsyncSession) -> list[Alias]:
    return list(await session.scalars(select(Alias).order_by(Alias.name)))


async def set_alias(
    session: AsyncSession, name: str, model: str, category: str = "chat"
) -> str | None:
    """Point ``name`` at ``model``. Returns the previous target (None if new)."""
    alias = await session.get(Alias, name)
    if alias is None:
        session.add(Alias(name=name, category=category, model=model))
        return None
    previous = alias.model
    alias.model = model
    alias.category = category
    return previous


async def get_policy(session: AsyncSession) -> ModelPolicy:
    return ModelPolicy(await get_setting(session, "model_policy"))


async def set_policy(session: AsyncSession, policy: ModelPolicy) -> None:
    await set_setting(session, "model_policy", policy.value)


async def resolve_model(session: AsyncSession, engine: Engine, requested: str) -> str:
    """Map the request's ``model`` field to the engine model that should answer it."""
    alias = await session.get(Alias, requested)
    if alias is not None:
        return alias.model

    policy = await get_policy(session)
    if policy == ModelPolicy.default_only:
        names = ", ".join(a.name for a in await list_aliases(session)) or "none configured"
        raise ModelNotAllowed(
            requested,
            f"Model '{requested}' is not available. This box only serves its default "
            f"models by alias ({names}).",
        )
    installed = {normalize_model_name(m.name) for m in await engine.list_installed()}
    if normalize_model_name(requested) not in installed:
        raise ModelNotAllowed(requested, f"Model '{requested}' is not installed on this box.")
    return requested


async def callable_models(session: AsyncSession, engine: Engine) -> list[str]:
    """Names an app may put in ``model``: aliases, plus installed models if policy allows."""
    names = [a.name for a in await list_aliases(session)]
    if await get_policy(session) == ModelPolicy.any_installed:
        names += [m.name for m in await engine.list_installed()]
    return names


class DefaultNotLoaded(Exception):
    """The alias was saved, but the engine could not load the new model right now."""

    def __init__(self, error: EngineError):
        super().__init__(error.message)
        self.error = error


async def set_default(
    session: AsyncSession, engine: Engine, alias: str, model: str, category: str = "chat"
) -> None:
    """Point an alias at a new model, then swap what is pinned in memory.

    Raises ModelNotAllowed / EngineError if nothing was changed, DefaultNotLoaded if the
    alias was saved but loading failed (boxd keeps retrying to load alias targets).
    """
    installed = {normalize_model_name(m.name) for m in await engine.list_installed()}
    if normalize_model_name(model) not in installed:
        raise ModelNotAllowed(model, f"Model '{model}' is not installed on this box.")
    previous = await set_alias(session, alias, model, category)
    await session.commit()
    still_used = any(a.model == previous for a in await list_aliases(session))
    try:
        if previous and previous != model and not still_used:
            await engine.unload(previous)
        await engine.load(model, pin=True)
    except EngineError as e:
        raise DefaultNotLoaded(e) from e


async def load_missing_defaults(session: AsyncSession, engine: Engine) -> dict[str, str | None]:
    """Load + pin every alias target that is not in memory (SPEC §8.3).

    Returns {model: None if loaded now, else the error} for the models it tried. Raises
    EngineError if the engine is unreachable.
    """
    running = {normalize_model_name(m.name) for m in await engine.running()}
    targets = {a.model for a in await list_aliases(session)}
    results: dict[str, str | None] = {}
    for model in sorted(targets):
        if normalize_model_name(model) in running:
            continue
        try:
            await engine.load(model, pin=True)
            results[model] = None
        except EngineError as e:
            results[model] = e.message
    return results
