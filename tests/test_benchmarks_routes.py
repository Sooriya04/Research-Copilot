from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from src.api.app import app


@pytest.mark.asyncio
async def test_benchmarks_plan_generate_calls_complete_and_merges_with_fallback():
    partial_llm_json = """```json
    {
      "objective": "Verify sparse gating improves WMT-14 BLEU under matched FLOPs.",
      "hyperparameters": {
        "learning_rate": "5e-4",
        "epochs": 8
      }
    }
    ```"""

    with patch(
        "src.providers.agy.AgyProvider.complete",
        new=AsyncMock(return_value=partial_llm_json),
    ) as mock_complete:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/benchmarks/plan/generate",
                json={
                    "title": "Sparse Gated Attention",
                    "target_datasets": ["WMT-14"],
                    "baselines_to_beat": ["Vanilla Transformer"],
                    "provider": "agy",
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert data["provider"] == "agy"
            assert data["llm_used"] is True
            assert data["plan"]["objective"] == "Verify sparse gating improves WMT-14 BLEU under matched FLOPs."
            # Merged partial dict keeps fallback keys alongside LLM overrides
            assert data["plan"]["hyperparameters"]["learning_rate"] == "5e-4"
            assert data["plan"]["hyperparameters"]["epochs"] == 8
            assert data["plan"]["hyperparameters"]["optimizer"]
            assert data["plan"]["runscript_sh"]
            assert data["plan"]["runner_py"]
            assert mock_complete.await_count == 1
            call_args = mock_complete.call_args
            assert call_args.kwargs.get("json_mode") is True


@pytest.mark.asyncio
async def test_benchmarks_plan_generate_falls_back_cleanly_on_error():
    with patch(
        "src.providers.agy.AgyProvider.complete",
        new=AsyncMock(side_effect=RuntimeError("subprocess error")),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/benchmarks/plan/generate",
                json={"title": "Fallback Check", "provider": "agy"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert data["llm_used"] is False
            assert "Fallback Check" in data["plan"]["objective"]
            assert data["plan"]["hardware_budget"]["gpu_model"]
