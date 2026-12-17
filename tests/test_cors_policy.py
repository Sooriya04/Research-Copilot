import pytest
from httpx import ASGITransport, AsyncClient

from src.api.app import create_app


@pytest.mark.asyncio
async def test_cors_allows_local_origin_and_blocks_arbitrary_origin(monkeypatch):
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
    app = create_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        ok_resp = await client.get(
            "/api/v1/health",
            headers={"Origin": "http://localhost:5173"},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.headers.get("access-control-allow-origin") == "http://localhost:5173"
        assert ok_resp.headers.get("access-control-allow-credentials") == "true"

        bad_resp = await client.get(
            "/api/v1/health",
            headers={"Origin": "https://evil.example"},
        )
        assert bad_resp.status_code == 200
        assert bad_resp.headers.get("access-control-allow-origin") is None
