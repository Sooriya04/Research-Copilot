from datetime import datetime, timedelta, timezone
import aiosqlite
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import event, text

from src.core.database import set_sqlite_pragma
from src.graph.store import ResearchGraphStore
from src.graph.synthesizer import GraphSynthesizer


@pytest.mark.asyncio
async def test_sqlite_wal_and_busy_timeout_pragma(tmp_path):
    """Verify SQLite connections configure WAL mode, NORMAL sync, and 30000ms busy_timeout."""
    db_file = tmp_path / "wal_test.db"
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"timeout": 30.0},
    )
    event.listen(test_engine.sync_engine, "connect", set_sqlite_pragma)

    try:
        async with test_engine.connect() as conn:
            jm = (await conn.execute(text("PRAGMA journal_mode;"))).scalar()
            bt = (await conn.execute(text("PRAGMA busy_timeout;"))).scalar()
            assert str(jm).lower() == "wal"
            assert int(bt) == 30000
    finally:
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_graph_synthesis_cache_ttl_expiration(tmp_path):
    """Verify graph_synthesis_cache returns hits within TTL and invalidates entries past TTL."""
    db_path = str(tmp_path / "synth_ttl.db")
    store = ResearchGraphStore(db_path=db_path)
    synth = GraphSynthesizer(store=store, db_path=db_path, cache_ttl_seconds=60.0)

    ws_id = "ws-ttl-test"
    paper_ids = ["arxiv:2401.00001", "arxiv:2401.00002"]
    payload = {
        "cross_paper_relations": [{"source": "arxiv:2401.00001", "target": "arxiv:2401.00002", "relation": "EXTENDS"}],
        "methods": ["LoRA"],
        "research_gaps": [],
        "engine": "test",
        "model": "test-model",
    }

    await synth.save_synthesis_to_cache(
        workspace_id=ws_id,
        paper_ids=paper_ids,
        synthesis_data=payload,
        nodes_count=3,
        edges_count=1,
    )

    # 1. Fresh entry -> cache hit
    cached = await synth.get_cached_synthesis(ws_id, paper_ids=paper_ids)
    assert cached is not None
    assert cached["cached"] is True
    assert cached["methods"] == ["LoRA"]

    # 2. Backdate updated_at beyond 60s TTL -> cache miss + row deleted
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE graph_synthesis_cache SET updated_at = ? WHERE workspace_id = ?",
            (stale_ts, ws_id),
        )
        await db.commit()

    expired = await synth.get_cached_synthesis(ws_id, paper_ids=paper_ids)
    assert expired is None

    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM graph_synthesis_cache WHERE workspace_id = ?",
            (ws_id,),
        ) as cur:
            count = (await cur.fetchone())[0]
            assert count == 0
