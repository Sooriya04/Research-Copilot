from contextlib import asynccontextmanager
from typing import AsyncGenerator
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from src.core.config import settings
from src.core.models import Base
from src.core.logger import logger

engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    future=True,
    connect_args={"timeout": 30.0} if "sqlite" in settings.database_url else {},
)

if "sqlite" in settings.database_url:
    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=30000;")
        cursor.close()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)

async def init_db() -> None:
    """Initialize database tables asynchronously and migrate missing columns if needed."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        def _migrate_columns(sync_conn):
            try:
                cursor = sync_conn.connection.cursor()
                cursor.execute("PRAGMA table_info(benchmarks)")
                cols = {row[1] for row in cursor.fetchall()}
                if cols and "rank" not in cols:
                    cursor.execute("ALTER TABLE benchmarks ADD COLUMN rank VARCHAR")
                if cols and "methodology" not in cols:
                    cursor.execute("ALTER TABLE benchmarks ADD COLUMN methodology TEXT")
                if cols and "methods_json" not in cols:
                    cursor.execute("ALTER TABLE benchmarks ADD COLUMN methods_json JSON")
                cursor.execute("PRAGMA table_info(paper_evidence)")
                pe_cols = {row[1] for row in cursor.fetchall()}
                if pe_cols and "reproduction_map_json" not in pe_cols:
                    cursor.execute("ALTER TABLE paper_evidence ADD COLUMN reproduction_map_json JSON")
                cursor.execute("PRAGMA table_info(workspace_memories)")
                wm_cols = {row[1] for row in cursor.fetchall()}
                if wm_cols and "provenance_source" not in wm_cols:
                    cursor.execute("ALTER TABLE workspace_memories ADD COLUMN provenance_source VARCHAR")
            except Exception as e:
                logger.debug("Column migration note: %s", e)
        await conn.run_sync(_migrate_columns)
    try:
        from src.core.system_settings import load_system_settings_into_config
        await load_system_settings_into_config()
    except Exception as e:
        logger.debug("System settings sync note: %s", e)
    logger.info("Database initialized successfully at %s", settings.database_url)

@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Context manager for acquiring an async database session."""
    session = AsyncSessionLocal()
    try:
        yield session
        await session.commit()
    except Exception as e:
        await session.rollback()
        logger.error("Database transaction rolled back: %s", e)
        raise
    finally:
        await session.close()

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI Dependency for database sessions."""
    async with get_db_session() as session:
        yield session
