import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app


@pytest.fixture
def client():
    app = create_app()
    with TestClient(app) as c:
        yield c


def test_get_providers_status(client):
    """Verify /api/v1/novelty/providers-status returns live status for Gemini, Groq, Ollama."""
    resp = client.get("/api/v1/novelty/providers-status")
    assert resp.status_code == 200
    data = resp.json()
    assert "providers" in data
    assert "gemini" in data["providers"]
    assert "groq" in data["providers"]
    assert "ollama" in data["providers"]
