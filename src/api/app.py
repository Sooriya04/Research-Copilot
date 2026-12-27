import os
import secrets
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.api.routes_chat import router as chat_router
from src.api.routes_graph import router as graph_router
from src.api.routes_intelligence import router as intelligence_router
from src.api.routes_litgraph import router as litgraph_router
from src.api.routes_manuscript import router as manuscript_router
from src.api.routes_paper_intelligence import router as paper_intelligence_router
from src.api.routes_rank import router as rank_router
from src.api.routes_search import router as search_router
from src.api.routes_workbench import router as workbench_router
from src.api.routes_settings import router as settings_router
from src.api.routes_novelty import router as novelty_router
from src.api.routes_prior_art import router as prior_art_router
from src.api.routes_ideation import router as ideation_router
from src.api.routes_novelty_runs import router as novelty_runs_router
from src.api.routes_novelty_proposals import router as novelty_proposals_router
from src.api.routes_paper_rag import router as paper_rag_router
from src.api.routes_ingest import router as ingest_router
from src.api.routes_evidence import router as evidence_router
from src.api.routes_benchmarks import router as benchmarks_router
from src.api.routes_library import router as library_router
from src.api.routes_analysis import router as analysis_router
from src.core.config import settings

from src.core.database import init_db
from src.core.logger import logger


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    import asyncio

    logger.info("Starting Research Copilot API Server (v%s)...", settings.app_version)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    await init_db()
    stale_task = None
    try:
        from src.rag.reembed import startup_reembed_stale
        stale_task = asyncio.create_task(startup_reembed_stale(delay_seconds=10.0))
    except Exception as exc:
        logger.warning("[App] Failed to schedule startup reembed task: %s", exc)
    ingest_runner = None
    try:
        from src.ingest.runner import get_ingest_runner
        ingest_runner = get_ingest_runner()
        await ingest_runner.start(recover_delay_s=5.0)
    except Exception as exc:
        logger.warning("[App] Failed to start ingest runner: %s", exc)
    try:
        from src.novelty.pipeline_v2 import get_default_run_store
        await get_default_run_store().recover_orphaned_runs()
    except Exception as exc:
        logger.warning("[App] Failed to recover orphaned novelty runs: %s", exc)
    backfill_task = None
    try:
        from src.rag.vecstore import startup_backfill_blobs
        backfill_task = asyncio.create_task(startup_backfill_blobs(delay_seconds=20.0))
    except Exception as exc:
        logger.warning("[App] Failed to schedule blob backfill task: %s", exc)
    yield
    logger.info("Shutting down Research Copilot API Server...")
    if backfill_task is not None and not backfill_task.done():
        backfill_task.cancel()
    try:
        from src.rag.warmup import get_warmup_manager
        await get_warmup_manager().stop()
    except Exception:
        pass
    try:
        from src.rag.active_cache import get_active_paper_cache
        ac = get_active_paper_cache()
        if hasattr(ac, "_redis_manager") and hasattr(ac._redis_manager, "aclose"):
            await ac._redis_manager.aclose()
    except Exception:
        pass
    if ingest_runner is not None:
        try:
            await ingest_runner.stop()
        except Exception:
            pass
    if stale_task is not None and not stale_task.done():
        stale_task.cancel()
    try:
        from src.rag.embeddings import get_embedding_provider
        provider = get_embedding_provider()
        if hasattr(provider, "aclose"):
            await provider.aclose()
    except Exception:
        pass
    from src.engines.access_resolver import AccessResolver
    await AccessResolver.aclose_all()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Autonomous AI Research Engineering Platform API",
        lifespan=lifespan,
    )

    # CORS Configuration (explicit origins required when allow_credentials=True)
    raw_origins = os.environ.get("CORS_ALLOW_ORIGINS", "")
    allowed_origins = (
        [o.strip() for o in raw_origins.split(",") if o.strip()]
        if raw_origins.strip()
        else [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # FastAPI / Starlette Session Middleware for server-side & cookie session tracking
    env = os.environ.get("ENVIRONMENT", "development").lower()
    is_prod = env in ("production", "prod") or os.environ.get("PRODUCTION", "").lower() in ("true", "1", "yes")
    
    session_secret = os.environ.get("SESSION_SECRET_KEY")
    if not session_secret:
        if is_prod:
            raise RuntimeError("CRITICAL: SESSION_SECRET_KEY environment variable is mandatory in production mode.")
        else:
            session_secret = secrets.token_hex(32)
            logger.warning("[App] SESSION_SECRET_KEY not set. Generated secure ephemeral secret for development.")

    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie="rc_session",
        max_age=86400 * 14,
        same_site="lax",
        https_only=is_prod,
    )

    # Health Check Endpoint
    @app.get("/api/v1/health", tags=["Health"])
    async def health_check():
        return {"status": "healthy", "version": settings.app_version}

    # Register All API Routers
    app.include_router(paper_intelligence_router)
    app.include_router(rank_router)
    app.include_router(search_router)
    app.include_router(intelligence_router)
    app.include_router(manuscript_router)
    app.include_router(graph_router)
    app.include_router(litgraph_router)
    app.include_router(workbench_router)
    app.include_router(chat_router)
    app.include_router(settings_router)
    app.include_router(novelty_router)
    app.include_router(prior_art_router)
    app.include_router(ideation_router)
    app.include_router(novelty_runs_router)
    app.include_router(novelty_proposals_router)
    app.include_router(ingest_router)
    app.include_router(paper_rag_router)
    app.include_router(evidence_router)
    app.include_router(benchmarks_router)
    app.include_router(library_router)
    app.include_router(analysis_router)

    # Static Assets & React SPA Frontend Serving

    project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    dist_dir = os.path.join(project_root, "public_dist")
    assets_dir = os.path.join(dist_dir, "assets")

    if os.path.exists(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa_frontend(full_path: str, request: Request):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        dist_index = os.path.join(dist_dir, "index.html")
        if os.path.exists(dist_index):
            return FileResponse(dist_index)
        return {"message": "Research Copilot API"}

    return app


app = create_app()
