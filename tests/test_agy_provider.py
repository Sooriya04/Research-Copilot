from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from antigravity_sdk import (
    AsyncAntigravity,
    AuthenticationError as AgyAuthenticationError,
    BinaryNotFoundError as AgyBinaryNotFoundError,
    ProcessTimeoutError as AgyProcessTimeoutError,
    RateLimitError as AgyRateLimitError,
)
from httpx import ASGITransport, AsyncClient

from src.api.app import app
from src.providers.agy import AgyProvider, DEFAULT_AGY_MODEL, FALLBACK_AGY_MODELS
from src.providers.base import (
    ChatMessage,
    ProviderAuthenticationError,
    ProviderUnavailableException,
    RateLimitError as ProviderRateLimitError,
)
from src.providers.factory import get_llm_provider


@pytest.mark.asyncio
async def test_agy_provider_complete_and_json_mode():
    mock_client = AsyncMock()
    mock_client.chat.return_value = SimpleNamespace(text='{"ok": true}')

    provider = AgyProvider(model="gemini-4-hydrogen-medium")
    provider._client = mock_client

    out = await provider.complete(
        [
            ChatMessage(role="system", content="Be concise."),
            ChatMessage(role="user", content="Return status"),
        ],
        json_mode=True,
    )

    assert out == '{"ok": true}'
    call_kwargs = mock_client.chat.call_args.kwargs
    assert call_kwargs["model"] == "gemini-4-hydrogen-medium"
    assert "[System]\nBe concise." in call_kwargs["prompt"]
    assert "Return status" in call_kwargs["prompt"]
    assert "Respond with valid JSON only." in call_kwargs["prompt"]


@pytest.mark.asyncio
async def test_agy_provider_stream_chat():
    async def fake_stream(**kwargs):
        for chunk in ("hello ", "", "world"):
            yield chunk

    mock_client = SimpleNamespace(stream=fake_stream)
    provider = AgyProvider()
    provider._client = mock_client

    chunks = [c async for c in provider.stream_chat([ChatMessage(role="user", content="hi")])]
    assert chunks == ["hello ", "world"]


@pytest.mark.asyncio
async def test_agy_provider_error_mapping():
    provider = AgyProvider()

    mock_rate = AsyncMock()
    mock_rate.chat.side_effect = AgyRateLimitError("rate limited", returncode=1)
    provider._client = mock_rate
    with pytest.raises(ProviderRateLimitError):
        await provider.complete([ChatMessage(role="user", content="hi")])

    mock_auth = AsyncMock()
    mock_auth.chat.side_effect = AgyAuthenticationError("not logged in", returncode=1)
    provider._client = mock_auth
    with pytest.raises(ProviderAuthenticationError):
        await provider.complete([ChatMessage(role="user", content="hi")])

    mock_bin = AsyncMock()
    mock_bin.chat.side_effect = AgyBinaryNotFoundError("agy not found")
    provider._client = mock_bin
    with pytest.raises(ProviderUnavailableException):
        await provider.complete([ChatMessage(role="user", content="hi")])


@pytest.mark.asyncio
async def test_agy_provider_test_connection(tmp_path):
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n")
    provider = AgyProvider(agy_path=str(fake_agy))
    mock_client = AsyncMock()
    mock_client.list_models.return_value = ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"]
    provider._client = mock_client

    res = await provider.test_connection()
    assert res["success"] is True
    assert res["model"] == DEFAULT_AGY_MODEL
    assert res["models"] == ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"]

    missing = AgyProvider(agy_path="nonexistent-agy-binary-xyz")
    res_missing = await missing.test_connection()
    assert res_missing["success"] is False
    assert "not found" in res_missing["error"]

    missing_abs = AgyProvider(agy_path=str(tmp_path / "missing-agy"))
    res_missing_abs = await missing_abs.test_connection()
    assert res_missing_abs["success"] is False
    assert "not found" in res_missing_abs["error"]


def test_factory_resolves_agy_and_alias():
    p1 = get_llm_provider("agy", model="gemini-4-hydrogen-high")
    p2 = get_llm_provider("antigravity")
    assert isinstance(p1, AgyProvider)
    assert p1.default_model == "gemini-4-hydrogen-high"
    assert isinstance(p2, AgyProvider)


@pytest.mark.asyncio
async def test_settings_test_connection_agy_route():
    with patch(
        "src.providers.agy.AgyProvider.test_connection",
        new=AsyncMock(return_value={"success": True, "latency_ms": 12.5, "model": DEFAULT_AGY_MODEL, "models": [DEFAULT_AGY_MODEL]}),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/v1/settings/test-connection", json={"provider_id": "agy"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert data["provider_id"] == "agy"


def test_factory_hydrogen_model_does_not_hijack_to_gemini(monkeypatch):
    from src.core.config import settings

    monkeypatch.setattr(settings, "default_llm_provider", "agy")
    prov = get_llm_provider(model="gemini-4-hydrogen-medium")
    assert isinstance(prov, AgyProvider)
    assert prov.default_model == "gemini-4-hydrogen-medium"


@pytest.mark.asyncio
async def test_chat_endpoint_routes_to_agy():
    with patch(
        "src.providers.agy.AgyProvider.complete",
        new=AsyncMock(return_value="agy-chat-ok"),
    ) as mock_complete:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/chat/message",
                json={
                    "messages": [{"role": "user", "content": "Summarize attention"}],
                    "provider": "agy",
                    "model": "gemini-4-hydrogen-medium",
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["response"] == "agy-chat-ok"
            assert mock_complete.await_count == 1


@pytest.mark.asyncio
async def test_rag_service_routes_to_agy(monkeypatch):
    from unittest.mock import MagicMock
    from src.core.config import settings
    from src.rag.service import PaperRAGService

    monkeypatch.setattr(settings, "default_llm_provider", "agy")

    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = [
        {
            "chunk_id": "c1",
            "page_number": 2,
            "section": "Method",
            "content": "Sparse attention reduces complexity.",
            "score": 0.9,
            "retrieval_source": "sqlite",
            "fetch_latency_ms": 1.0,
        }
    ]
    mock_ingestion = AsyncMock()
    mock_ingestion.ensure_paper_indexed.return_value = True
    mock_router = MagicMock()
    mock_router.route_query.return_value = "hybrid"
    mock_router.decide_external_search.return_value = (False, "mode: paper")
    mock_router.should_search_external.return_value = False

    svc = PaperRAGService(
        retriever=mock_retriever,
        ingestion_service=mock_ingestion,
        query_router=mock_router,
        active_cache=MagicMock(is_cached=AsyncMock(return_value=True), get_paper=AsyncMock(return_value=None)),
        searqon_client=AsyncMock(),
    )

    with patch(
        "src.providers.agy.AgyProvider.complete",
        new=AsyncMock(return_value="RAG grounded via agy [p.2]."),
    ) as mock_complete:
        res = await svc.answer_question(
            paper_id="1706.03762",
            question="How does sparse attention help?",
            mode="local_only",
            db=AsyncMock(),
            llm_model="gemini-4-hydrogen-medium",
        )
        assert res.status == "success"
        assert "RAG grounded via agy" in res.answer
        assert mock_complete.await_count == 1


@pytest.mark.asyncio
async def test_novelty_orchestrator_resolves_agy():
    from src.novelty.provider_orchestrator import ProviderOrchestrator

    orch = ProviderOrchestrator()
    prov, name, model = await orch.resolve(provider_name="agy", model="gemini-4-hydrogen-medium")
    assert isinstance(prov, AgyProvider)
    assert name == "agy"
    assert model == "gemini-4-hydrogen-medium"


@pytest.mark.asyncio
async def test_novelty_routes_include_and_test_agy():
    from src.core.provider_settings import invalidate_provider_credentials_cache

    invalidate_provider_credentials_cache("agy")
    try:
        with patch("src.core.provider_settings.get_saved_provider_config", new=AsyncMock(return_value=None)):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                status_resp = await client.get("/api/v1/novelty/providers-status")
                assert status_resp.status_code == 200
                providers = status_resp.json()["providers"]
                assert "agy" in providers
                assert providers["agy"]["default_model"] == "gemini-4-hydrogen-medium"

                with patch(
                    "src.providers.agy.AgyProvider.test_connection",
                    new=AsyncMock(return_value={"success": True, "latency_ms": 5.0, "model": DEFAULT_AGY_MODEL, "models": [DEFAULT_AGY_MODEL]}),
                ):
                    probe_resp = await client.post("/api/v1/settings/test-connection", json={"provider_id": "agy"})
                    assert probe_resp.status_code == 200
                    data = probe_resp.json()
                    assert data["success"] is True
                    assert data["provider_id"] == "agy"
    finally:
        invalidate_provider_credentials_cache("agy")


def test_agy_provider_instantiates_real_async_antigravity_client(tmp_path):
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n")
    provider = AgyProvider(
        model="gemini-4-hydrogen-high",
        agy_path=str(fake_agy),
        cwd=str(tmp_path),
    )
    client = provider._get_client()
    assert isinstance(client, AsyncAntigravity)
    assert client.default_model == "gemini-4-hydrogen-high"
    assert client.default_cwd == str(tmp_path)
    assert client.agy_path == str(fake_agy)
    assert provider.model == "gemini-4-hydrogen-high"
    assert provider.provider_name == "agy"


@pytest.mark.asyncio
async def test_agy_provider_timeout_and_list_models_fallback():
    import asyncio

    provider = AgyProvider(timeout=0.05)

    async def slow_chat(**kwargs):
        await asyncio.sleep(0.5)
        return SimpleNamespace(text="late")

    mock_client = SimpleNamespace(chat=slow_chat, list_models=AsyncMock(side_effect=RuntimeError("cli failed")))
    provider._client = mock_client

    with pytest.raises(ProviderUnavailableException):
        await provider.complete([ChatMessage(role="user", content="hi")])

    models = await provider.list_models()
    assert models == FALLBACK_AGY_MODELS

    mock_timeout = AsyncMock()
    mock_timeout.chat.side_effect = AgyProcessTimeoutError("timed out", timeout_seconds=1.0)
    provider._client = mock_timeout
    with pytest.raises(ProviderUnavailableException):
        await provider.complete([ChatMessage(role="user", content="hi")])


@pytest.mark.asyncio
async def test_chat_endpoint_uses_default_llm_provider_agy(monkeypatch):
    from src.core.config import settings

    monkeypatch.setattr(settings, "default_llm_provider", "agy")
    with patch(
        "src.providers.agy.AgyProvider.complete",
        new=AsyncMock(return_value="default-agy-chat-ok"),
    ) as mock_complete:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/chat/message",
                json={"messages": [{"role": "user", "content": "Hello without explicit provider"}]},
            )
            assert resp.status_code == 200
            assert resp.json()["response"] == "default-agy-chat-ok"
            assert mock_complete.await_count == 1


@pytest.mark.asyncio
async def test_graph_synthesizer_preserves_agy_without_api_key():
    from src.graph.synthesizer import GraphSynthesizer

    synth = GraphSynthesizer()
    prov, p_name, eff_model = await synth._resolve_llm_provider(
        provider_name="agy",
        model="gemini-4-hydrogen-high",
    )
    assert isinstance(prov, AgyProvider)
    assert p_name == "agy"
    assert eff_model == "gemini-4-hydrogen-high"
