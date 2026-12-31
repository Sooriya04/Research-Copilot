import hashlib
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Dict, Optional
from sqlalchemy import event, or_, select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from src.core.config import settings
from src.core.models import Base, LibraryPaperModel, WorkspaceModel, WorkspacePaperModel, utcnow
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

def get_sqlite_db_path() -> str:
    """Resolve the filesystem SQLite path from settings.database_url."""
    url = settings.database_url or ""
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix):
            return url[len(prefix):] or "./data/research_copilot.db"
    return "./data/research_copilot.db"


@asynccontextmanager
async def open_sqlite(db_path: Optional[str] = None):
    """Open an aiosqlite connection with WAL-friendly timeout and busy_timeout."""
    import aiosqlite
    path = db_path or get_sqlite_db_path()
    async with aiosqlite.connect(path, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        yield db


def migrate_sqlite_columns(sync_conn):
    """Idempotently add missing columns to existing SQLite tables."""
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
        cursor.execute("PRAGMA table_info(chat_messages)")
        cm_cols = {row[1] for row in cursor.fetchall()}
        if cm_cols and "feedback" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN feedback SMALLINT")
        if cm_cols and "feedback_comment" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN feedback_comment TEXT")
        if cm_cols and "provider" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN provider VARCHAR")
        if cm_cols and "model" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN model VARCHAR")
        if cm_cols and "prompt_tokens" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN prompt_tokens INTEGER")
        if cm_cols and "completion_tokens" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN completion_tokens INTEGER")
        if cm_cols and "latency_ms" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN latency_ms INTEGER")
        if cm_cols and "first_token_ms" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN first_token_ms INTEGER")
        if cm_cols and "usage_estimated" not in cm_cols:
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN usage_estimated BOOLEAN")
        cursor.execute("PRAGMA table_info(chat_threads)")
        ct_cols = {row[1] for row in cursor.fetchall()}
        if ct_cols and "system_prompt" not in ct_cols:
            cursor.execute("ALTER TABLE chat_threads ADD COLUMN system_prompt TEXT")
        cursor.execute("PRAGMA table_info(chunks)")
        ch_cols = {row[1] for row in cursor.fetchall()}
        if ch_cols and "embedding_model" not in ch_cols:
            cursor.execute("ALTER TABLE chunks ADD COLUMN embedding_model VARCHAR")
        if ch_cols and "embedding_dim" not in ch_cols:
            cursor.execute("ALTER TABLE chunks ADD COLUMN embedding_dim INTEGER")
        if ch_cols and "embedding_blob" not in ch_cols:
            cursor.execute("ALTER TABLE chunks ADD COLUMN embedding_blob BLOB")
        cursor.execute("PRAGMA table_info(papers)")
        p_cols = {row[1] for row in cursor.fetchall()}
        if p_cols and "embedding_state" not in p_cols:
            cursor.execute("ALTER TABLE papers ADD COLUMN embedding_state VARCHAR")
        if p_cols and "embedding_model" not in p_cols:
            cursor.execute("ALTER TABLE papers ADD COLUMN embedding_model VARCHAR")
        if p_cols and "embedding_updated_at" not in p_cols:
            cursor.execute("ALTER TABLE papers ADD COLUMN embedding_updated_at DATETIME")

        # Tag any pre-migration vectors as legacy-unverified (never trusted for vector scoring)
        if ch_cols:
            cursor.execute(
                "SELECT id, embedding_json FROM chunks WHERE embedding_json IS NOT NULL AND embedding_model IS NULL"
            )
            legacy_rows = cursor.fetchall()
            if legacy_rows:
                import json as _json
                updates = []
                for cid, raw_emb in legacy_rows:
                    dim_val = None
                    try:
                        parsed = _json.loads(raw_emb) if isinstance(raw_emb, str) else raw_emb
                        if isinstance(parsed, list):
                            dim_val = len(parsed)
                    except Exception:
                        dim_val = None
                    if dim_val is not None:
                        updates.append(("legacy-unverified", dim_val, cid))
                if updates:
                    cursor.executemany(
                        "UPDATE chunks SET embedding_model = ?, embedding_dim = ? WHERE id = ?",
                        updates,
                    )
        if p_cols:
            cursor.execute(
                """
                UPDATE papers
                SET embedding_state = 'lexical_only'
                WHERE embedding_state IS NULL
                  AND EXISTS (SELECT 1 FROM chunks WHERE chunks.paper_id = papers.id)
                """
            )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_aliases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alias_kind VARCHAR NOT NULL,
                alias_value VARCHAR NOT NULL,
                paper_id VARCHAR NOT NULL,
                created_at DATETIME
            )
            """
        )
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_paper_aliases_kind_value ON paper_aliases (alias_kind, alias_value)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_paper_aliases_paper_id ON paper_aliases (paper_id)"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_ingestions (
                paper_id VARCHAR PRIMARY KEY,
                status VARCHAR NOT NULL DEFAULT 'queued',
                stage VARCHAR,
                progress INTEGER NOT NULL DEFAULT 0,
                error_code VARCHAR,
                error_message VARCHAR(300),
                pdf_source VARCHAR,
                pdf_url_used TEXT,
                file_hash VARCHAR,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                page_count INTEGER NOT NULL DEFAULT 0,
                graph_state VARCHAR,
                attempts INTEGER NOT NULL DEFAULT 0,
                requested_by_workspace_id VARCHAR,
                created_at DATETIME,
                started_at DATETIME,
                finished_at DATETIME,
                updated_at DATETIME
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_paper_ingestions_status ON paper_ingestions (status)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_paper_ingestions_file_hash ON paper_ingestions (file_hash)"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_bm25 (
                paper_id VARCHAR PRIMARY KEY,
                version_hash VARCHAR NOT NULL,
                tokenizer_version VARCHAR NOT NULL,
                blob BLOB NOT NULL,
                built_at DATETIME
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_paper_bm25_version_hash ON paper_bm25 (version_hash)"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id VARCHAR NOT NULL,
                field VARCHAR NOT NULL,
                status VARCHAR NOT NULL DEFAULT 'done',
                summary TEXT,
                detail TEXT,
                citations_json JSON,
                evidence_level VARCHAR NOT NULL DEFAULT 'full_text',
                provider VARCHAR,
                model VARCHAR,
                error_code VARCHAR,
                error_message VARCHAR(300),
                analysis_version INTEGER NOT NULL DEFAULT 1,
                source_fingerprint VARCHAR NOT NULL DEFAULT 'abstract',
                created_at DATETIME,
                updated_at DATETIME
            )
            """
        )
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_paper_analyses_paper_field ON paper_analyses (paper_id, field)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_paper_analyses_paper_id ON paper_analyses (paper_id)"
        )
    except Exception as e:
        logger.debug("Column migration note: %s", e)


async def init_db() -> None:
    """Initialize database tables asynchronously and migrate missing columns if needed."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(migrate_sqlite_columns)
    try:
        from src.core.system_settings import load_system_settings_into_config
        await load_system_settings_into_config()
    except Exception as e:
        logger.debug("System settings sync note: %s", e)
    async with get_db_session() as session:
        await migrate_workspace_saved_papers(session)
    logger.info("Database initialized successfully at %s", settings.database_url)


def _clean_opt_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _coerce_year(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        yr = int(value)
        return yr if 1000 <= yr <= 3000 else None
    except (TypeError, ValueError):
        return None


def _coerce_positive_int(value: Any, default: int = 1) -> int:
    try:
        n = int(value)
        return n if n > 0 else default
    except (TypeError, ValueError):
        return default


def _infer_origin(raw: Dict[str, Any], paper_id: str) -> str:
    explicit = _clean_opt_str(raw.get("origin"))
    if explicit in {"uploaded", "imported", "curated"}:
        return explicit
    src = (_clean_opt_str(raw.get("primary_source")) or _clean_opt_str(raw.get("source")) or "").lower()
    if paper_id.startswith("upload-") or src == "upload":
        return "uploaded"
    return "imported"


async def migrate_workspace_saved_papers(session: AsyncSession) -> int:
    """Idempotently migrate workspace.state_json.saved_papers into library_papers and workspace_papers.

    Never deletes or mutates workspace.state_json.
    """
    workspaces = (await session.execute(select(WorkspaceModel))).scalars().all()
    migrated_links = 0
    now = utcnow()

    for ws in workspaces:
        state = ws.state_json if isinstance(ws.state_json, dict) else {}
        saved_papers = state.get("saved_papers")
        if not isinstance(saved_papers, list) or not saved_papers:
            continue

        for raw in saved_papers:
            if not isinstance(raw, dict):
                continue

            doi = _clean_opt_str(raw.get("doi"))
            arxiv_id = _clean_opt_str(raw.get("arxiv_id"))
            title = _clean_opt_str(raw.get("title")) or "Untitled Paper"
            paper_id = _clean_opt_str(raw.get("id")) or _clean_opt_str(raw.get("paper_id"))
            if not paper_id:
                if doi:
                    paper_id = f"doi:{doi}"
                elif arxiv_id:
                    paper_id = f"arxiv:{arxiv_id}"
                else:
                    paper_id = f"paper-{hashlib.sha256(title.encode('utf-8')).hexdigest()[:16]}"

            # Deduplicate across workspaces by canonical id, doi, or arxiv_id
            match_clauses = [LibraryPaperModel.id == paper_id]
            if doi:
                match_clauses.append(LibraryPaperModel.doi == doi)
            if arxiv_id:
                match_clauses.append(LibraryPaperModel.arxiv_id == arxiv_id)

            existing = (
                await session.execute(select(LibraryPaperModel).where(or_(*match_clauses)).limit(1))
            ).scalar_one_or_none()

            if existing is not None:
                paper = existing
                if not paper.is_saved:
                    paper.is_saved = True
                if paper.saved_at is None:
                    paper.saved_at = now
                if not paper.doi and doi:
                    paper.doi = doi
                if not paper.arxiv_id and arxiv_id:
                    paper.arxiv_id = arxiv_id
                if not paper.url and _clean_opt_str(raw.get("url")):
                    paper.url = _clean_opt_str(raw.get("url"))
                if not paper.pdf_url and _clean_opt_str(raw.get("pdf_url")):
                    paper.pdf_url = _clean_opt_str(raw.get("pdf_url"))
                if not paper.abstract and _clean_opt_str(raw.get("abstract")):
                    paper.abstract = _clean_opt_str(raw.get("abstract")) or ""
            else:
                authors = raw.get("authors") if isinstance(raw.get("authors"), list) else []
                paper = LibraryPaperModel(
                    id=paper_id,
                    title=title,
                    authors_json=authors,
                    year=_coerce_year(raw.get("year")),
                    doi=doi,
                    arxiv_id=arxiv_id,
                    abstract=_clean_opt_str(raw.get("abstract")) or "",
                    url=_clean_opt_str(raw.get("url")),
                    pdf_url=_clean_opt_str(raw.get("pdf_url")),
                    origin=_infer_origin(raw, paper_id),
                    is_saved=True,
                    saved_at=now,
                    total_pages=_coerce_positive_int(raw.get("total_pages") or raw.get("page_count"), 1),
                    file_hash=_clean_opt_str(raw.get("file_hash")),
                    file_path=_clean_opt_str(raw.get("file_path")),
                    created_at=now,
                    updated_at=now,
                )
                session.add(paper)
                await session.flush()

            existing_link = await session.get(WorkspacePaperModel, (ws.id, paper.id))
            if existing_link is None:
                session.add(
                    WorkspacePaperModel(
                        workspace_id=ws.id,
                        paper_id=paper.id,
                        added_at=now,
                    )
                )
                await session.flush()
                migrated_links += 1

    await session.commit()
    return migrated_links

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
