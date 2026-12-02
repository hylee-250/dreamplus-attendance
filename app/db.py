from collections.abc import Iterator
from datetime import datetime

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import KST, settings

_is_sqlite = settings.database_url.startswith("sqlite")

engine = create_engine(
    settings.database_url,
    # Neon suspends idle computes, so stale pooled connections must be detected and recycled.
    pool_pre_ping=True,
    pool_recycle=300,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_session() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


def init_db() -> None:
    from . import models  # noqa: F401

    Base.metadata.create_all(engine)
    _add_missing_columns()


def _add_missing_columns() -> None:
    """create_all doesn't alter existing tables, so add columns introduced after the first deploy."""
    added = {
        "cell": ["started_on", "ended_on"],
        "member": ["started_on", "ended_on"],
    }
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in added.items():
            existing = {c["name"] for c in inspector.get_columns(table)}
            missing = [c for c in columns if c not in existing]
            for column in missing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} DATE"))
            if "ended_on" in missing:
                # Rows removed before end dates existed: treat them as ended on migration day.
                conn.execute(
                    text(f"UPDATE {table} SET ended_on = :today WHERE active = :inactive AND ended_on IS NULL"),
                    {"today": datetime.now(KST).date(), "inactive": False},
                )
