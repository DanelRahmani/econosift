"""SQLAlchemy engine, session factory, and init_db for EconoSift."""
from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import sqlite3

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, DeclarativeBase

# Resolve the data dir from config (single source of truth): ECONOSIFT_DATA_DIR
# (or legacy AXIOM_DATA_DIR) if set, otherwise the OS app-data dir. Do NOT
# default to a CWD-relative "./data" — in the packaged desktop app the backend's
# working directory is unpredictable, which would scatter the SQLite DB.
from .config import DATA_DIR

# One database for everything (Phase 66). It replaces axiomfinance.db and
# screener_cache.db. Only saved transactions are copied over (_import_old_transactions);
# everything else is downloaded again.
_DEFAULT_DB_URL = f"sqlite:///{DATA_DIR.as_posix()}/econosift.db"
DATABASE_URL = os.getenv("DATABASE_URL", _DEFAULT_DB_URL)

# File path of the SQLite database, for code that opens it with sqlite3 directly.
DB_PATH: pathlib.Path | None = None

# Ensure the data directory exists for SQLite paths
if DATABASE_URL.startswith("sqlite") and DATABASE_URL != "sqlite:///:memory:":
    db_path = DATABASE_URL.replace("sqlite:///", "")
    DB_PATH = pathlib.Path(db_path)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger(__name__)

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {},
    echo=False,
)

# Enable WAL mode for SQLite — better concurrent read performance
if "sqlite" in DATABASE_URL:
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        # Reads of 500 tickers x years of daily bars stay in memory.
        cursor.execute("PRAGMA mmap_size=268435456")
        cursor.execute("PRAGMA cache_size=-65536")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    """FastAPI dependency that yields a DB session and closes it afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """Create all tables if they don't exist. Idempotent (CREATE TABLE IF NOT EXISTS)."""
    from . import db_models  # noqa: F401 — side-effect: registers ORM models
    from sqlalchemy import inspect
    new_database = not inspect(engine).has_table("portfolio_transaction")
    Base.metadata.create_all(bind=engine)
    _add_missing_columns()
    if new_database:
        _import_old_transactions()
    from . import store
    store.init_schema()


def _import_old_transactions() -> None:
    """Copy transactions saved by a version before econosift.db, once: when the new database is created."""
    old = DB_PATH.with_name("axiomfinance.db") if DB_PATH else None
    if old is None or not old.exists():
        return
    columns = "id, ticker, date, type, quantity, price, fees, created_at"
    try:
        with contextlib.closing(sqlite3.connect(old)) as src:
            rows = src.execute(f"SELECT {columns} FROM portfolio_transaction").fetchall()
        with contextlib.closing(sqlite3.connect(DB_PATH)) as dst, dst:
            dst.executemany(f"INSERT OR IGNORE INTO portfolio_transaction ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        logger.info("imported %d saved transactions from %s", len(rows), old.name)
    except sqlite3.Error as exc:  # a damaged old file must not stop the app from starting
        logger.warning("could not import transactions from %s: %s", old.name, exc)


# Columns added to existing tables after release; create_all only creates missing tables.
_ADDED_COLUMNS = {"ai_summary": {"grounding": "TEXT"}}


def _add_missing_columns() -> None:
    """Idempotently ALTER TABLE ... ADD COLUMN for columns newer than the user's database."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, cols in _ADDED_COLUMNS.items():
            if not insp.has_table(table):
                continue
            have = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in cols.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
