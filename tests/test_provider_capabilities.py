"""Tests for Task 9a: provider capabilities and per-model context window discovery."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_settings
from src.core.database import Base, get_db
from src.core.provider_settings import _MODEL_CATALOG_CACHE, invalidate_provider_credentials_cache
from src.providers.factory import get_provider_capabilities, instantiate_llm_provider


@pytest_asyncio.fixture
async def client_and_db(tmp_path):
    _MODEL_CATALOG_CACHE.clear()
    invalidate_provider_credentials_cache()
    db_file = tmp_path / "provider_caps.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    app = FastAPI()
    app.include_router(routes_settings.router)

    async def override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, factory
    _MODEL_CATALOG_CACHE.clear()
    invalidate_provider_credentials_cache()
    await engine.dispose()


def test_provider_capabilities_single_source_of_truth_and_consistency():
    agy_caps = get_provider_capabilities("agy")
    assert agy_caps == {
        "supports_temperature": False,
        "supports_max_tokens": False,
        "supports_streaming": True,
        "reports_usage": False,
    }
    assert get_provider_capabilities("antigravity") == agy_caps

    for pid in ("groq", "openai", "openrouter", "nvidia", "deepseek", "ollama", "local-openai"):
        caps = get_provider_capabilities(pid)
        assert caps["supports_temperature"] is True
        assert caps["supports_max_tokens"] is True
        assert caps["supports_streaming"] is True
        assert caps["reports_usage"] is True

    # GeminiFlashLiteProvider forwards both temperature and maxOutputTokens, does not report usage
    gem_caps = get_provider_capabilities("gemini")
    assert gem_caps == {
        "supports_temperature": True,
        "supports_max_tokens": True,
        "supports_streaming": True,
        "reports_usage": False,
    }

    # Consistency check across all registered providers
    all_ids = sorted(set(routes_settings.KNOWN_PROVIDERS) | {"agy", "antigravity", "openai", "local-openai", "vllm"})
    for pid in all_ids:
        inst = instantiate_llm_provider(pid, api_key="test-key")
        caps = get_provider_capabilities(pid)
        assert caps["supports_temperature"] == ("temperature" not in inst.unsupported_params)
        assert caps["supports_max_tokens"] == ("max_tokens" not in inst.unsupported_params)
        assert caps["reports_usage"] == bool(inst.reports_real_usage)


@pytest.mark.asyncio
async def test_providers_list_and_models_include_capabilities_and_context_window(client_and_db, monkeypatch):
    client, _ = client_and_db

    # 1. GET /providers includes capabilities on every row
    list_resp = await client.get("/api/v1/settings/providers")
    assert list_resp.status_code == 200
    rows = list_resp.json()["providers"]
    assert len(rows) > 0
    for row in rows:
        assert "capabilities" in row
        assert set(row["capabilities"].keys()) == {
            "supports_temperature",
            "supports_max_tokens",
            "supports_streaming",
            "reports_usage",
        }

    # 2. No-key fallback includes capabilities + context_window
    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "groq", "api_key": None, "model": "llama-3.3-70b-versatile", "base_url": ""}),
    )
    nokey_resp = await client.get("/api/v1/settings/providers/groq/models")
    assert nokey_resp.status_code == 200
    nk = nokey_resp.json()
    assert nk["source"] == "fallback"
    assert nk["capabilities"]["supports_temperature"] is True
    assert nk["models"][0]["context_window"] == 131072
    assert nk["models"][0]["window_source"] == "known"

    # 3. Live models endpoint: known vs default window_source + cached hit + env override
    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "groq", "api_key": "gsk-live", "model": "llama-3.3-70b-versatile", "base_url": ""}),
    )
    fake_prov = SimpleNamespace(list_models=AsyncMock(return_value=["llama-3.3-70b-versatile", "unknown-custom-model"]))
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=fake_prov))

    live_resp = await client.get("/api/v1/settings/providers/groq/models")
    assert live_resp.status_code == 200
    live = live_resp.json()
    assert live["source"] == "live"
    assert live["capabilities"]["reports_usage"] is True
    by_id = {m["id"]: m for m in live["models"]}
    assert by_id["llama-3.3-70b-versatile"]["context_window"] == 131072
    assert by_id["llama-3.3-70b-versatile"]["window_source"] == "known"
    assert by_id["unknown-custom-model"]["context_window"] == 8192
    assert by_id["unknown-custom-model"]["window_source"] == "default"

    # Cached hit still carries capabilities and honors CHAT_CONTEXT_WINDOW_OVERRIDE
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "16384")
    cached_resp = await client.get("/api/v1/settings/providers/groq/models")
    assert cached_resp.status_code == 200
    cached = cached_resp.json()
    assert cached["capabilities"]["supports_max_tokens"] is True
    assert all(m["context_window"] == 16384 and m["window_source"] == "known" for m in cached["models"])
    monkeypatch.delenv("CHAT_CONTEXT_WINDOW_OVERRIDE")

    # 4. Static provider (gemini) includes capabilities & context_window
    monkeypatch.setattr(
        routes_settings,
        "resolve_provider_credentials_async",
        AsyncMock(return_value={"provider_id": "gemini", "api_key": "AIza-test", "model": "gemini-2.5-flash", "base_url": ""}),
    )
    monkeypatch.setattr(routes_settings, "get_llm_provider_async", AsyncMock(return_value=SimpleNamespace()))
    static_resp = await client.get("/api/v1/settings/providers/gemini/models")
    assert static_resp.status_code == 200
    st = static_resp.json()
    assert st["source"] == "static"
    assert st["capabilities"]["reports_usage"] is False
    assert all("context_window" in m and "window_source" in m for m in st["models"])
