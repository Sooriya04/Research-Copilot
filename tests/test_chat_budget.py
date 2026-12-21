"""Tests for Task 8a: token budgeting, generation params, custom instructions, and request limits."""

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.chat import budget as budget_mod
from src.chat.errors import ChatError, ChatErrorCode
from src.chat.limits import MAX_MESSAGE_CONTENT_CHARS, MAX_MESSAGES_COUNT, MAX_WORKSPACE_MEMORIES_CHARS
from src.core.database import Base, get_db, migrate_sqlite_columns
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.providers.agy import AgyProvider
from src.providers.base import BaseLLMProvider, ChatMessage, Usage
from src.providers.groq import GroqProvider
from src.providers.llm import LocalOllamaProvider
from src.rag.context_builder import CUSTOM_INSTRUCTIONS_HEADER, ContextBuilder
from src.rag.retriever import HybridRetriever
from src.rag.service import PaperRAGService


def _parse_sse(raw_text: str):
    events = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


@pytest_asyncio.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "chat_budget.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    app = FastAPI()
    app.include_router(routes_chat.router)

    async def override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, factory, db_file
    await engine.dispose()


def test_count_tokens_tiktoken_and_fallback(monkeypatch):
    budget_mod._cached_encoder = budget_mod._ENCODER_UNSET
    n_tok = budget_mod.count_tokens("Attention is all you need for sequence modeling.")
    assert 5 <= n_tok <= 20

    # Force fallback path (no tiktoken)
    monkeypatch.setattr(budget_mod, "_cached_encoder", None)
    n_fallback = budget_mod.count_tokens("Attention is all you need for sequence modeling.")
    assert n_fallback == 12  # ceil(48 / 4)
    assert budget_mod.count_tokens("") == 0

    # Usage estimation consistency uses count_tokens
    usage = routes_chat._finalize_usage(
        [ChatMessage(role="user", content="hello world!")],
        "reply text!!",
        None,
        latency_ms=10,
    )
    assert usage["prompt_tokens"] == budget_mod.count_tokens("hello world!")
    assert usage["completion_tokens"] == budget_mod.count_tokens("reply text!!")
    assert usage["estimated"] is True

    budget_mod._cached_encoder = budget_mod._ENCODER_UNSET


def test_fit_messages_pairs_evidence_and_context_too_large():
    sys_msg = ChatMessage(role="system", content="System rules.")
    h1 = ChatMessage(role="user", content="Turn 1 " + ("word " * 30))
    h2 = ChatMessage(role="assistant", content="Reply 1 " + ("word " * 30))
    h3 = ChatMessage(role="user", content="Turn 2 " + ("word " * 30))
    h4 = ChatMessage(role="assistant", content="Reply 2 " + ("word " * 30))
    final_q = ChatMessage(role="user", content="Final question?")

    # 1. No-op when it fits
    fitted, rep = budget_mod.fit_messages([sys_msg, h1, h2, final_q], window=8192, reserve_output=512)
    assert len(fitted) == 4
    assert rep["history_dropped"] == 0
    assert rep["sources_dropped"] == 0

    # 2. Drops oldest user+assistant pair first, never system or final user
    fitted2, rep2 = budget_mod.fit_messages(
        [sys_msg, h1, h2, h3, h4, final_q],
        window=420,
        reserve_output=64,
    )
    assert rep2["history_dropped"] == 2
    assert fitted2[0].role == "system"
    assert fitted2[-1].content == "Final question?"
    assert len(fitted2) == 4  # sys + h3 + h4 + final_q

    # 3. Evidence trimming drops trailing --- SOURCE n --- blocks and keeps question
    cb = ContextBuilder()
    chunks = [
        {"chunk_id": f"c{i}", "page_number": i, "section": "Sec", "content": ("alpha " * 60)}
        for i in range(1, 5)
    ]
    rag_msgs = cb.build_context("What is the main finding?", chunks, paper_title="Test")
    fitted_rag, rep_rag = budget_mod.fit_messages(rag_msgs, window=720, reserve_output=128)
    assert rep_rag["sources_dropped"] >= 1
    assert "Question: What is the main finding?" in fitted_rag[-1].content
    assert "--- SOURCE 4 ---" not in fitted_rag[-1].content
    assert "--- SOURCE 1 ---" in fitted_rag[-1].content

    # 4. Raises context_too_large (413) when impossible
    huge_q = ChatMessage(role="user", content="word " * 1000)
    with pytest.raises(ChatError) as exc_info:
        budget_mod.fit_messages([sys_msg, huge_q], window=400, reserve_output=64)
    assert exc_info.value.code == ChatErrorCode.context_too_large
    assert exc_info.value.http_status == 413


@pytest.mark.asyncio
async def test_pipeline_trims_60_message_thread_non_rag_and_rag_sources(client_and_db, monkeypatch):
    client, factory, _ = client_and_db
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "700")

    captured_prompts = []

    class SmallWindowProvider(BaseLLMProvider):
        async def complete(self, messages, model=None, temperature=0.7, **kwargs):
            return "ok"

        async def stream_chat(self, messages, model=None, temperature=0.7, **kwargs):
            captured_prompts.append(messages)
            yield "ok"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: SmallWindowProvider())

    # A. Non-RAG 60-message thread trims old history & emits trimming status + done.context
    msgs = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i} " + ("detail " * 8)}
        for i in range(59)
    ]
    msgs.append({"role": "user", "content": "Latest question?"})

    resp = await client.post("/api/v1/chat/stream", json={"messages": msgs})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    trim_ev = next((d for e, d in events if e == "status" and d.get("stage") == "trimming"), None)
    assert trim_ev is not None
    assert "older messages" in trim_ev["message"]
    done_ev = next(d for e, d in events if e == "done")
    assert done_ev["context"]["history_dropped"] > 0
    assert done_ev["context"]["window"] == 700
    assert len(captured_prompts[0]) < 60
    assert captured_prompts[0][-1].content == "Latest question?"

    # B. RAG path trims trailing sources and removes dropped sources from sources event
    async with factory() as session:
        session.add(PaperDocumentModel(id="p_trim", title="Trim Paper", page_count=4))
        for i in range(1, 5):
            session.add(
                PaperChunkModel(
                    id=f"p_trim_c{i}",
                    paper_id="p_trim",
                    chunk_index=i - 1,
                    content=f"sparse attention chunk {i} " + ("token " * 55),
                    page_number=i,
                    section="Methods",
                    token_count=60,
                    embedding_json=[1.0, 0.0],
                )
            )
        await session.commit()

    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    svc = PaperRAGService(
        retriever=HybridRetriever(embedding_provider=embed_mock, active_cache=False),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )
    monkeypatch.setattr(routes_chat, "rag_service", svc)

    resp_rag = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_id": "p_trim",
            "mode": "paper",
            "messages": [{"role": "user", "content": "Explain sparse attention"}],
        },
    )
    assert resp_rag.status_code == 200
    rag_events = _parse_sse(resp_rag.text)
    rag_trim = next((d for e, d in rag_events if e == "status" and d.get("stage") == "trimming"), None)
    assert rag_trim is not None and "source" in rag_trim["message"]
    src_ev = next(d for e, d in rag_events if e == "sources")
    done_rag = next(d for e, d in rag_events if e == "done")
    assert done_rag["context"]["sources_dropped"] >= 1
    assert len(src_ev["citations"]) == 4 - done_rag["context"]["sources_dropped"]


@pytest.mark.asyncio
async def test_generation_params_payloads_clamping_ignored_and_validation(client_and_db, monkeypatch):
    client, _, _ = client_and_db

    # 1. OpenAI-compatible (Groq) receives temperature & max_tokens
    seen_groq = []

    class FakeResp:
        status_code = 200
        def json(self):
            return {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}

    class FakeHttpClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None):
            seen_groq.append(json)
            return FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: FakeHttpClient())
    groq = GroqProvider(api_key="test-key", model="llama-3.3-70b-versatile")
    await groq.complete_ex([ChatMessage(role="user", content="hi")], temperature=0.25, max_tokens=200)
    assert seen_groq[0]["temperature"] == 0.25
    assert seen_groq[0]["max_tokens"] == 200

    # 2. Ollama receives options.temperature & options.num_predict
    seen_ollama = []

    class FakeOllamaResp:
        status_code = 200
        def json(self):
            return {"message": {"content": "ok"}, "prompt_eval_count": 3, "eval_count": 1}

    class FakeOllamaClient:
        async def post(self, url, json=None, timeout=None):
            seen_ollama.append(json)
            return FakeOllamaResp()

    ollama = LocalOllamaProvider(base_url="http://localhost:11434", default_model="llama3")
    monkeypatch.setattr(ollama, "_get_client", lambda *a, **kw: FakeOllamaClient())
    await ollama.complete_ex([ChatMessage(role="user", content="hi")], temperature=0.15, max_tokens=150)
    assert seen_ollama[0]["options"]["temperature"] == 0.15
    assert seen_ollama[0]["options"]["num_predict"] == 150

    # 3. Agy records params_ignored and max_tokens clamping in done.params
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "600")
    agy = AgyProvider(model="gemini-4-hydrogen-medium")

    async def fake_stream_ex(messages, model=None, **kwargs):
        yield "agy reply"
        yield Usage(prompt_tokens=10, completion_tokens=2)

    monkeypatch.setattr(agy, "stream_chat_ex", fake_stream_ex)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "gemini-4-hydrogen-medium", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: agy)

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "provider": "agy",
            "temperature": 0.4,
            "max_tokens": 2000,  # exceeds window 600 -> clamped
            "messages": [{"role": "user", "content": "Hello"}],
        },
    )
    events = _parse_sse(resp.text)
    done = next(d for e, d in events if e == "done")
    assert set(done["params"]["params_ignored"]) == {"temperature", "max_tokens"}
    assert done["params"]["max_tokens"] < 2000
    assert done["params"]["max_tokens_clamped"] is True

    # 4. Out-of-range params -> invalid_request
    bad_stream = await client.post(
        "/api/v1/chat/stream",
        json={"temperature": 2.5, "messages": [{"role": "user", "content": "hi"}]},
    )
    bad_evs = _parse_sse(bad_stream.text)
    assert bad_evs[0][0] == "error" and bad_evs[0][1]["code"] == "invalid_request"

    bad_sync = await client.post(
        "/api/v1/chat/message",
        json={"max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert bad_sync.status_code == 400
    assert bad_sync.json()["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_custom_instructions_templates_budget_crud_migration_and_regen(client_and_db, monkeypatch, tmp_path):
    client, _, _ = client_and_db

    # 1. Appended to single-paper and multi-paper ContextBuilder templates (grounding rules first)
    cb = ContextBuilder()
    s_msgs = cb.build_context("q", [], paper_title="P1", custom_instructions="Be concise.")
    assert s_msgs[0].content.index("STRICT GUIDELINES:") < s_msgs[0].content.index(CUSTOM_INSTRUCTIONS_HEADER)
    assert s_msgs[0].content.endswith("Be concise.")

    m_msgs = cb.build_context(
        "q",
        [],
        papers_meta=[{"paper_index": 1, "paper_id": "p1", "paper_title": "A"}, {"paper_index": 2, "paper_id": "p2", "paper_title": "B"}],
        custom_instructions="Focus on ablations.",
    )
    assert m_msgs[0].content.index("STRICT GUIDELINES:") < m_msgs[0].content.index(CUSTOM_INSTRUCTIONS_HEADER)
    assert m_msgs[0].content.endswith("Focus on ablations.")

    # 2. Thread CRUD: create, PATCH set, PATCH clear, >4000 -> 422
    t_resp = await client.post("/api/v1/chat/threads", json={"title": "Custom", "system_prompt": "Cite equations."})
    assert t_resp.status_code == 201
    tid = t_resp.json()["id"]
    assert t_resp.json()["system_prompt"] == "Cite equations."

    over = await client.patch(f"/api/v1/chat/threads/{tid}", json={"system_prompt": "x" * 4001})
    assert over.status_code == 422

    # 3. Non-RAG stream + regenerate + edit include custom instructions and count them in budget
    seen_sys = []

    class CaptureProvider(BaseLLMProvider):
        async def complete(self, messages, model=None, temperature=0.7, **kwargs):
            return "ok"

        async def stream_chat(self, messages, model=None, temperature=0.7, **kwargs):
            seen_sys.append(messages[0].content)
            yield "ok"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CaptureProvider())

    await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert CUSTOM_INSTRUCTIONS_HEADER in seen_sys[0]
    assert seen_sys[0].index("Guidelines:") < seen_sys[0].index(CUSTOM_INSTRUCTIONS_HEADER)
    assert seen_sys[0].endswith("Cite equations.")

    await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert "Cite equations." in seen_sys[-1]

    msgs_page = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()
    user_msg_id = next(m["id"] for m in msgs_page["messages"] if m["role"] == "user")
    await client.put(f"/api/v1/chat/messages/{user_msg_id}", json={"content": "Updated Hi"})
    assert "Cite equations." in seen_sys[-1]

    # Clear custom instructions via PATCH ""
    cleared = await client.patch(f"/api/v1/chat/threads/{tid}", json={"system_prompt": ""})
    assert cleared.status_code == 200
    assert cleared.json()["system_prompt"] is None

    # 4. Migration test on legacy chat_threads table without system_prompt
    legacy_db = tmp_path / "legacy_threads.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute("CREATE TABLE chat_threads (id TEXT PRIMARY KEY, title TEXT NOT NULL)")
    conn.commit()
    migrate_sqlite_columns(SimpleNamespace(connection=conn))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(chat_threads)").fetchall()}
    conn.close()
    assert "system_prompt" in cols


@pytest.mark.asyncio
async def test_request_size_limits_enforced(client_and_db):
    client, _, _ = client_and_db

    # Oversized message content (streaming + non-streaming)
    big_msg = [{"role": "user", "content": "a" * (MAX_MESSAGE_CONTENT_CHARS + 1)}]
    s_big = await client.post("/api/v1/chat/stream", json={"messages": big_msg})
    assert _parse_sse(s_big.text)[0][1]["code"] == "invalid_request"

    r_big = await client.post("/api/v1/chat/message", json={"messages": big_msg})
    assert r_big.status_code == 400
    assert r_big.json()["error"]["code"] == "invalid_request"

    # Too many messages
    many_msgs = [{"role": "user", "content": "hi"} for _ in range(MAX_MESSAGES_COUNT + 1)]
    r_many = await client.post("/api/v1/chat/stream", json={"messages": many_msgs})
    assert _parse_sse(r_many.text)[0][1]["code"] == "invalid_request"

    # Oversized workspace_memories
    big_mem = [{"category": "note", "title": "t", "content": "m" * (MAX_WORKSPACE_MEMORIES_CHARS + 1)}]
    r_mem = await client.post(
        "/api/v1/chat/message",
        json={"messages": [{"role": "user", "content": "hi"}], "workspace_memories": big_mem},
    )
    assert r_mem.status_code == 400
    assert r_mem.json()["error"]["code"] == "invalid_request"
