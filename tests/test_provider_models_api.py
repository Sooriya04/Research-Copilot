"""
tests/test_provider_models_api.py
File use: Tests GET /api/v1/settings/providers/{provider_id}/models for live normalization, static/fallback catalogs, caching, single-flight locking, and key safety.
- test_live_models_normalized_deduped_sorted_default_first: Verifies live catalog deduping, sorting, default-first ordering, and secret exclusion.
- test_cloud_provider_without_key_skips_upstream_and_returns_bad_key_fallback: Verifies cloud provider with no key returns fallback + bad_key without calling list_models.
- test_provider_failures_return_200_fallback_with_classified_error: Verifies timeout, 401, 429, and ConnectError map to fallback + classified error codes.
- test_provider_without_list_models_returns_static_catalog: Verifies Gemini (no list_models) returns curated PROVIDER_STATIC_MODELS with source='static'.
- test_unknown_provider_returns_404: Verifies unknown provider_id returns HTTP 404 unknown_provider.
- test_models_cache_refresh_and_settings_invalidation: Verifies 5m cache hit, ?refresh=true bypass, and POST settings invalidation.
- test_single_flight_concurrent_requests_call_upstream_once: Verifies 5 concurrent requests while cold trigger only 1 list_models() call.
- test_catalog_capped_at_200_with_configured_model_first: Verifies >200 models are capped at 200 with configured model first.
"""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_settings
from src.api.app import app
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base
from src.core.provider_settings import invalidate_provider_credentials_cache
from src.providers.base import ProviderAuthenticationError, RateLimitError
from src.providers.gemini import GeminiFlashLiteProvider


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "provider_models_test.db"
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"timeout": 30.0},
    )
    event.listen(test_engine.sync_engine, "connect", set_sqlite_pragma)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    invalidate_provider_credentials_cache()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        invalidate_provider_credentials_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_live_models_normalized_deduped_sorted_default_first(client_and_db, monkeypatch):
    client, _ = client_and_db
    secret = "gsk_super_secret_key_999"

    class FakeGroq:
        async def list_models(self):
            return ["zeta-model", "alpha-model", "qwen/qwen3.8-27b", "alpha-model"]

    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "groq", "api_key": secret, "base_url": "", "model": "qwen/qwen3.8-27b"}),
    )
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=FakeGroq()))

    resp = await client.get("/api/v1/settings/providers/groq/models")
    assert resp.status_code == 200
    assert secret not in resp.text
    data = resp.json()
    assert data["provider"] == "groq"
    assert data["source"] == "live"
    assert data["error"] is None
    assert [m["id"] for m in data["models"]] == ["qwen/qwen3.8-27b", "alpha-model", "zeta-model"]
    assert data["models"][0]["is_default"] is True
    assert data["models"][1]["is_default"] is False


@pytest.mark.asyncio
async def test_cloud_provider_without_key_skips_upstream_and_returns_bad_key_fallback(client_and_db, monkeypatch):
    client, _ = client_and_db
    get_prov_mock = AsyncMock(side_effect=AssertionError("Upstream must not be called without key"))

    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "groq", "api_key": "", "base_url": "", "model": "qwen/qwen3.8-27b"}),
    )
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", get_prov_mock)

    resp = await client.get("/api/v1/settings/providers/groq/models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["source"] == "fallback"
    assert data["error"]["code"] == "bad_key"
    assert len(data["models"]) == 1
    assert data["models"][0]["id"] == "qwen/qwen3.8-27b"
    get_prov_mock.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_code"),
    [
        ("timeout", "timeout"),
        (lambda: ProviderAuthenticationError("HTTP 401"), "bad_key"),
        (lambda: RateLimitError("HTTP 429"), "rate_limited"),
        (lambda: httpx.ConnectError("Connection refused"), "provider_unavailable"),
    ],
)
async def test_provider_failures_return_200_fallback_with_classified_error(
    client_and_db, monkeypatch, exc_factory, expected_code
):
    client, _ = client_and_db
    monkeypatch.setattr(routes_settings, "PROVIDER_MODELS_TIMEOUT_SECONDS", 0.05)

    class FailingProvider:
        async def list_models(self):
            if exc_factory == "timeout":
                await asyncio.sleep(0.2)
                return []
            raise exc_factory()

    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "openrouter", "api_key": "sk-test-123", "base_url": "", "model": "anthropic/claude-3.5-sonnet"}),
    )
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=FailingProvider()))

    resp = await client.get("/api/v1/settings/providers/openrouter/models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["source"] == "fallback"
    assert data["error"]["code"] == expected_code
    assert data["models"][0]["id"] == "anthropic/claude-3.5-sonnet"


@pytest.mark.asyncio
async def test_provider_without_list_models_returns_static_catalog(client_and_db, monkeypatch):
    client, _ = client_and_db
    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "gemini", "api_key": "AIza-fake", "base_url": "", "model": "gemini-2.5-flash"}),
    )
    monkeypatch.setattr(
        routes_settings,
        "get_llm_provider_async",
        AsyncMock(return_value=GeminiFlashLiteProvider(api_key="AIza-fake")),
    )

    resp = await client.get("/api/v1/settings/providers/gemini/models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["source"] == "static"
    assert data["error"] is None
    assert data["models"][0] == {
        "id": "gemini-2.5-flash",
        "name": "gemini-2.5-flash",
        "is_default": True,
        "context_window": 1048576,
        "window_source": "known",
    }
    assert len(data["models"]) >= 3


@pytest.mark.asyncio
async def test_unknown_provider_returns_404(client_and_db):
    client, _ = client_and_db
    resp = await client.get("/api/v1/settings/providers/nonexistent_llm/models")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "unknown_provider"


@pytest.mark.asyncio
async def test_models_cache_refresh_and_settings_invalidation(client_and_db, monkeypatch):
    client, _ = client_and_db
    calls = 0
    current_key = "sk-key-one"

    class CountingProvider:
        async def list_models(self):
            nonlocal calls
            calls += 1
            return ["model-a", "model-b"]

    async def fake_resolve(p_id):
        return {"provider_id": p_id, "api_key": current_key, "base_url": "", "model": "model-a"}

    monkeypatch.setattr(routes_settings, "resolve_provider_credentials_async", fake_resolve)
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=CountingProvider()))

    r1 = await client.get("/api/v1/settings/providers/deepseek/models")
    r2 = await client.get("/api/v1/settings/providers/deepseek/models")
    assert r1.status_code == 200 and r2.status_code == 200
    assert calls == 1

    r3 = await client.get("/api/v1/settings/providers/deepseek/models?refresh=true")
    assert r3.status_code == 200
    assert calls == 2

    current_key = "sk-key-two"
    save = await client.post(
        "/api/v1/settings/providers",
        json={"provider_id": "deepseek", "api_key": current_key, "model": "model-a"},
    )
    assert save.status_code == 200

    r4 = await client.get("/api/v1/settings/providers/deepseek/models")
    assert r4.status_code == 200
    assert calls == 3


@pytest.mark.asyncio
async def test_single_flight_concurrent_requests_call_upstream_once(client_and_db, monkeypatch):
    client, _ = client_and_db
    calls = 0

    class SlowOnceProvider:
        async def list_models(self):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return ["m1", "m2"]

    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "nvidia", "api_key": "nvapi-123", "base_url": "", "model": "m1"}),
    )
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=SlowOnceProvider()))

    responses = await asyncio.gather(
        *[client.get("/api/v1/settings/providers/nvidia/models") for _ in range(5)]
    )
    assert all(r.status_code == 200 for r in responses)
    assert calls == 1


@pytest.mark.asyncio
async def test_catalog_capped_at_200_with_configured_model_first(client_and_db, monkeypatch):
    client, _ = client_and_db

    class HugeProvider:
        async def list_models(self):
            return [f"z-model-{i:03d}" for i in range(250)] + ["my/configured-model"]

    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "openrouter", "api_key": "or-123", "base_url": "", "model": "my/configured-model"}),
    )
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=HugeProvider()))

    resp = await client.get("/api/v1/settings/providers/openrouter/models")
    assert resp.status_code == 200
    models = resp.json()["models"]
    assert len(models) == 200
    assert models[0] == {
        "id": "my/configured-model",
        "name": "my/configured-model",
        "is_default": True,
        "context_window": 8192,
        "window_source": "default",
    }
