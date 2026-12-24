"""Tests for Task 10a: POST /api/v1/chat/messages/{message_id}/suggestions and src/chat/suggestions.py."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.routes_chat import router as chat_router
from src.chat import suggestions as sug_mod
from src.core.database import Base, get_db
from src.core.models import ChatMessageModel, ChatThreadModel
from src.providers.base import ProviderAuthenticationError, RateLimitError


def _make_test_app(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'sug.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    app = FastAPI()
    app.include_router(chat_router)

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return app, engine, factory


def _long_answer(extra: str = "") -> str:
    return (
        "Transformers replace recurrence with multi-head self-attention, enabling parallel "
        "sequence processing across layers while achieving strong benchmark results on WMT14. "
        + extra
    )


@pytest.fixture(autouse=True)
def _reset_sug():
    sug_mod.reset_suggestions_state()
    yield
    sug_mod.reset_suggestions_state()


def test_parse_and_normalize_suggestions_cases():
    # JSON array happy path
    items, ok = sug_mod.parse_and_normalize_suggestions(
        json.dumps([
            "What is the complexity of self-attention?",
            "How does it compare to RNNs?",
            "What are the main limitations?",
        ]),
        "Explain transformers",
        3,
    )
    assert ok is True
    assert len(items) == 3

    # Code-fenced JSON
    fenced = "```json\n[\"1. How does scaling work?\", \"- What datasets were tested?\"]\n```"
    items2, ok2 = sug_mod.parse_and_normalize_suggestions(fenced, "Overview?", 3)
    assert ok2 is True
    assert items2 == ["How does scaling work?", "What datasets were tested?"]

    # Line-separated fallback + junk filtering + near-duplicate removal + case-insensitive dedupe
    lines = "\n".join([
        "Here are some follow-ups:",
        "1. Explain transformers in detail?",  # near-dup of user question
        "2. How is positional encoding implemented?",
        "2. how is positional encoding implemented?",  # dup
        "ok",  # junk
        "x" * 150 + "?",  # too long
        "3. What memory bottlenecks appear at 128k context?",
    ])
    items3, ok3 = sug_mod.parse_and_normalize_suggestions(lines, "Explain transformers in detail", 3)
    assert ok3 is True
    assert items3 == [
        "How is positional encoding implemented?",
        "What memory bottlenecks appear at 128k context?",
    ]


def test_prompt_truncates_dedupes_and_requests_language_match():
    titles = sug_mod.extract_cited_paper_titles([
        {"paper_title": "Attention Is All You Need"},
        {"paper_title": "attention is all you need"},
        {"paper_title": "BERT"},
        {"paper_title": "GPT-2"},
        {"paper_title": "T5"},
        {"paper_title": "Extra Ignored"},
    ])
    assert titles == ["Attention Is All You Need", "BERT", "GPT-2", "T5"]

    msgs = sug_mod.build_suggestion_prompt(
        "Comment fonctionne l'attention?",
        "A" * 9000,
        titles,
        3,
    )
    assert "Match the language" in msgs[0].content
    assert "Comment fonctionne l'attention?" in msgs[1].content
    assert "Attention Is All You Need" in msgs[1].content
    assert len(msgs[1].content) < 6500  # answer truncated to 6000 chars


@pytest.mark.asyncio
async def test_endpoint_404_400_and_skip_rules(tmp_path):
    app, engine, factory = _make_test_app(tmp_path)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(ChatThreadModel(id="t1", title="T1"))
        u_msg = ChatMessageModel(thread_id="t1", role="user", content="Hello")
        empty_a = ChatMessageModel(thread_id="t1", role="assistant", content="   ")
        short_a = ChatMessageModel(thread_id="t1", role="assistant", content="Too short.")
        guard_a = ChatMessageModel(
            thread_id="t1",
            role="assistant",
            content="I couldn't find enough information about this in the paper. " + "x" * 60,
        )
        partial_a = ChatMessageModel(
            thread_id="t1",
            role="assistant",
            content=_long_answer(),
            mode="paper_partial",
        )
        db.add_all([u_msg, empty_a, short_a, guard_a, partial_a])
        await db.commit()
        ids = (u_msg.id, empty_a.id, short_a.id, guard_a.id, partial_a.id)

    mock_resolve = AsyncMock()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        with patch("src.api.routes_chat._resolve_chat_provider", mock_resolve):
            assert (await ac.post("/api/v1/chat/messages/9999/suggestions")).status_code == 404
            assert (await ac.post(f"/api/v1/chat/messages/{ids[0]}/suggestions")).status_code == 400
            assert (await ac.post(f"/api/v1/chat/messages/{ids[1]}/suggestions")).status_code == 400

            for skip_id in ids[2:]:
                r = await ac.post(f"/api/v1/chat/messages/{skip_id}/suggestions")
                assert r.status_code == 200
                assert r.json() == {"suggestions": [], "source": "fallback", "error": None}
            assert mock_resolve.call_count == 0

    await engine.dispose()


@pytest.mark.asyncio
async def test_endpoint_happy_path_cache_default_provider_and_errors(tmp_path):
    app, engine, factory = _make_test_app(tmp_path)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(ChatThreadModel(id="t1", title="T1"))
        db.add(ChatMessageModel(thread_id="t1", role="user", content="How does attention scale?"))
        a_msg = ChatMessageModel(
            thread_id="t1",
            role="assistant",
            content=_long_answer(),
            citations_json=[{"paper_title": "Attention Is All You Need"}],
            provider="groq",
            model="llama-3.3-70b-versatile",
        )
        db.add(a_msg)
        await db.commit()
        aid = a_msg.id

    fake_provider = MagicMock()
    fake_provider.complete = AsyncMock(
        return_value=json.dumps([
            "What is the memory cost at long sequences?",
            "How does FlashAttention reduce HBM traffic?",
            "Does this improve low-resource translation?",
        ])
    )
    mock_resolve = AsyncMock(return_value=("groq", "llama-3.3-70b-versatile", fake_provider))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        with patch("src.api.routes_chat._resolve_chat_provider", mock_resolve):
            r1 = await ac.post(f"/api/v1/chat/messages/{aid}/suggestions")
            assert r1.status_code == 200
            b1 = r1.json()
            assert b1["source"] == "llm"
            assert b1["error"] is None
            assert len(b1["suggestions"]) == 3
            # Defaulted from message row
            mock_resolve.assert_called_with("groq", "llama-3.3-70b-versatile")
            # Cache hit -> zero additional provider calls
            r2 = await ac.post(f"/api/v1/chat/messages/{aid}/suggestions")
            assert r2.status_code == 200
            assert r2.json()["source"] == "cache"
            assert fake_provider.complete.call_count == 1

    # Provider error cases -> always 200 with fallback templates + classified error code
    for exc, expected_code in (
        (ProviderAuthenticationError("401 bad key"), "bad_key"),
        (RateLimitError("429 too many"), "rate_limited"),
        (asyncio.TimeoutError(), "timeout"),
    ):
        sug_mod.reset_suggestions_state()
        err_provider = MagicMock()
        err_provider.complete = AsyncMock(side_effect=exc)
        res = await sug_mod.generate_suggestions(
            message_id=10,
            answer_content=_long_answer(),
            answer_mode="paper",
            citations=[{"paper_title": "Attention Is All You Need"}],
            last_user_question="How does attention scale?",
            count=3,
            provider_id="groq",
            model_name="llama-3.3-70b-versatile",
            provider=err_provider,
            timeout_seconds=0.05,
        )
        assert res["source"] == "fallback"
        assert res["error"]["code"] == expected_code
        assert len(res["suggestions"]) == 2
        assert "Attention Is All You Need" in res["suggestions"][0]

    # Parse failure -> fallback + provider_error
    sug_mod.reset_suggestions_state()
    bad_parse_provider = MagicMock()
    bad_parse_provider.complete = AsyncMock(return_value="ok")
    res_p = await sug_mod.generate_suggestions(
        message_id=11,
        answer_content=_long_answer(),
        answer_mode="paper",
        citations=[],
        last_user_question="Test?",
        count=3,
        provider_id="agy",
        model_name="gemini-4-hydrogen-medium",
        provider=bad_parse_provider,
    )
    assert res_p["source"] == "fallback"
    assert res_p["suggestions"] == []
    assert res_p["error"]["code"] == "provider_error"

    await engine.dispose()


@pytest.mark.asyncio
async def test_single_flight_and_rate_guard():
    call_count = 0

    async def _slow_complete(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return json.dumps(["Question one?", "Question two?"])

    prov = MagicMock()
    prov.complete = _slow_complete

    # 5 concurrent calls for same message id -> 1 provider call
    results = await asyncio.gather(*[
        sug_mod.generate_suggestions(
            message_id=42,
            answer_content=_long_answer(),
            answer_mode="paper",
            citations=[],
            last_user_question="Q?",
            count=2,
            provider_id="groq",
            model_name="m",
            provider=prov,
        )
        for _ in range(5)
    ])
    assert call_count == 1
    assert any(r["source"] == "llm" for r in results)
    assert any(r["source"] == "cache" for r in results)

    # Rate guard: immediate call for a DIFFERENT message id hits rate_limited
    r_rate = await sug_mod.generate_suggestions(
        message_id=43,
        answer_content=_long_answer(),
        answer_mode="paper",
        citations=[],
        last_user_question="Q2?",
        count=2,
        provider_id="groq",
        model_name="m",
        provider=prov,
    )
    assert r_rate["source"] == "fallback"
    assert r_rate["error"]["code"] == "rate_limited"
    assert call_count == 1


@pytest.mark.asyncio
async def test_context_too_large_does_not_burn_rate_limit_slot(monkeypatch):
    prov = MagicMock()
    prov.complete = AsyncMock(return_value=json.dumps(["Follow-up A?", "Follow-up B?"]))

    # First call fails fit_messages() with context_too_large
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "100")
    r_big = await sug_mod.generate_suggestions(
        message_id=101,
        answer_content=_long_answer("x" * 2000),
        answer_mode="paper",
        citations=[],
        last_user_question="Q big?",
        count=2,
        provider_id="groq",
        model_name="m",
        provider=prov,
    )
    assert r_big["source"] == "fallback"
    assert r_big["error"]["code"] == "context_too_large"
    assert prov.complete.call_count == 0

    # Immediate next call with normal window must NOT be rate-limited
    monkeypatch.delenv("CHAT_CONTEXT_WINDOW_OVERRIDE", raising=False)
    r_ok = await sug_mod.generate_suggestions(
        message_id=102,
        answer_content=_long_answer(),
        answer_mode="paper",
        citations=[],
        last_user_question="Q ok?",
        count=2,
        provider_id="groq",
        model_name="m",
        provider=prov,
    )
    assert r_ok["source"] == "llm"
    assert r_ok["error"] is None
    assert prov.complete.call_count == 1


@pytest.mark.asyncio
async def test_cache_and_message_locks_are_bounded_and_pruned(monkeypatch):
    import time
    # Expired cache entry is pruned on read and write, and size is capped
    monkeypatch.setattr(sug_mod, "MAX_SUGGESTION_CACHE_ENTRIES", 3)
    expired_ts = time.monotonic() - sug_mod.SUGGESTION_CACHE_TTL_SECONDS - 10.0
    sug_mod._SUGGESTION_CACHE[(1, 2, "old")] = (expired_ts, ["Stale?"])
    assert sug_mod._cache_get((1, 2, "old")) is None
    assert (1, 2, "old") not in sug_mod._SUGGESTION_CACHE

    sug_mod._SUGGESTION_CACHE[(2, 2, "exp")] = (expired_ts, ["Expired?"])
    for idx in range(5):
        sug_mod._cache_set((10 + idx, 2, f"h{idx}"), [f"Q{idx}?"])
    assert (2, 2, "exp") not in sug_mod._SUGGESTION_CACHE
    assert len(sug_mod._SUGGESTION_CACHE) == 3

    # Idle message locks are popped after concurrent single-flight calls complete
    prov = MagicMock()
    prov.complete = AsyncMock(return_value=json.dumps(["Next A?", "Next B?"]))
    await asyncio.gather(*[
        sug_mod.generate_suggestions(
            message_id=77,
            answer_content=_long_answer(),
            answer_mode="paper",
            citations=[],
            last_user_question="Q?",
            count=2,
            provider_id="groq",
            model_name="m",
            provider=prov,
        )
        for _ in range(3)
    ])
    assert sug_mod._MESSAGE_LOCKS == {}
    assert sug_mod._MESSAGE_LOCK_WAITERS == {}
