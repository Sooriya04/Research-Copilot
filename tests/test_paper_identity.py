"""Tests for Task I1: paper ID normalization, cross-table resolver, cache, and /papers/resolve."""

import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_paper_rag
from src.core.database import Base, get_db
from src.core.models import (
    LibraryPaperModel,
    PaperCacheModel,
    PaperChunkModel,
    PaperDocumentModel,
    WorkspaceModel,
)
from src.papers import identity as id_mod
from src.papers.identity import clear_resolve_cache, normalize_paper_id, resolve_paper


@pytest_asyncio.fixture
async def client_and_db(tmp_path):
    clear_resolve_cache()
    db_file = tmp_path / "identity.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS canonical_papers (
                    canonical_id VARCHAR PRIMARY KEY,
                    title VARCHAR NOT NULL,
                    abstract TEXT DEFAULT '',
                    doi VARCHAR,
                    arxiv_id VARCHAR,
                    openalex_id VARCHAR,
                    year INTEGER,
                    pdf_url VARCHAR,
                    authors_json JSON DEFAULT '[]'
                )
                """
            )
        )

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    app = FastAPI()
    app.include_router(routes_paper_rag.router)

    async def override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, factory
    clear_resolve_cache()
    await engine.dispose()


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://openalex.org/W4412945475", ("openalex", "W4412945475")),
        ("openalex:w4412945475", ("openalex", "W4412945475")),
        ("arxiv:2407.11062", ("arxiv", "2407.11062")),
        ("https://arxiv.org/abs/2407.11062v2", ("arxiv", "2407.11062")),
        ("https://arxiv.org/pdf/2407.11062.pdf", ("arxiv", "2407.11062")),
        ("https://export.arxiv.org/pdf/2407.11062v1.pdf", ("arxiv", "2407.11062")),
        ("2407.11062v3", ("arxiv", "2407.11062")),
        ("https://doi.org/10.18653/v1/2025.ACL-LONG.498", ("doi", "10.18653/v1/2025.acl-long.498")),
        ("doi:10.18653/v1/2025.acl-long.498", ("doi", "10.18653/v1/2025.acl-long.498")),
        ("10.18653/v1/2025.acl-long.498", ("doi", "10.18653/v1/2025.acl-long.498")),
        ("upload-my-paper-slug", ("upload", "my-paper-slug")),
        ("  some-custom-id  ", ("raw", "some-custom-id")),
    ],
)
def test_normalize_paper_id_table(raw, expected):
    assert normalize_paper_id(raw) == expected


@pytest.mark.asyncio
async def test_resolve_merges_efficientqat_aliases_and_prefers_chunk_owner(client_and_db):
    client, factory = client_and_db
    async with factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO canonical_papers (canonical_id, title, abstract, doi, arxiv_id, openalex_id, year, pdf_url, authors_json)
                VALUES ('2407.11062', 'EfficientQAT: Efficient Quantization-Aware Training for Large Language Models', '',
                        '10.18653/v1/2025.acl-long.498', '2407.11062', NULL, 2025, 'https://arxiv.org/pdf/2407.11062.pdf', '["Mengzhao Chen"]')
                """
            )
        )
        ws_state = {
            "top_papers": [
                {
                    "id": "https://openalex.org/W4412945475",
                    "title": "EfficientQAT: Efficient Quantization-Aware Training for Large Language Models",
                    "doi": "10.18653/v1/2025.acl-long.498",
                    "arxiv_id": "2407.11062",
                    "year": 2025,
                    "authors": ["Mengzhao Chen"],
                    "abstract": "EfficientQAT enables memory-efficient quantization-aware training of large language models via Block-AP and E2E-QP.",
                }
            ]
        }
        session.add(WorkspaceModel(id="ws-qat", title="QAT", state_json=json.dumps(ws_state)))
        await session.commit()

    async with factory() as session:
        r_oa = await resolve_paper(session, "https://openalex.org/W4412945475")
        r_ax = await resolve_paper(session, "2407.11062")
        r_doi = await resolve_paper(session, "10.18653/v1/2025.acl-long.498")

    for r in (r_oa, r_ax, r_doi):
        assert r is not None
        assert r.state == "abstract_only"
        assert r.doi == "10.18653/v1/2025.acl-long.498"
        assert r.arxiv_id == "2407.11062"
        assert r.openalex_id == "W4412945475"
        assert r.pdf_url == "https://arxiv.org/pdf/2407.11062.pdf"
        assert "Block-AP" in r.abstract

    # Now add chunks under the arXiv alias -> resolving from OpenAlex URL must return state='indexed', canonical_id='2407.11062'
    clear_resolve_cache()
    async with factory() as session:
        session.add(PaperDocumentModel(id="2407.11062", title="EfficientQAT", arxiv_id="2407.11062", doi="10.18653/v1/2025.acl-long.498", page_count=12))
        session.add(PaperChunkModel(id="2407.11062_c0", paper_id="2407.11062", chunk_index=0, content="Block-AP details", page_number=2, section="Method"))
        await session.commit()

    async with factory() as session:
        r_idx = await resolve_paper(session, "https://openalex.org/W4412945475")
        assert r_idx is not None
        assert r_idx.state == "indexed"
        assert r_idx.canonical_id == "2407.11062"
        assert r_idx.source == "chunks"

    # /api/v1/papers/resolve endpoint: found, alias, and not found
    resp_ok = await client.get("/api/v1/papers/resolve", params={"id": "https://openalex.org/W4412945475"})
    assert resp_ok.status_code == 200
    d_ok = resp_ok.json()
    assert d_ok["found"] is True
    assert d_ok["canonical_id"] == "2407.11062"
    assert d_ok["state"] == "indexed"

    resp_miss = await client.get("/api/v1/papers/resolve", params={"id": "does-not-exist-999"})
    assert resp_miss.status_code == 200
    assert resp_miss.json()["found"] is False


@pytest.mark.asyncio
async def test_upload_slug_heuristic_and_ttl_cache(client_and_db, monkeypatch):
    _, factory = client_and_db
    async with factory() as session:
        session.add(
            LibraryPaperModel(
                id="upload-deadbeef1234",
                title="Sparse Attention Scaling Study",
                abstract="We evaluate sparse attention across 128k context lengths with blockwise kernels.",
                authors_json=["Alice Smith"],
                year=2025,
                pdf_url="/api/v1/library/papers/upload-deadbeef1234/file",
            )
        )
        await session.commit()

    clock = {"t": 100.0}
    monkeypatch.setattr(id_mod.time, "monotonic", lambda: clock["t"])

    async with factory() as session:
        r1 = await resolve_paper(session, "upload-sparse-attention-scaling-")
        assert r1 is not None
        assert r1.source == "library"
        assert r1.state == "abstract_only"
        assert r1.pdf_url == "/api/v1/library/papers/upload-deadbeef1234/file"

        # Within 60s TTL, returns cached object even if cache entry is observed
        clock["t"] = 130.0
        r2 = await resolve_paper(session, "upload-sparse-attention-scaling-")
        assert r2 is r1

        # After 60s TTL, refreshes from DB
        clock["t"] = 165.0
        r3 = await resolve_paper(session, "upload-sparse-attention-scaling-")
        assert r3 is not r1
        assert r3.title == "Sparse Attention Scaling Study"
