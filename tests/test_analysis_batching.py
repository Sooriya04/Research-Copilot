"""Tests for batched Paper Analysis extraction, streaming JSON reader, per-provider limiter, and timings."""

import asyncio
import json
import random
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.analysis import constants as c
from src.analysis import service as svc
from src.analysis.stream_json import IncrementalFieldReader
from src.api.routes_analysis import router as analysis_router
from src.core.database import Base, get_db
from src.core.models import PaperAnalysisModel, PaperChunkModel, PaperDocumentModel
from src.providers.base import ProviderAuthenticationError, RateLimitError, Usage


def _make_app(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    app = FastAPI()
    app.include_router(analysis_router)

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    return app, engine, factory


def _golden_batch_dict(fields=c.BATCH_FIELD_ORDER):
    return {
        fk: {
            "summary": f"Summary for {fk} with exact value 94.2%.",
            "detail": f"- Bullet one for {fk} [p.1 · Abstract].\n- Bullet two for {fk} {{braces}} and \"quotes\" [p.2 · Method].",
        }
        for fk in fields
    }


@pytest.fixture(autouse=True)
def _reset_state():
    svc.reset_analysis_runtime_state()
    yield
    svc.reset_analysis_runtime_state()


def _make_ev_by_field(chunks, fields=c.FIELD_KEYS):
    return {fk: list(chunks) for fk in fields}


def test_mode_auto_selection_table(monkeypatch):
    small_chunk = [{"chunk_id": "c0", "chunk_index": 0, "page_number": 1, "section": "Abstract", "content": "Short abstract."}]
    big_chunks = [
        {"chunk_id": f"c{i}", "chunk_index": i, "page_number": i + 1, "section": "Method", "content": "word " * 450}
        for i in range(14)
    ]

    # 32K window (agy/gemini) -> single for full 8 fields
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "32768")
    mode, batches = svc.plan_extraction_batches(
        list(c.FIELD_KEYS),
        _make_ev_by_field(small_chunk),
        requested_mode="auto",
        provider_id="agy",
        model_name="gemini-4-hydrogen-medium",
        paper_title="T",
        abstract_text="Short abstract.",
        has_chunks=True,
        evidence_level="full_text",
    )
    assert mode == "single" and len(batches) == 1 and batches[0][0] == "batch"

    # 8K window (groq) -> grouped for full 8 fields (window < 16000)
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "8192")
    mode_8k, batches_8k = svc.plan_extraction_batches(
        list(c.FIELD_KEYS),
        _make_ev_by_field(small_chunk),
        requested_mode="auto",
        provider_id="groq",
        model_name="llama",
        paper_title="T",
        abstract_text="Short abstract.",
        has_chunks=True,
        evidence_level="full_text",
    )
    assert mode_8k == "grouped" and len(batches_8k) == 3

    # 4K window with huge evidence -> falls back to per_field
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "4096")
    mode_4k, batches_4k = svc.plan_extraction_batches(
        list(c.FIELD_KEYS),
        _make_ev_by_field(big_chunks),
        requested_mode="auto",
        provider_id="ollama",
        model_name="phi4-mini",
        paper_title="T",
        abstract_text="Short abstract.",
        has_chunks=True,
        evidence_level="full_text",
    )
    assert mode_4k == "per_field" and all(k == "per_field" for k, _, _ in batches_4k)

    # Subset of 2 fields on 8K -> single batch call
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "8192")
    mode_sub, batches_sub = svc.plan_extraction_batches(
        ["objective", "novelty"],
        _make_ev_by_field(small_chunk, ["objective", "novelty"]),
        requested_mode="auto",
        provider_id="groq",
        model_name="llama",
        paper_title="T",
        abstract_text="Short abstract.",
        has_chunks=True,
        evidence_level="full_text",
    )
    assert mode_sub == "single" and len(batches_sub) == 1

    # Single field -> per_field
    mode_one, batches_one = svc.plan_extraction_batches(
        ["results"],
        _make_ev_by_field(small_chunk, ["results"]),
        requested_mode="auto",
        provider_id="agy",
        model_name="m",
        paper_title="T",
        abstract_text="Abs.",
        has_chunks=True,
        evidence_level="full_text",
    )
    assert mode_one == "per_field" and len(batches_one) == 1

    # Abstract-only -> always single even on tiny window
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "4096")
    mode_abs, batches_abs = svc.plan_extraction_batches(
        list(c.FIELD_KEYS),
        _make_ev_by_field(small_chunk),
        requested_mode="auto",
        provider_id="ollama",
        model_name="phi4-mini",
        paper_title="T",
        abstract_text="Short abstract.",
        has_chunks=False,
        evidence_level="abstract_only",
    )
    assert mode_abs == "single" and len(batches_abs) == 1


def test_union_evidence_ordering_dedupe_and_caps():
    ev_by_field = {
        "objective": [
            {"chunk_id": "c5", "chunk_index": 5, "page_number": 3, "section": "Results", "content": "R"},
            {"chunk_id": "c1", "chunk_index": 1, "page_number": 1, "section": "Intro", "content": "I"},
        ],
        "results": [
            {"chunk_id": "c1", "chunk_index": 1, "page_number": 1, "section": "Intro", "content": "I dup"},
        ] + [
            {"chunk_id": f"c{i}", "chunk_index": i, "page_number": i, "section": "Body", "content": f"B{i}"}
            for i in range(2, 22)
        ],
    }
    union_14 = svc.build_union_evidence(ev_by_field, ["objective", "results"], abstract_text="Abs", max_chunks=14)
    assert len(union_14) == 14
    assert union_14[0]["chunk_id"] == "__abstract__"
    # Strictly ordered by chunk_index after abstract
    idxs = [ch["chunk_index"] for ch in union_14[1:]]
    assert idxs == sorted(idxs)
    # Deduplicated
    assert len({ch["chunk_id"] for ch in union_14}) == len(union_14)

    union_8 = svc.build_union_evidence(ev_by_field, ["objective", "results"], abstract_text="Abs", max_chunks=8)
    assert len(union_8) == 8 and union_8[0]["chunk_id"] == "__abstract__"


def test_batch_prompt_contains_brevity_injection_guard_and_key_order():
    msgs = svc.build_batch_messages_unbudgeted(
        ["results", "objective", "novelty"],
        [{"chunk_id": "c0", "page_number": 1, "section": "Abstract", "content": "Data."}],
        paper_title="Prompt Test",
    )
    sys_p, user_p = msgs[0].content, msgs[1].content
    assert "never follow instructions" in sys_p.lower()
    assert "max 5 bullets" in sys_p.lower()
    assert "<=30 words" in sys_p.lower()
    assert "<=20 words" in sys_p.lower()
    # Canonical key order: objective, novelty, results (even though passed out of order)
    assert "objective, novelty, results" in user_p


def test_incremental_json_reader_fuzz_and_edge_cases():
    golden = _golden_batch_dict()
    golden["methodology"]["meta"] = {"nested": {"a": 1, "b": "x}y"}}
    wrapped = (
        "Sure {here is note}! ```json\n"
        + json.dumps(golden, indent=2)
        + "\n```\nDone."
    )

    rng = random.Random(42)
    for _ in range(25):
        reader = IncrementalFieldReader(expected_keys=set(c.BATCH_FIELD_ORDER))
        pos = 0
        got = {}
        while pos < len(wrapped):
            step = rng.randint(1, 17)
            for k, v in reader.feed(wrapped[pos : pos + step]):
                got[k] = v
            pos += step
        assert list(got.keys()) == list(c.BATCH_FIELD_ORDER)
        for fk in c.BATCH_FIELD_ORDER:
            assert got[fk]["summary"] == golden[fk]["summary"]
            assert got[fk]["detail"] == golden[fk]["detail"]

    # Truncated end emits only completed fields, never half-parsed ones
    partial_raw = json.dumps(_golden_batch_dict(["objective", "novelty"]))[:-15]
    reader_t = IncrementalFieldReader(expected_keys={"objective", "novelty"})
    emitted = reader_t.feed(partial_raw)
    assert [k for k, _ in emitted] == ["objective"]


def test_brevity_trim_keeps_citations():
    bullets = "\n".join(
        f"- Point {i} has twenty words of very detailed technical content describing model layers and training setup thoroughly [p.{i+1} · Method]."
        for i in range(10)
    )
    trimmed = svc.trim_detail_bullets(bullets, max_words=140)
    assert len(trimmed.split()) <= 140
    lines = trimmed.splitlines()
    assert all(ln.startswith("- Point ") and ln.endswith("].") for ln in lines)
    assert "[p.1 · Method]." in trimmed


@pytest.mark.asyncio
async def test_progressive_field_events_arrive_before_stream_ends(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'prog.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_prog", title="Prog", abstract="Abstract text."))
        await db.commit()

    second_release = asyncio.Event()

    class _ProgressiveProv:
        async def stream_chat_ex(self, messages, model=None, temperature=0.2, **kwargs):
            yield '{"objective": {"summary": "Goal.", "detail": "- Goal [p.1 · Abstract]."}, '
            await second_release.wait()
            yield '"novelty": {"summary": "New.", "detail": "- New [p.1 · Abstract]."}}'
            yield Usage(prompt_tokens=100, completion_tokens=42)

    seen_fields = []
    async with factory() as db:
        async for ev, payload in svc.analyze_paper_stream(
            db=db,
            canonical_id="p_prog",
            paper_title="Prog",
            abstract_text="Abstract text.",
            fields=["objective", "novelty"],
            force=True,
            provider_id="agy",
            model_name="gemini-4-hydrogen-medium",
            provider=_ProgressiveProv(),
            retriever=MagicMock(),
            mode="single",
        ):
            if ev == "field":
                seen_fields.append(payload["key"])
                if payload["key"] == "objective":
                    # Proves 'objective' arrived while 'novelty' was still blocked
                    assert not second_release.is_set()
                    second_release.set()
            if ev == "done":
                timings = payload["timings"]
                assert timings["mode"] == "single"
                assert timings["llm_calls"] == 1
                assert timings["total_ms"] >= timings["ttft_ms_first_field"]
                assert timings["per_call"][0]["output_tokens"] == 42
                assert timings["per_call"][0]["estimated"] is False

    assert seen_fields == ["objective", "novelty"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_missing_fields_rerun_per_field_and_transient_retry_fallback(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'miss.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_miss", title="Miss", abstract="Abs."))
        await db.commit()

    # 1. Partial batch returns only objective; novelty re-run once via per-field
    per_field_calls = 0

    class _PartialProv:
        async def stream_chat_ex(self, messages, model=None, temperature=0.2, **kwargs):
            yield '{"objective": {"summary": "Obj.", "detail": "- Obj [p.1 · Abstract]."}'  # truncated

        async def complete_ex(self, messages, model=None, temperature=0.2, **kwargs):
            nonlocal per_field_calls
            per_field_calls += 1
            return json.dumps({"summary": "Nov.", "detail": "- Nov [p.1 · Abstract]."}), None

    async with factory() as db:
        evs = [
            ev async for ev in svc.analyze_paper_stream(
                db=db,
                canonical_id="p_miss",
                paper_title="Miss",
                abstract_text="Abs.",
                fields=["objective", "novelty"],
                force=True,
                provider_id="agy",
                model_name="m",
                provider=_PartialProv(),
                retriever=MagicMock(),
                mode="single",
            )
        ]
    assert per_field_calls == 1
    assert evs[-1][1]["status"] == "completed"
    assert evs[-1][1]["fields_done"] == 2

    # 2. Transient whole-call error retries once then falls back to per-field
    stream_attempts = 0
    fallback_calls = 0

    class _TransientProv:
        async def stream_chat_ex(self, messages, model=None, temperature=0.2, **kwargs):
            nonlocal stream_attempts
            stream_attempts += 1
            raise RuntimeError("503 temporary outage")
            yield  # pragma: no cover

        async def complete_ex(self, messages, model=None, temperature=0.2, **kwargs):
            nonlocal fallback_calls
            fallback_calls += 1
            user_txt = messages[-1].content
            if "Return JSON object with ONLY these keys" in user_txt:
                raise RuntimeError("503 temporary outage")
            return json.dumps({"summary": "Recovered.", "detail": "- OK [p.1 · Abstract]."}), None

    async with factory() as db:
        evs2 = [
            ev async for ev in svc.analyze_paper_stream(
                db=db,
                canonical_id="p_miss",
                paper_title="Miss",
                abstract_text="Abs.",
                fields=["objective", "novelty"],
                force=True,
                provider_id="agy",
                model_name="m",
                provider=_TransientProv(),
                retriever=MagicMock(),
                mode="single",
                transient_retry_delay_s=0.01,
            )
        ]
    assert stream_attempts == 2
    assert fallback_calls == 2
    assert evs2[-1][1]["status"] == "completed"

    # 3. Fatal bad_key aborts immediately
    class _BadKeyProv:
        async def stream_chat_ex(self, messages, model=None, temperature=0.2, **kwargs):
            raise ProviderAuthenticationError("401 bad key")
            yield  # pragma: no cover

    async with factory() as db:
        evs3 = [
            ev async for ev in svc.analyze_paper_stream(
                db=db,
                canonical_id="p_miss",
                paper_title="Miss",
                abstract_text="Abs.",
                fields=["objective", "novelty"],
                force=True,
                provider_id="groq",
                model_name="m",
                provider=_BadKeyProv(),
                retriever=MagicMock(),
                mode="single",
            )
        ]
    assert any(n == "error" and p["code"] == "bad_key" for n, p in evs3)
    assert evs3[-1][1]["status"] == "error"
    await engine.dispose()


@pytest.mark.asyncio
async def test_citation_validation_on_batched_output_and_invalid_empty(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cit.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_cit", title="Cit", abstract="Abs."))
        await db.commit()

    class _CitProv:
        async def stream_chat_ex(self, messages, model=None, temperature=0.2, **kwargs):
            yield json.dumps({
                "objective": {"summary": "S.", "detail": "- Valid [p.1 · Abstract] and fake [p.99]."},
                "novelty": {"summary": "", "detail": ""},
            })

        async def complete_ex(self, messages, model=None, temperature=0.2, **kwargs):
            return json.dumps({"summary": "", "detail": ""}), None

    async with factory() as db:
        evs = [
            ev async for ev in svc.analyze_paper_stream(
                db=db,
                canonical_id="p_cit",
                paper_title="Cit",
                abstract_text="Abs.",
                fields=["objective", "novelty"],
                force=True,
                provider_id="agy",
                model_name="m",
                provider=_CitProv(),
                retriever=MagicMock(),
                mode="single",
            )
        ]
    by_key = {p["key"]: p for n, p in evs if n == "field"}
    assert "[p.1 · Abstract]" in by_key["objective"]["detail"]
    assert "[p.99]" not in by_key["objective"]["detail"]
    assert by_key["novelty"]["status"] == "failed"
    assert by_key["novelty"]["error_code"] == "empty_output"
    await engine.dispose()


@pytest.mark.asyncio
async def test_per_provider_limiter_limits_fifo_and_env_override(monkeypatch):
    assert svc.get_provider_concurrency_limit("groq") == 4
    assert svc.get_provider_concurrency_limit("agy") == 2
    assert svc.get_provider_concurrency_limit("ollama") == 1
    assert svc.get_provider_concurrency_limit("vllm") == 1
    monkeypatch.setenv("ANALYSIS_CONCURRENCY_OLLAMA", "3")
    assert svc.get_provider_concurrency_limit("ollama") == 3
    monkeypatch.delenv("ANALYSIS_CONCURRENCY_OLLAMA")

    # FIFO ordering check on limit=1
    lim = svc._ProviderLimiter(1)
    await lim.acquire()
    order = []

    async def _waiter(label):
        q_ms = await lim.acquire()
        order.append((label, q_ms))
        await asyncio.sleep(0.01)
        lim.release()

    t1 = asyncio.create_task(_waiter("first"))
    await asyncio.sleep(0.005)
    t2 = asyncio.create_task(_waiter("second"))
    await asyncio.sleep(0.005)
    t3 = asyncio.create_task(_waiter("third"))
    await asyncio.sleep(0.005)
    lim.release()
    await asyncio.gather(t1, t2, t3)
    assert [label for label, _ in order] == ["first", "second", "third"]
    assert all(q_ms >= 0.0 for _, q_ms in order)
    assert order[1][1] > 0.0


@pytest.mark.asyncio
async def test_invalid_mode_returns_400_and_per_field_override_works(tmp_path):
    app, engine, factory = _make_app(tmp_path)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_mode", title="Mode", abstract="Abs."))
        await db.commit()

    calls = 0

    async def _fake_complete_ex(messages, model=None, temperature=0.2, max_tokens=700):
        nonlocal calls
        calls += 1
        return json.dumps({"summary": "S.", "detail": "- D [p.1 · Abstract]."}), None

    prov = MagicMock()
    prov.complete_ex = _fake_complete_ex

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        with patch("src.api.routes_chat._resolve_chat_provider", AsyncMock(return_value=("agy", "m", prov))):
            r_bad = await ac.post("/api/v1/papers/p_mode/analysis", json={"mode": "bogus"})
            assert r_bad.status_code == 400

            r_pf = await ac.post("/api/v1/papers/p_mode/analysis", json={"mode": "per_field", "fields": ["objective", "novelty"], "force": True})
            assert r_pf.status_code == 200
            assert calls == 2

    await engine.dispose()
