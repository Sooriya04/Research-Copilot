from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from antigravity_sdk import (
    AuthenticationError as AgyAuthenticationError,
    BinaryNotFoundError as AgyBinaryNotFoundError,
    RateLimitError as AgyRateLimitError,
)
from httpx import ASGITransport, AsyncClient

from src.api.app import app
from src.providers.agy import AgyProvider, DEFAULT_AGY_MODEL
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
async def test_agy_provider_test_connection():
    provider = AgyProvider(agy_path="/usr/bin/agy")
    mock_client = AsyncMock()
    mock_client.list_models.return_value = ["gemini-4-hydrogen-medium", "gemini-3-flash"]
    provider._client = mock_client

    res = await provider.test_connection()
    assert res["success"] is True
    assert res["model"] == DEFAULT_AGY_MODEL
    assert res["models"] == ["gemini-4-hydrogen-medium", "gemini-3-flash"]

    missing = AgyProvider(agy_path="nonexistent-agy-binary-xyz")
    res_missing = await missing.test_connection()
    assert res_missing["success"] is False
    assert "not found" in res_missing["error"]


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
