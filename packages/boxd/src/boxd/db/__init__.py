"""SQLite access for boxd. ``migrate()`` brings a database file to the latest schema."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
TRACES_MIGRATIONS_DIR = Path(__file__).parent / "traces_migrations"


def _sqlite_pragmas(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def alembic_config(db_path: Path, migrations: Path = MIGRATIONS_DIR) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def migrate(db_path: Path, migrations: Path = MIGRATIONS_DIR) -> None:
    """Create or upgrade a database to the latest schema (blocking; run at startup).
    ``migrations``: MIGRATIONS_DIR for box.db, TRACES_MIGRATIONS_DIR for traces.db."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(db_path, migrations), "head")


class Database:
    def __init__(self, db_path: Path):
        self.path = db_path
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        event.listen(self.engine.sync_engine, "connect", _sqlite_pragmas)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

    async def dispose(self) -> None:
        await self.engine.dispose()


__all__ = ["MIGRATIONS_DIR", "TRACES_MIGRATIONS_DIR", "AsyncSession", "Database", "migrate"]
