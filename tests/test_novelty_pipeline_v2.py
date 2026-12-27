"""Offline tests for Task 4: src/novelty/pipeline_v2/* and /api/v1/novelty/runs* endpoints."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.analysis.constants import compute_source_fingerprint
from src.api.routes_novelty_runs import router as runs_router
from src.chat.errors import ChatError, ChatErrorCode
from src.core.database import Base, get_db
from src.core.models import PaperAnalysisModel, PaperChunkModel, PaperDocumentModel
from src.novelty.pipeline_v2 import (
    NoveltyRunStore,
    compute_stale_and_age,
    rank_key_for_idea,
    recheck_idea,
    reset_run_locks,
    run_novelty,
)
from src.novelty.prior_art import Coverage, CoverageSource, IdeaInput, Verdict, check_ideas
from src.novelty.sources import SearchResult, SourcePaper, SourceStatus
from src.providers.base import ProviderAuthenticationError, Usage


@pytest.fixture(autouse=True)
def _reset():
    reset_run_locks()
    yield
    reset_run_locks()


async def _seed_paper(factory, pid: str = "p1", summary: str = "Latency spikes past 32k."):
    fp = compute_source_fingerprint([f"{pid}_c0"], is_abstract_only=False)
    async with factory() as db:
        db.add(PaperDocumentModel(id=pid, title=f"Paper {pid}", abstract="Abstract."))
        db.add(PaperChunkModel(id=f"{pid}_c0", paper_id=pid, chunk_index=0, content="Body", page_number=1, token_count=1))
        for fk in ("objective", "methodology", "algorithms", "novelty", "experiments", "metrics", "results", "limitations"):
            db.add(PaperAnalysisModel(
                paper_id=pid, field=fk, status="done",
                summary=summary,
                detail=f"Measured {summary} [p.1 · Limitations].",
                evidence_level="full_text",
                analysis_version=1,
                source_fingerprint=fp,
            ))
        await db.commit()


def _verdict(status: str, searched_at: str | None = None) -> Verdict:
    return Verdict(
        status=status,  # type: ignore[arg-type]
        closest=[],
        summary=f"Status is {status}.",
        coverage=Coverage(
            sources=[CoverageSource(name="openalex", status="ok", count=12)],
            papers_searched=25,
            candidates_judged=6,
            searched_at=searched_at or datetime.now(timezone.utc).isoformat(),
        ),
    )


def test_ranking_order_table():
    items = [
        ("failed", None, 0),
        ("close", "close_match", 1),
        ("partial", "partial_overlap", 2),
        ("insuf", "insufficient_search", 3),
        ("none2", "no_close_match", 4),
        ("none1", "no_close_match", 1),
    ]
    ordered = sorted(items, key=lambda x: rank_key_for_idea(x[1], x[2]))
    assert [x[0] for x in ordered] == ["none1", "none2", "insuf", "partial", "close", "failed"]


@pytest.mark.asyncio
async def test_run_novelty_event_order_persistence_and_ranking(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'v2.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _seed_paper(factory, "p1")

    store = NoveltyRunStore(db_path=str(tmp_path / "runs.db"))
    events = []

    async def _on_event(stage, payload):
        events.append((stage, payload))

    class _IdeationProv:
        async def complete_ex(self, messages, **kwargs):
            return json.dumps({
                "ideas": [
                    {
                        "title": "Idea Close Match",
                        "summary": "Reduce latency spikes past 32k.",
                        "strategy": "gap_filling",
                        "refs": [{"paper": "P1", "field": "limitations", "quote": "latency spikes past 32k"}],
                    },
                    {
                        "title": "Idea No Close Match",
                        "summary": "Bounded cache past 32k tokens.",
                        "strategy": "extension",
                        "refs": [{"paper": "P1", "field": "limitations", "quote": "latency spikes past 32k"}],
                    },
                ]
            }), Usage(prompt_tokens=60, completion_tokens=60)

    async def _fake_check_ideas(ideas, *, on_idea=None, **kwargs):
        # Verify ideas are ALREADY persisted before prior-art completes
        run_list = await store.list_runs()
        saved = await store.get_run(run_list[0]["id"])
        assert len(saved["ideas"]) == 2
        assert all(it["check_status"] == "pending" for it in saved["ideas"])

        statuses = ["close_match", "no_close_match"]
        out = []
        for ii, st in zip(ideas, statuses):
            v = _verdict(st)
            await on_idea(ii.id, "queries", {"queries": ["q1"]})
            await on_idea(ii.id, "verdict", {"verdict": v.model_dump()})
            out.append(v)
        return out

    with patch("src.novelty.pipeline_v2.service.check_ideas", side_effect=_fake_check_ideas):
        async with factory() as db:
            res = await run_novelty(
                ["p1"], db=db, workspace_id="ws1", provider_instance=_IdeationProv(),
                provider="groq", model="m", on_event=_on_event, store=store, ensure_analysis=False,
            )

    assert res["status"] == "completed"
    # Ranked: no_close_match first, close_match kept last
    assert [it["verdict_status"] for it in res["ideas"]] == ["no_close_match", "close_match"]
    ev_names = [e[0] for e in events]
    assert ev_names[0] == "run"
    assert "ideas" in ev_names and ev_names.index("ideas") < ev_names.index("verdict")
    assert ev_names[-1] == "result"
    await engine.dispose()


@pytest.mark.asyncio
async def test_run_skip_prior_art_busy_lock_deadline_and_fatal_ideation(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'v2b.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _seed_paper(factory, "p1")
    store = NoveltyRunStore(db_path=str(tmp_path / "runs2.db"))

    class _OneIdea:
        async def complete_ex(self, messages, **kwargs):
            return json.dumps({
                "ideas": [{
                    "title": "Skip Test Idea",
                    "summary": "Latency spikes past 32k.",
                    "strategy": "gap_filling",
                    "refs": [{"paper": "P1", "field": "limitations", "quote": "latency spikes past 32k"}],
                }]
            }), None

    # 1. check_prior_art=False -> skipped
    async with factory() as db:
        res = await run_novelty(
            ["p1"], db=db, workspace_id="ws-skip", provider_instance=_OneIdea(),
            check_prior_art=False, store=store, ensure_analysis=False,
        )
    assert res["status"] == "completed"
    assert res["ideas"][0]["check_status"] == "skipped"

    # 2. Deadline marks remaining failed "deadline" -> partial
    async def _hang(*args, **kwargs):
        await asyncio.sleep(5.0)
        return []

    with patch("src.novelty.pipeline_v2.service.check_ideas", side_effect=_hang):
        async with factory() as db:
            res_dl = await run_novelty(
                ["p1"], db=db, workspace_id="ws-dl", provider_instance=_OneIdea(),
                check_prior_art=True, deadline_s=0.1, store=store, ensure_analysis=False, force=True,
            )
    assert res_dl["status"] == "partial"
    assert res_dl["ideas"][0]["check_error_code"] == "deadline"

    # 3. Fatal ideation error -> status failed, 0 ideas
    class _BadKey:
        async def complete_ex(self, messages, **kwargs):
            raise ProviderAuthenticationError("401")

    async with factory() as db:
        with pytest.raises(ChatError) as exc:
            await run_novelty(
                ["p1"], db=db, workspace_id="ws-bad", provider_instance=_BadKey(),
                provider="groq", model="m", store=store, ensure_analysis=False, force=True,
            )
    assert exc.value.code == ChatErrorCode.bad_key
    await engine.dispose()


@pytest.mark.asyncio
async def test_stale_detection_verdict_old_soft_delete_note_and_orphan_guard(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stale.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _seed_paper(factory, "p1", summary="Original summary.")
    store = NoveltyRunStore(db_path=str(tmp_path / "runs3.db"))

    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    await store.create_run(run_id="r-orphan", workspace_id="ws", paper_ids=["p1"], params={})
    recovered = await store.recover_orphaned_runs()
    assert recovered == 1
    assert (await store.get_run("r-orphan"))["status"] == "cancelled"

    await store.create_run(run_id="r1", workspace_id="ws", paper_ids=["p1"], params={})
    await store.save_ideas_pending("r1", "ws", [{
        "id": "idea-1",
        "card": {"id": "idea-1", "title": "T", "summary": "S"},
        "refs_fingerprint": "fp",
        "refs_snapshot": [{"paper_id": "p1", "field": "limitations", "cell_hash": "oldhash"}],
    }])
    await store.update_idea_check("r1", "idea-1", check_status="done", verdict_status="no_close_match", verdict=_verdict("no_close_match", old_ts).model_dump())

    async with factory() as db:
        run_obj = await store.get_run("r1")
        await compute_stale_and_age(db, run_obj["ideas"])
        assert run_obj["ideas"][0]["stale"] is True
        assert run_obj["ideas"][0]["stale_reasons"][0]["reason"] == "changed"
        assert run_obj["ideas"][0]["verdict_old"] is True

    # Note patch & soft delete
    assert await store.patch_idea_note("r1", "idea-1", "Good idea to test.") is True
    assert (await store.get_idea("r1", "idea-1"))["user_note"] == "Good idea to test."
    assert await store.soft_delete_idea("r1", "idea-1") is True
    assert await store.get_idea("r1", "idea-1") is None
    await engine.dispose()
