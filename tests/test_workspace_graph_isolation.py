import asyncio
import aiosqlite
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from src.api.app import app
from src.api.routes_graph import graph_lock, graph_store


@pytest.mark.asyncio
async def test_workspace_graph_isolation():
    client = TestClient(app)

    try:
        # 1. Ingest paper into Workspace A
        ingest_payload_a = {
            "topic": "Domain Specific Topic A",
            "workspace_id": "ws-alpha-123",
            "paper_data": {
                "id": "arxiv:2401.00001",
                "title": "Paper Exclusive to Alpha",
                "year": 2024,
                "authors": ["Alice Alpha"],
                "methods": ["AlphaMethod"],
                "datasets": ["AlphaDataset"],
                "metrics": {"Score": "99.0"},
                "claims": [{"claim": "Alpha claim", "verified": True}],
                "limitations": ["Alpha limitation"]
            }
        }
        resp_a = client.post("/api/v1/graph/ingest-paper", json=ingest_payload_a)
        assert resp_a.status_code == 200

        # 2. Query Workspace A graph elements
        res_graph_a = client.get("/api/v1/graph/elements?topic=Domain%20Specific%20Topic%20A&workspace_id=ws-alpha-123&scoped=true")
        assert res_graph_a.status_code == 200
        nodes_a = res_graph_a.json()["nodes"]
        node_ids_a = [n["id"] for n in nodes_a]
        assert "arxiv:2401.00001" in node_ids_a

        # 3. Query Workspace B graph elements (completely fresh topic and workspace)
        res_graph_b = client.get("/api/v1/graph/elements?topic=Completely%20Unrelated%20Topic%20B&workspace_id=ws-beta-456&scoped=true")
        assert res_graph_b.status_code == 200
        nodes_b = res_graph_b.json()["nodes"]
        node_ids_b = [n["id"] for n in nodes_b]

        # Workspace B must NOT contain Workspace A's paper or methods!
        assert "arxiv:2401.00001" not in node_ids_b
        assert "alphamethod" not in node_ids_b
        assert "alphadataset" not in node_ids_b

        # Workspace B only contains its own topic anchor
        paper_nodes_b = [n for n in nodes_b if n["node_type"] == "paper"]
        assert len(paper_nodes_b) == 0
    finally:
        # Clean up test artifacts so they do not pollute persistent research space
        test_ids = [
            "alphamethod",
            "alphadataset",
            "ws-alpha-123",
            "topic-domain-specific-topic-a",
            "arxiv:2401.00001",
            "ws-beta-456",
            "topic-completely-unrelated-topic-b",
        ]
        for tid in test_ids:
            if tid in graph_store.graph:
                graph_store.graph.remove_node(tid)
        async with aiosqlite.connect(graph_store.db_path) as db:
            placeholders = ",".join("?" for _ in test_ids)
            await db.execute(f"DELETE FROM graph_nodes WHERE id IN ({placeholders})", test_ids)
            await db.execute(
                f"DELETE FROM graph_edges WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders})",
                test_ids + test_ids,
            )
            await db.commit()


@pytest.mark.asyncio
async def test_concurrent_graph_route_lock():
    """Verify that graph_lock protects in-memory NetworkX state under concurrent ingest requests."""
    assert isinstance(graph_lock, asyncio.Lock)

    transport = ASGITransport(app=app)
    cleanup_ids = []

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            async def _ingest(idx: int):
                pid = f"arxiv:2409.{90000 + idx}"
                cleanup_ids.append(pid)
                cleanup_ids.append(f"method-{idx}")
                payload = {
                    "topic": f"Concurrent Topic {idx}",
                    "workspace_id": f"ws-concurrent-{idx}",
                    "paper_data": {
                        "id": pid,
                        "title": f"Concurrent Graph Paper {idx}",
                        "year": 2024,
                        "authors": [f"Author {idx}"],
                        "methods": [f"method-{idx}"],
                        "datasets": [f"dataset-{idx}"],
                        "metrics": {"Accuracy": "95.0"},
                        "claims": [{"claim": f"Concurrent claim {idx}", "verified": True}],
                        "limitations": [f"Limitation {idx}"],
                    },
                }
                cleanup_ids.extend([f"dataset-{idx}", f"ws-concurrent-{idx}", f"topic-concurrent-topic-{idx}"])
                resp = await client.post("/api/v1/graph/ingest-paper", json=payload)
                assert resp.status_code == 200
                return resp.json()

            # Execute 5 concurrent mutations
            results = await asyncio.gather(*[_ingest(i) for i in range(5)])
            assert len(results) == 5
            for r in results:
                assert r["status"] == "ingested"

            # Verify all 5 papers were safely added to in-memory graph
            for r in results:
                paper_id = r["paper_id"]
                assert paper_id in graph_store.graph
                cleanup_ids.append(paper_id)

        finally:
            for cid in cleanup_ids:
                if cid in graph_store.graph:
                    graph_store.graph.remove_node(cid)
            async with aiosqlite.connect(graph_store.db_path) as db:
                if cleanup_ids:
                    placeholders = ",".join("?" for _ in cleanup_ids)
                    await db.execute(f"DELETE FROM graph_nodes WHERE id IN ({placeholders})", cleanup_ids)
                    await db.execute(
                        f"DELETE FROM graph_edges WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders})",
                        cleanup_ids + cleanup_ids,
                    )
                    await db.commit()
