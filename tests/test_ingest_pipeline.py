"""Comprehensive tests for Task I3: safe_fetch, pdf_source, IngestRunner, endpoints, upload aliases, discovery metadata, and chat self-heal."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pymupdf as fitz
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.routes_ingest import router as ingest_router
from src.core.database import Base, get_db, migrate_sqlite_columns
from src.core.models import (
    LibraryPaperModel,
    PaperAliasModel,
    PaperChunkModel,
    PaperDocumentModel,
    PaperIngestionModel,
    WorkspaceModel,
)
from src.ingest.pdf_source import AcquiredPdf, acquire_pdf
from src.ingest.runner import IngestQueueFullError, IngestRunner, derive_paper_state
from src.ingest.safe_fetch import IngestError, safe_fetch_pdf
from src.papers.identity import ResolvedPaper, clear_resolve_cache, lookup_alias, register_aliases, resolve_paper
from src.rag.embeddings import EmbeddingUnavailable
from src.rag.ingestion import PaperIngestionService
from src.rag.service import PaperRAGService


def _make_pdf_bytes(text: str = "Transformers rely on self-attention mechanisms across layers to model sequences effectively.") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    if text:
        page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _make_memory_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


async def _wait_for_status(factory, paper_id: str, expected: set, timeout_s: float = 10.0) -> PaperIngestionModel:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        async with factory() as db:
            row = await db.get(PaperIngestionModel, paper_id)
            if row and row.status in expected:
                return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"Paper '{paper_id}' did not reach {expected} within {timeout_s}s")


@pytest.mark.asyncio
async def test_safe_fetch_ssrf_and_guards():
    async def public_dns(host: str):
        return ["93.184.216.34"]

    async def private_dns(host: str):
        return ["10.0.0.5"]

    # Non-http(s) scheme
    with pytest.raises(IngestError) as e:
        await safe_fetch_pdf("file:///etc/passwd", resolver=public_dns)
    assert e.value.code == "download_failed"

    # Literal loopback / link-local / metadata IP
    for bad_url in ("http://127.0.0.1/a.pdf", "http://169.254.169.254/latest/meta-data", "http://192.168.1.10/x.pdf"):
        with pytest.raises(IngestError):
            await safe_fetch_pdf(bad_url, resolver=public_dns)

    # DNS resolving to private IP
    with pytest.raises(IngestError):
        await safe_fetch_pdf("https://evil.example/paper.pdf", resolver=private_dns)

    # NAT64/DNS64 (64:ff9b::/96): public embedded IPv4 allowed, private/metadata blocked
    async def nat64_public_dns(host: str):
        return ["64:ff9b::9765:832a"]  # 151.101.131.42

    async def nat64_private_dns(host: str):
        return ["64:ff9b::a9fe:a9fe"]  # 169.254.169.254

    def ok_pdf_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF-1.4\nhello")

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_pdf_handler)) as client:
        data, _ = await safe_fetch_pdf("https://arxiv.org/pdf/2404.06395.pdf", client=client, resolver=nat64_public_dns)
        assert data.startswith(b"%PDF")
        with pytest.raises(IngestError):
            await safe_fetch_pdf("https://evil.example/meta.pdf", client=client, resolver=nat64_private_dns)

    # Redirect to private IP blocked
    def redirect_to_meta(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/secret"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect_to_meta)) as client:
        with pytest.raises(IngestError):
            await safe_fetch_pdf("https://good.example/start.pdf", client=client, resolver=public_dns)

    # Oversize stream aborted
    def big_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF-1.4\n" + (b"x" * 2048))

    async with httpx.AsyncClient(transport=httpx.MockTransport(big_handler)) as client:
        with pytest.raises(IngestError) as e_big:
            await safe_fetch_pdf("https://good.example/big.pdf", max_bytes=1024, client=client, resolver=public_dns)
        assert e_big.value.code == "too_large"

    # Non-PDF magic bytes rejected
    def html_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not a pdf</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(html_handler)) as client:
        with pytest.raises(IngestError) as e_html:
            await safe_fetch_pdf("https://good.example/page.html", client=client, resolver=public_dns)
        assert e_html.value.code == "not_a_pdf"

    # HTTP 403 -> paywalled (non-retryable)
    def paywall_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    async with httpx.AsyncClient(transport=httpx.MockTransport(paywall_handler)) as client:
        with pytest.raises(IngestError) as e_pw:
            await safe_fetch_pdf("https://good.example/pay.pdf", client=client, resolver=public_dns)
        assert e_pw.value.code == "paywalled"
        assert e_pw.value.retryable is False

    # Valid PDF passes and respects per-host concurrency <= 2
    active = {"cur": 0, "max": 0}
    valid_pdf = _make_pdf_bytes()

    async def concurrent_handler(request: httpx.Request) -> httpx.Response:
        active["cur"] += 1
        active["max"] = max(active["max"], active["cur"])
        await asyncio.sleep(0.05)
        active["cur"] -= 1
        return httpx.Response(200, content=valid_pdf)

    async with httpx.AsyncClient(transport=httpx.MockTransport(concurrent_handler)) as client:
        results = await asyncio.gather(
            *(safe_fetch_pdf("https://host.example/p.pdf", client=client, resolver=public_dns) for _ in range(4))
        )
    assert len(results) == 4
    assert active["max"] <= 2

    # Timeout -> retryable download_failed
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        with pytest.raises(IngestError) as e_to:
            await safe_fetch_pdf("https://good.example/slow.pdf", timeout_s=0.1, client=client, resolver=public_dns)
        assert e_to.value.code == "download_failed"
        assert e_to.value.retryable is True


@pytest.mark.asyncio
async def test_acquire_pdf_priority_order(tmp_path):
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    pdf_data = _make_pdf_bytes()
    local_file = tmp_path / "local.pdf"
    local_file.write_bytes(pdf_data)

    async with factory() as db:
        db.add(LibraryPaperModel(id="upload-abc", title="Local", origin="uploaded", file_path=str(local_file)))
        await db.commit()

        # 1. Local library file wins without calling fetcher
        fetcher = AsyncMock(return_value=(pdf_data, "https://remote/p.pdf"))
        acq1 = await acquire_pdf(
            ResolvedPaper(canonical_id="upload-abc", requested_id="upload-abc", title="Local", pdf_url="https://remote/p.pdf"),
            db,
            fetcher=fetcher,
            pdfs_dir=tmp_path / "cache",
        )
        assert acq1.source == "upload"
        assert fetcher.await_count == 0

        # 2. pdf_url used next
        acq2 = await acquire_pdf(
            ResolvedPaper(canonical_id="p2", requested_id="p2", title="P2", pdf_url="https://example.org/p2.pdf"),
            db,
            fetcher=fetcher,
            pdfs_dir=tmp_path / "cache",
        )
        assert acq2.source == "pdf_url"
        assert fetcher.call_args[0][0] == "https://example.org/p2.pdf"

        # 3. arXiv fallback
        fetcher.reset_mock()
        acq3 = await acquire_pdf(
            ResolvedPaper(canonical_id="2407.11062", requested_id="2407.11062", title="Ax", arxiv_id="2407.11062"),
            db,
            fetcher=fetcher,
            pdfs_dir=tmp_path / "cache",
        )
        assert acq3.source == "arxiv"
        assert fetcher.call_args[0][0] == "https://arxiv.org/pdf/2407.11062.pdf"

        # 4. AccessResolver open-access fallback
        fake_ar = MagicMock()
        fake_ar.resolve_identifier = AsyncMock(
            return_value=MagicMock(
                paper=MagicMock(pdf_url="https://oa.example/paper.pdf"),
                access_candidates=[],
            )
        )
        acq4 = await acquire_pdf(
            ResolvedPaper(canonical_id="10.1000/xyz", requested_id="10.1000/xyz", title="OA", doi="10.1000/xyz"),
            db,
            fetcher=fetcher,
            access_resolver=fake_ar,
            pdfs_dir=tmp_path / "cache",
        )
        assert acq4.source == "open_access"

        # 5. None available -> no_pdf_available
        empty_ar = MagicMock()
        empty_ar.resolve_identifier = AsyncMock(return_value=MagicMock(paper=None, access_candidates=[]))
        with pytest.raises(IngestError) as e_none:
            await acquire_pdf(
                ResolvedPaper(canonical_id="10.1000/none", requested_id="10.1000/none", title="NoPDF"),
                db,
                fetcher=fetcher,
                access_resolver=empty_ar,
                pdfs_dir=tmp_path / "cache",
            )
        assert e_none.value.code == "no_pdf_available"

    await engine.dispose()


@pytest.mark.asyncio
async def test_runner_full_lexical_graph_fail_scanned_and_retries(tmp_path):
    clear_resolve_cache()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runner.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    good_pdf = _make_pdf_bytes("Attention is all you need. Multi-head attention enables parallel sequence modeling.")
    scanned_pdf = _make_pdf_bytes("")  # blank page -> no extractable text

    # Case A: embedder UP -> ready + full + graph done
    emb_up = MagicMock()
    emb_up.model = "nomic-embed-text"
    emb_up.embed_batch = AsyncMock(side_effect=lambda texts: [[0.1, 0.2] for _ in texts])
    ing_up = PaperIngestionService(embedding_provider=emb_up, paper_drift_client=None)

    async def acq_good(resolved, db):
        return AcquiredPdf(data=good_pdf, source="arxiv", url="https://arxiv.org/pdf/2401.00001.pdf", sha256="aaa")

    runner = IngestRunner(
        session_factory=factory,
        concurrency=2,
        pdf_acquirer=acq_good,
        ingestion_service=ing_up,
        graph_extractor_fn=AsyncMock(return_value=True),
        retry_backoffs=(0.0, 0.0),
    )
    await runner.start(recover_delay_s=0)
    try:
        res = await runner.enqueue("2401.00001", hint_metadata={"title": "Attention Paper", "arxiv_id": "2401.00001"})
        assert res["queued"] is True
        row = await _wait_for_status(factory, "2401.00001", {"ready"})
        assert row.chunk_count >= 1
        assert row.graph_state in ("running", "done")
        async with factory() as db:
            doc = await db.get(PaperDocumentModel, "2401.00001")
            assert doc.embedding_state == "full"
            assert doc.title == "Attention Paper"
    finally:
        await runner.stop()

    # Case B: embedder DOWN -> still READY (lexical_only); graph failure keeps READY
    emb_down = MagicMock()
    emb_down.model = "nomic-embed-text"
    emb_down.embed_batch = AsyncMock(side_effect=EmbeddingUnavailable("unreachable", "offline"))
    ing_down = PaperIngestionService(embedding_provider=emb_down, paper_drift_client=None)
    runner_b = IngestRunner(
        session_factory=factory,
        concurrency=1,
        pdf_acquirer=acq_good,
        ingestion_service=ing_down,
        graph_extractor_fn=AsyncMock(return_value=False),
        retry_backoffs=(0.0, 0.0),
    )
    await runner_b.start(recover_delay_s=0)
    try:
        await runner_b.enqueue("2401.00002", hint_metadata={"title": "Lexical Paper", "arxiv_id": "2401.00002"})
        row_b = await _wait_for_status(factory, "2401.00002", {"ready"})
        await asyncio.sleep(0.1)
        async with factory() as db:
            doc_b = await db.get(PaperDocumentModel, "2401.00002")
            row_b2 = await db.get(PaperIngestionModel, "2401.00002")
            assert doc_b.embedding_state == "lexical_only"
            assert row_b2.status == "ready"
            assert row_b2.graph_state == "failed"
    finally:
        await runner_b.stop()

    # Case C: scanned PDF -> failed no_text_extracted (no retry)
    async def acq_scanned(resolved, db):
        return AcquiredPdf(data=scanned_pdf, source="pdf_url", url="https://x/s.pdf", sha256="bbb")

    runner_c = IngestRunner(session_factory=factory, concurrency=1, pdf_acquirer=acq_scanned, ingestion_service=ing_down, retry_backoffs=(0.0, 0.0))
    await runner_c.start(recover_delay_s=0)
    try:
        await runner_c.enqueue("2401.00003", hint_metadata={"title": "Scanned", "arxiv_id": "2401.00003"})
        row_c = await _wait_for_status(factory, "2401.00003", {"failed"})
        assert row_c.error_code == "no_text_extracted"
        assert row_c.attempts == 1
    finally:
        await runner_c.stop()

    # Case D: transient error retried then succeeds
    flaky_calls = {"n": 0}

    async def acq_flaky(resolved, db):
        flaky_calls["n"] += 1
        if flaky_calls["n"] == 1:
            raise IngestError("download_failed", "HTTP 503", retryable=True)
        return AcquiredPdf(data=good_pdf, source="arxiv", url="https://arxiv.org/pdf/2401.00004.pdf", sha256="ccc")

    runner_d = IngestRunner(
        session_factory=factory,
        concurrency=1,
        pdf_acquirer=acq_flaky,
        ingestion_service=ing_down,
        graph_extractor_fn=AsyncMock(return_value=True),
        retry_backoffs=(0.0, 0.0),
    )
    await runner_d.start(recover_delay_s=0)
    try:
        await runner_d.enqueue("2401.00004", hint_metadata={"title": "Flaky", "arxiv_id": "2401.00004"})
        row_d = await _wait_for_status(factory, "2401.00004", {"ready"})
        assert row_d.attempts == 2
    finally:
        await runner_d.stop()

    # Case E: no PDF anywhere -> abstract_only
    async def acq_none(resolved, db):
        raise IngestError("no_pdf_available", "No PDF", retryable=False)

    runner_e = IngestRunner(session_factory=factory, concurrency=1, pdf_acquirer=acq_none, ingestion_service=ing_down, retry_backoffs=(0.0, 0.0))
    await runner_e.start(recover_delay_s=0)
    try:
        await runner_e.enqueue("2401.00005", hint_metadata={"title": "Abstract Only", "arxiv_id": "2401.00005"})
        row_e = await _wait_for_status(factory, "2401.00005", {"abstract_only"})
        assert row_e.error_code == "no_pdf_available"
    finally:
        await runner_e.stop()

    # Case F: permanent paywalled error NOT retried
    pw_calls = {"n": 0}

    async def acq_pw(resolved, db):
        pw_calls["n"] += 1
        raise IngestError("paywalled", "403", retryable=False)

    runner_f = IngestRunner(session_factory=factory, concurrency=1, pdf_acquirer=acq_pw, ingestion_service=ing_down, retry_backoffs=(0.0, 0.0))
    await runner_f.start(recover_delay_s=0)
    try:
        await runner_f.enqueue("2401.00006", hint_metadata={"title": "Paywalled", "arxiv_id": "2401.00006"})
        row_f = await _wait_for_status(factory, "2401.00006", {"failed"})
        assert row_f.error_code == "paywalled"
        assert pw_calls["n"] == 1
    finally:
        await runner_f.stop()

    await engine.dispose()


@pytest.mark.asyncio
async def test_single_flight_aliases_and_crash_recovery(tmp_path):
    clear_resolve_cache()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'single.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    good_pdf = _make_pdf_bytes("Single-flight multi-alias paper body text with enough words for chunking.")
    emb = MagicMock()
    emb.model = "nomic-embed-text"
    emb.embed_batch = AsyncMock(side_effect=EmbeddingUnavailable("unreachable", "offline"))
    ing = PaperIngestionService(embedding_provider=emb, paper_drift_client=None)

    async def acq_ok(resolved, db):
        return AcquiredPdf(data=good_pdf, source="arxiv", url="https://arxiv.org/pdf/2407.11062.pdf", sha256="ddd")

    runner = IngestRunner(
        session_factory=factory,
        concurrency=1,
        pdf_acquirer=acq_ok,
        ingestion_service=ing,
        graph_extractor_fn=AsyncMock(return_value=True),
        retry_backoffs=(0.0, 0.0),
    )

    hint = {"title": "Multi Alias Paper", "doi": "10.1234/multi.1", "arxiv_id": "2407.11062", "openalex_id": "W4412945475"}
    results = await asyncio.gather(
        runner.enqueue("https://openalex.org/W4412945475", hint_metadata=hint),
        runner.enqueue("2407.11062", hint_metadata=hint),
        runner.enqueue("10.1234/multi.1", hint_metadata=hint),
        runner.enqueue("arxiv:2407.11062v2", hint_metadata=hint),
        runner.enqueue("doi:10.1234/MULTI.1", hint_metadata=hint),
    )
    assert all(r["canonical_id"] == "2407.11062" for r in results)
    assert sum(1 for r in results if r["queued"]) == 1

    # Crash recovery: simulate row left running on disk
    async with factory() as db:
        row = await db.get(PaperIngestionModel, "2407.11062")
        row.status = "running"
        row.stage = "parsing"
        await db.commit()

    runner._in_flight.clear()
    await runner.start(recover_delay_s=0)
    try:
        done_row = await _wait_for_status(factory, "2407.11062", {"ready"})
        assert done_row.chunk_count >= 1
    finally:
        await runner.stop()

    clear_resolve_cache()
    async with factory() as db:
        assert await lookup_alias(db, "https://openalex.org/W4412945475") == "2407.11062"
        assert await lookup_alias(db, "10.1234/multi.1") == "2407.11062"
        r_oa = await resolve_paper(db, "https://openalex.org/W4412945475")
        assert r_oa is not None and r_oa.canonical_id == "2407.11062" and r_oa.state == "indexed"

    await engine.dispose()


@pytest.mark.asyncio
async def test_ingest_endpoints_limits_cancel_retry_and_queue():
    clear_resolve_cache()
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    runner = IngestRunner(session_factory=factory, concurrency=1, max_queue_size=2)
    app = FastAPI()
    app.include_router(ingest_router)

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    with patch("src.api.routes_ingest.get_ingest_runner", return_value=runner):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Too many items -> 400
            r_many = await ac.post("/api/v1/papers/ingest", json={"papers": [{"paper_id": f"p{i}"} for i in range(11)]})
            assert r_many.status_code == 400

            # Unresolvable with no metadata -> item failed/paper_not_found inside 202
            r_miss = await ac.post("/api/v1/papers/ingest", json={"papers": [{"paper_id": "ghost-id"}]})
            assert r_miss.status_code == 202
            assert r_miss.json()["results"][0]["error_code"] == "paper_not_found"

            # Enqueue 2 with metadata -> 202 queued; 3rd -> 429 queue_full
            r_ok = await ac.post(
                "/api/v1/papers/ingest",
                json={"papers": [{"paper_id": "p1", "title": "P1"}, {"paper_id": "p2", "title": "P2"}]},
            )
            assert r_ok.status_code == 202
            assert all(x["queued"] is True for x in r_ok.json()["results"])

            r_429 = await ac.post("/api/v1/papers/ingest", json={"papers": [{"paper_id": "p3", "title": "P3"}]})
            assert r_429.status_code == 429

            # Batch status preserves order & reports unknown as not_ingested
            r_st = await ac.get("/api/v1/papers/ingest/status?ids=unknown-1,p1,p2")
            assert r_st.status_code == 200
            states = [x["state"] for x in r_st.json()["results"]]
            assert states == ["not_ingested", "queued", "queued"]

            # >50 ids -> 400
            r_51 = await ac.get("/api/v1/papers/ingest/status?ids=" + ",".join(f"x{i}" for i in range(51)))
            assert r_51.status_code == 400

            # Cancel queued job
            r_can = await ac.delete("/api/v1/papers/ingest/p1")
            assert r_can.status_code == 200
            assert r_can.json()["error_code"] == "cancelled"

            # Mark p2 abstract_only; retry-failed must only re-enqueue p1 (failed), NOT p2
            async with factory() as db:
                row2 = await db.get(PaperIngestionModel, "p2")
                row2.status = "abstract_only"
                await db.commit()
            runner._in_flight.clear()

            r_ret = await ac.post("/api/v1/papers/ingest/retry-failed")
            assert r_ret.status_code == 200
            assert r_ret.json()["queued"] == 1

            # Queue debug endpoint
            r_q = await ac.get("/api/v1/papers/ingest/queue")
            assert r_q.status_code == 200
            assert "workers" in r_q.json() and "recent" in r_q.json()

    await engine.dispose()


@pytest.mark.asyncio
async def test_discovery_abstract_full_and_chat_self_heal():
    clear_resolve_cache()
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    full_abs = "A" * 500
    async with factory() as db:
        db.add(
            WorkspaceModel(
                id="ws-1",
                title="WS",
                state_json=json.dumps({
                    "top_papers": [{
                        "id": "https://openalex.org/W999",
                        "title": "Full Abstract Paper",
                        "abstract": full_abs[:350],
                        "abstract_full": full_abs,
                        "pdf_url": "https://example.org/w999.pdf",
                        "openalex_id": "W999",
                    }]
                }),
            )
        )
        await db.commit()

        resolved = await resolve_paper(db, "https://openalex.org/W999", workspace_id="ws-1")
        assert resolved is not None
        assert len(resolved.abstract) == 500
        assert resolved.pdf_url == "https://example.org/w999.pdf"
        assert resolved.openalex_id == "W999"

        # Chat self-heal: abstract_only triggers ONE background enqueue without blocking
        fake_runner = MagicMock()
        fake_runner.should_auto_ingest = AsyncMock(return_value=True)
        fake_runner.enqueue = AsyncMock(return_value={"queued": True, "state": "queued"})

        statuses = []

        async def on_status(stage, msg):
            statuses.append((stage, msg))

        svc = PaperRAGService(active_cache=None)
        svc.query_router.decide_external_search = MagicMock(return_value=(False, "mode: paper"))
        with patch("src.ingest.runner.get_ingest_runner", return_value=fake_runner):
            prep = await svc.prepare("what is this?", paper_id="https://openalex.org/W999", db=db, mode="paper", on_status=on_status, workspace_id="ws-1")
            await asyncio.sleep(0.02)
            assert any("background" in m for _, m in statuses)
            assert prep.paper_states[0]["state"] == "abstract_only"
            assert prep.paper_states[0]["ingest"]["state"] == "queued"
            assert fake_runner.enqueue.await_count == 1

        # In-flight job -> "still being processed" status, no duplicate enqueue
        db.add(PaperIngestionModel(paper_id="https://openalex.org/W999", status="running", stage="parsing", progress=40))
        await db.commit()
        statuses.clear()
        fake_runner.enqueue.reset_mock()
        with patch("src.ingest.runner.get_ingest_runner", return_value=fake_runner):
            prep2 = await svc.prepare("what is this?", paper_id="https://openalex.org/W999", db=db, mode="paper", on_status=on_status, workspace_id="ws-1")
            assert any("still being processed (parsing)" in m for _, m in statuses)
            assert prep2.paper_states[0]["ingest"]["stage"] == "parsing"
            assert fake_runner.enqueue.await_count == 0

    await engine.dispose()
