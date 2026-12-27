import pytest
from src.novelty.candidate_generator import CandidateGenerator
from src.novelty.json_utils import parse_llm_json
from src.novelty.persistence import NoveltyPersistence
from src.novelty.prior_art import PriorArtVerifier
from src.novelty.schemas import (
    GroundedPaper,
    NoveltyCandidate,
    NoveltyItem,
    PriorArtStatus,
)


def test_parse_llm_json_repairs_latex_and_trailing_commas():
    raw = '```json\n{"proposals": [{"title": "Sparse \\alpha-Attention", "math": "\\sum_{i=1}^n x_i",}],}\n```'
    parsed = parse_llm_json(raw)
    assert isinstance(parsed, dict)
    assert parsed["proposals"][0]["title"] == "Sparse \\alpha-Attention"


def test_parse_llm_json_handles_conversational_prose_and_unescaped_newlines():
    raw = 'Here is {thought}: {"proposals": [{"title": "Sparse\nAttention", "math": "\\alpha"}]} That was my reasoning.'
    parsed = parse_llm_json(raw)
    assert isinstance(parsed, dict)
    assert parsed["proposals"][0]["title"] == "Sparse\nAttention"


def test_candidate_deduplication_removes_near_duplicates():
    cands = [
        NoveltyCandidate(
            id="c1",
            title="Sparse Routing for Long Context Transformers",
            core_contribution="Adaptive token routing reduces quadratic attention cost",
        ),
        NoveltyCandidate(
            id="c2",
            title="Sparse Routing for Long Context Transformers",
            core_contribution="Adaptive token routing reduces quadratic attention cost in LLMs",
        ),
        NoveltyCandidate(
            id="c3",
            title="Hyperbolic Graph Memory Compression",
            core_contribution="Embeds citation subgraphs in Poincare balls",
        ),
    ]
    deduped = CandidateGenerator.deduplicate(cands, threshold=0.7)
    assert len(deduped) == 2
    assert deduped[0].id == "c1"
    assert deduped[1].id == "c3"


def test_cache_key_invalidates_on_content_or_config_change():
    k1 = NoveltyPersistence.compute_cache_key(["p1", "p2"], provider="gemini", model="flash", content_hash="abc", analysis_mode="focused")
    k2 = NoveltyPersistence.compute_cache_key(["p1", "p2"], provider="gemini", model="flash", content_hash="def", analysis_mode="focused")
    k3 = NoveltyPersistence.compute_cache_key(["p1", "p2"], provider="gemini", model="flash", content_hash="abc", analysis_mode="comprehensive")
    assert k1 != k2
    assert k1 != k3


@pytest.mark.asyncio
async def test_prior_art_verifier_detects_workspace_overlap():
    verifier = PriorArtVerifier()
    cand = NoveltyCandidate(
        id="c-overlap",
        title="Adaptive Sparse Attention Routing for Transformers",
        core_contribution="Adaptive sparse attention routing reduces memory footprint",
        supporting_paper_ids=["p-base"],
    )
    ws_papers = [
        GroundedPaper(
            id="p-other",
            title="Adaptive Sparse Attention Routing in Long-Context Transformers",
            abstract="We introduce adaptive sparse attention routing to reduce memory footprint.",
            year=2025,
        )
    ]
    res = await verifier.verify_candidate(cand, ws_papers, run_external_search=False)
    assert res.status in (PriorArtStatus.POTENTIAL_OVERLAP, PriorArtStatus.SUBSTANTIAL_OVERLAP)
    assert len(res.closest_papers) == 1


@pytest.mark.asyncio
async def test_grounder_scopes_fallback_to_workspace():
    from unittest.mock import AsyncMock, MagicMock
    import networkx as nx
    from src.novelty.grounding import ResearchGrounder
    from src.graph.schema import NodeType, PaperNode

    mock_store = MagicMock()
    mock_store._ensure_initialized = AsyncMock()
    graph = nx.DiGraph()
    graph.add_node("ws-alpha")
    graph.add_node("paper-1")
    graph.add_node("paper-2")
    graph.add_edge("ws-alpha", "paper-1")

    mock_store.graph = graph

    async def mock_get_node(nid):
        if nid in ("paper-1", "paper-2"):
            return PaperNode(id=nid, title=nid)
        return None

    mock_store.get_node = mock_get_node
    mock_store.get_all_edges = AsyncMock(return_value=[])

    grounder = ResearchGrounder(mock_store, db_path=":memory:")
    grounder._load_single_paper = AsyncMock(side_effect=lambda pid: GroundedPaper(id=pid, title=pid))

    ctx = await grounder.ground(workspace_id="alpha", paper_ids=None)
    assert len(ctx.papers) == 1
    assert ctx.papers[0].id == "paper-1"


def test_novelty_item_allows_null_scores():
    item = NoveltyItem(id="n1", title="Honest Proposal")
    assert item.confidence_score is None
    assert item.quality_assessment is None


@pytest.mark.asyncio
async def test_pipeline_empty_stages_return_no_results_no_placeholders(tmp_path):
    from unittest.mock import AsyncMock
    from src.graph.schema import PaperNode
    from src.graph.store import ResearchGraphStore
    from src.novelty.pipeline import NoveltyPipeline

    db_path = str(tmp_path / "empty_nov.db")
    store = ResearchGraphStore(db_path=db_path)
    await store.add_node(PaperNode(id="p1", title="Paper One", abstract="Some abstract."))

    fake_provider = AsyncMock()
    fake_provider.complete = AsyncMock(return_value="{}")
    pipe = NoveltyPipeline(store=store, provider=fake_provider, db_path=db_path)
    pipe.orchestrator.resolve = AsyncMock(return_value=(fake_provider, "groq", "m"))

    res = await pipe.run(workspace_id="ws-empty", topic="Test Topic", paper_ids=["p1"], verify_prior_art=False)
    assert res["status"] == "no_results"
    assert res["novelties"] == []
    assert isinstance(res["stage_errors"], list)


@pytest.mark.asyncio
async def test_pipeline_all_provider_errors_raises_classified_chat_error(tmp_path):
    from unittest.mock import AsyncMock
    from src.chat.errors import ChatError, ChatErrorCode
    from src.graph.schema import PaperNode
    from src.graph.store import ResearchGraphStore
    from src.novelty.pipeline import NoveltyPipeline
    from src.providers.base import ProviderAuthenticationError

    db_path = str(tmp_path / "err_nov.db")
    store = ResearchGraphStore(db_path=db_path)
    await store.add_node(PaperNode(id="p1", title="Paper One", abstract="Some abstract."))

    bad_provider = AsyncMock()
    bad_provider.complete = AsyncMock(side_effect=ProviderAuthenticationError("401 invalid api key"))
    pipe = NoveltyPipeline(store=store, provider=bad_provider, db_path=db_path)
    pipe.orchestrator.resolve = AsyncMock(return_value=(bad_provider, "groq", "m"))

    with pytest.raises(ChatError) as exc_info:
        await pipe.run(workspace_id="ws-err", topic="Test Topic", paper_ids=["p1"], verify_prior_art=False)
    assert exc_info.value.code == ChatErrorCode.bad_key
