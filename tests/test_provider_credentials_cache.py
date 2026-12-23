"""Tests for shared sync/async credential cache keying, invalidation, and explicit provider routing."""

from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.app import app
from src.core.config import settings
from src.core.database import Base, get_db
from src.core.provider_settings import (
    _CREDENTIAL_CACHE,
    _credential_cache_key,
    invalidate_provider_credentials_cache,
    resolve_provider_credentials_async,
    resolve_provider_credentials_sync,
)
from src.providers.agy import AgyProvider
from src.providers.factory import get_llm_provider
from src.providers.gemini import GeminiFlashLiteProvider


def test_sync_credential_cache_hit_and_shared_key():
    invalidate_provider_credentials_cache("groq")
    sync_read = MagicMock(return_value={"provider_id": "groq", "api_key": "k-1", "base_url": "", "model": "m1"})
    try:
        with patch("src.core.provider_settings.get_saved_provider_config_sync", sync_read):
            first = resolve_provider_credentials_sync("groq")
            second = resolve_provider_credentials_sync("groq")
        assert first["api_key"] == "k-1"
        assert second["api_key"] == "k-1"
        assert sync_read.call_count == 1
        assert _credential_cache_key("GROQ ", " ", " m1 ", "") == ("groq", "", "m1", "")
    finally:
        invalidate_provider_credentials_cache("groq")


def test_sync_custom_db_path_skips_shared_cache(tmp_path):
    invalidate_provider_credentials_cache("groq")
    sync_read = MagicMock(return_value={"provider_id": "groq", "api_key": "tmp-k", "base_url": "", "model": ""})
    try:
        with patch("src.core.provider_settings.get_saved_provider_config_sync", sync_read):
            resolve_provider_credentials_sync("groq", db_path=str(tmp_path / "other.db"))
            resolve_provider_credentials_sync("groq", db_path=str(tmp_path / "other.db"))
        assert sync_read.call_count == 2
    finally:
        invalidate_provider_credentials_cache("groq")


@pytest.mark.asyncio
async def test_settings_post_and_delete_invalidate_both_sync_and_async_caches(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("grok_API", raising=False)
    monkeypatch.delenv("GROK_API", raising=False)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async def _override_db():
        async with factory() as s:
            yield s

    invalidate_provider_credentials_cache("groq")
    state = {"key": "old-key"}

    def fake_sync(pid, db_path="./data/research_copilot.db"):
        return {"provider_id": pid, "api_key": state["key"], "base_url": "", "model": ""}

    async def fake_async(pid):
        return {"provider_id": pid, "api_key": state["key"], "base_url": "", "model": ""}

    app.dependency_overrides[get_db] = _override_db
    try:
        with patch("src.core.provider_settings.get_saved_provider_config_sync", side_effect=fake_sync), \
             patch("src.core.provider_settings.get_saved_provider_config", side_effect=fake_async):
            assert resolve_provider_credentials_sync("groq")["api_key"] == "old-key"
            assert (await resolve_provider_credentials_async("groq"))["api_key"] == "old-key"
            key = _credential_cache_key("groq")
            assert key in _CREDENTIAL_CACHE

            state["key"] = "new-key"
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                post_resp = await client.post("/api/v1/settings/providers", json={"provider_id": "groq", "api_key": "new-key"})
                assert post_resp.status_code == 200
            assert key not in _CREDENTIAL_CACHE

            assert resolve_provider_credentials_sync("groq")["api_key"] == "new-key"
            assert (await resolve_provider_credentials_async("groq"))["api_key"] == "new-key"
            assert key in _CREDENTIAL_CACHE

            state["key"] = ""
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                del_resp = await client.delete("/api/v1/settings/providers/groq")
                assert del_resp.status_code == 200
            assert key not in _CREDENTIAL_CACHE

            assert resolve_provider_credentials_sync("groq")["api_key"] == ""
            assert (await resolve_provider_credentials_async("groq"))["api_key"] == ""
    finally:
        app.dependency_overrides.pop(get_db, None)
        invalidate_provider_credentials_cache("groq")
        await engine.dispose()


def test_explicit_provider_wins_and_hydrogen_routes_to_agy(monkeypatch):
    monkeypatch.setattr(settings, "default_llm_provider", "gemini")
    inferred = get_llm_provider(model="gemini-4-hydrogen-medium")
    assert isinstance(inferred, AgyProvider)

    explicit_gemini = get_llm_provider(provider_name="gemini", model="gemini-4-hydrogen-medium")
    assert isinstance(explicit_gemini, GeminiFlashLiteProvider)

    explicit_agy = get_llm_provider(provider_name="agy", model="gemini-2.5-flash")
    assert isinstance(explicit_agy, AgyProvider)


def test_single_resolve_provider_credentials_async_definition():
    import ast
    from pathlib import Path

    src_path = Path("src/core/provider_settings.py")
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    defs = [
        node.lineno
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "resolve_provider_credentials_async"
    ]
    assert len(defs) == 1, f"Expected 1 resolve_provider_credentials_async def, found {defs}"
