import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import pytest
from src.core.canonical_models import BenchmarkEvidence, CanonicalPaper, CodeRepository
from src.engines.abstract_entity_extractor import AbstractEntityExtractor
from src.engines.paper_enricher import PaperEnricher, ProviderCircuitBreaker
from src.engines.paperswithcode import PapersWithCodeClient


class FakeClock:
    def __init__(self, initial: float = 1000.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_provider_circuit_breaker_lifecycle():
    """Verify threshold tripping, cooldown fast-fail, half-open probe, and recovery/re-trip."""
    clock = FakeClock()
    breaker = ProviderCircuitBreaker(
        name="openalex",
        failure_threshold=2,
        cooldown_seconds=30.0,
        clock=clock,
    )

    assert breaker.allow_request() is True
    assert breaker.state == "closed"
    assert breaker.is_open is False

    # Single transient failure does not trip threshold=2
    breaker.record_failure("timeout")
    assert breaker.consecutive_failures == 1
    assert breaker.state == "closed"
    assert breaker.allow_request() is True

    # Success resets consecutive failure count
    breaker.record_success()
    assert breaker.consecutive_failures == 0
    assert breaker.state == "closed"

    # Two consecutive failures trip the circuit
    breaker.record_failure("timeout 1")
    breaker.record_failure("timeout 2")
    assert breaker.state == "open"
    assert breaker.is_open is True
    assert breaker.allow_request() is False

    # Before cooldown expires, requests remain blocked
    clock.advance(29.0)
    assert breaker.is_open is True
    assert breaker.allow_request() is False

    # Once cooldown passes, circuit transitions to half_open and allows one probe
    clock.advance(1.0)
    assert breaker.is_open is False
    assert breaker.allow_request() is True
    assert breaker.state == "half_open"
    # Concurrent requests wait while probe is in flight
    assert breaker.allow_request() is False

    # Failed probe immediately re-opens the circuit and restarts cooldown
    breaker.record_failure("still failing")
    assert breaker.state == "open"
    assert breaker.is_open is True
    assert breaker.allow_request() is False

    # Advance past second cooldown and recover on successful probe
    clock.advance(30.0)
    assert breaker.allow_request() is True
    assert breaker.state == "half_open"
    breaker.record_success()
    assert breaker.state == "closed"
    assert breaker.consecutive_failures == 0
    assert breaker.is_open is False
    assert breaker.allow_request() is True


@pytest.mark.asyncio
async def test_enricher_timeout_trips_circuits_and_falls_back_to_heuristics(tmp_path):
    """Verify slow external lookups time out fast, trip circuits, and preserve heuristic enrichment."""
    clock = FakeClock()
    pwc_client = PapersWithCodeClient(timeout=0.05, raise_on_error=True)
    offline_provider = MagicMock(complete=AsyncMock(side_effect=RuntimeError("offline")))
    extractor = AbstractEntityExtractor(provider=offline_provider, db_path=str(tmp_path / "extract.db"))

    async def slow_call(*args, **kwargs):
        await asyncio.sleep(5.0)
        return []

    oa_mock = AsyncMock(side_effect=slow_call)
    pwc_bench_mock = AsyncMock(side_effect=slow_call)
    pwc_repo_mock = AsyncMock(side_effect=slow_call)

    if True:
        enricher = PaperEnricher(
            pwc_client=pwc_client,
            abstract_extractor=extractor,
            timeout=0.05,
            failure_threshold=2,
            cooldown_seconds=60.0,
            clock=clock,
        )

        raw_paper = {
            "id": "arxiv:2499.99991",
            "arxiv_id": "2499.99991",
            "title": "LoRA: Low-Rank Adaptation of Large Language Models",
            "abstract": "We propose LoRA and evaluate it on GSM8K and MMLU benchmark tasks.",
        }

        with patch.object(enricher, "_fetch_openalex_metadata", oa_mock), \
             patch.object(pwc_client, "get_paper_benchmarks", pwc_bench_mock), \
             patch.object(pwc_client, "get_code_repositories", pwc_repo_mock):

            t0 = time.monotonic()
            res1 = await enricher.enrich(raw_paper)
            elapsed1 = time.monotonic() - t0
            assert elapsed1 < 0.5
            assert "LoRA" in res1["methods"]
            assert enricher.breakers["openalex"].consecutive_failures == 1
            assert enricher.breakers["paperswithcode"].consecutive_failures == 1
            assert enricher.breakers["openalex"].state == "closed"

            # Second consecutive timeout trips both circuits
            res2 = await enricher.enrich(raw_paper)
            assert "LoRA" in res2["methods"]
            assert enricher.breakers["openalex"].state == "open"
            assert enricher.breakers["paperswithcode"].state == "open"
            assert oa_mock.call_count == 2
            assert pwc_bench_mock.call_count == 2

            # Third call fails fast without calling either external provider
            t2 = time.monotonic()
            res3 = await enricher.enrich(raw_paper)
            elapsed3 = time.monotonic() - t2
            assert elapsed3 < 0.25
            assert oa_mock.call_count == 2
            assert pwc_bench_mock.call_count == 2
            assert pwc_repo_mock.call_count == 2
            assert "LoRA" in res3["methods"]
            assert any("GSM8K" in d or "MMLU" in d for d in res3["datasets"])


@pytest.mark.asyncio
async def test_enricher_recovers_after_cooldown_window(tmp_path):
    """Verify open circuit probes external providers after cooldown and closes upon success."""
    clock = FakeClock()
    pwc_client = PapersWithCodeClient(timeout=0.05, raise_on_error=True)
    offline_provider = MagicMock(complete=AsyncMock(side_effect=RuntimeError("offline")))
    extractor = AbstractEntityExtractor(provider=offline_provider, db_path=str(tmp_path / "recover.db"))

    oa_mock = AsyncMock(side_effect=[
        httpx.ConnectTimeout("oa timeout 1"),
        httpx.ConnectTimeout("oa timeout 2"),
        {
            "id": "https://openalex.org/W123456",
            "publication_year": 2024,
            "concepts": [{"display_name": "Natural Language Processing"}],
            "referenced_works": ["https://openalex.org/W999"],
        },
    ])
    pwc_bench_mock = AsyncMock(side_effect=[
        httpx.ReadTimeout("pwc timeout 1"),
        httpx.ReadTimeout("pwc timeout 2"),
        [
            BenchmarkEvidence(
                source="paperswithcode",
                task="Question Answering",
                dataset="GSM8K",
                metric="Accuracy",
                value="90.1%",
                model="LoRA",
                split="test",
                paper_title="LoRA Paper",
            )
        ],
    ])
    pwc_repo_mock = AsyncMock(side_effect=[
        [],
        [],
        [CodeRepository(url="https://github.com/microsoft/LoRA", is_official=True, stars=1000)],
    ])

    if True:
        enricher = PaperEnricher(
            pwc_client=pwc_client,
            abstract_extractor=extractor,
            timeout=0.1,
            failure_threshold=2,
            cooldown_seconds=45.0,
            clock=clock,
        )
        raw_paper = {
            "id": "arxiv:2106.09685",
            "arxiv_id": "2106.09685",
            "title": "LoRA: Low-Rank Adaptation",
            "abstract": "We propose LoRA for efficient fine-tuning.",
        }

        with patch.object(enricher, "_fetch_openalex_metadata", oa_mock), \
             patch.object(pwc_client, "get_paper_benchmarks", pwc_bench_mock), \
             patch.object(pwc_client, "get_code_repositories", pwc_repo_mock):

            # Trip circuits with 2 failures
            await enricher.enrich(raw_paper)
            await enricher.enrich(raw_paper)
            assert enricher.breakers["openalex"].state == "open"
            assert enricher.breakers["paperswithcode"].state == "open"

            # During cooldown, mocked 3rd values are NOT consumed
            clock.advance(20.0)
            await enricher.enrich(raw_paper)
            assert oa_mock.call_count == 2
            assert pwc_bench_mock.call_count == 2

            # Advance past cooldown -> probes run, succeed, and close circuits
            clock.advance(25.0)
            recovered = await enricher.enrich(raw_paper)
            assert oa_mock.call_count == 3
            assert pwc_bench_mock.call_count == 3
            assert recovered["year"] == 2024
            assert "Natural Language Processing" in recovered["topics"]
            assert "W999" in recovered["referenced_works"]
            assert "GSM8K" in recovered["datasets"]
            assert "https://github.com/microsoft/LoRA" in recovered["repositories"]

            status = enricher.get_circuit_status()
            assert status["openalex"]["state"] == "closed"
            assert status["openalex"]["consecutive_failures"] == 0
            assert status["paperswithcode"]["state"] == "closed"
            assert status["paperswithcode"]["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_openalex_http_5xx_trips_breaker_but_404_does_not():
    """Verify transient 503 responses trip OpenAlex breaker while clean 404 responses keep it closed."""
    clock = FakeClock()
    enricher = PaperEnricher(timeout=1.0, failure_threshold=2, cooldown_seconds=30.0, clock=clock)

    req = httpx.Request("GET", "https://api.openalex.org/works/W404")
    resp_404 = httpx.Response(404, request=req)
    resp_503 = httpx.Response(503, request=req)

    # 404 keeps circuit closed
    mock_client_404 = MagicMock()
    mock_client_404.__aenter__ = AsyncMock(return_value=mock_client_404)
    mock_client_404.__aexit__ = AsyncMock(return_value=False)
    mock_client_404.get = AsyncMock(return_value=resp_404)

    with patch("src.engines.paper_enricher.httpx.AsyncClient", return_value=mock_client_404), \
         patch.object(enricher, "_fetch_pwc_metadata", new_callable=AsyncMock, return_value=([], [])), \
         patch.object(enricher.abstract_extractor, "extract_entities", new_callable=AsyncMock, return_value={"methods": [], "datasets": [], "tasks": [], "metrics": []}):
        await enricher.enrich({"id": "openalex:W404", "openalex_id": "W404", "title": "Missing Paper"})
        assert enricher.breakers["openalex"].state == "closed"
        assert enricher.breakers["openalex"].consecutive_failures == 0

    # Two 503 responses trip OpenAlex circuit
    mock_client_503 = MagicMock()
    mock_client_503.__aenter__ = AsyncMock(return_value=mock_client_503)
    mock_client_503.__aexit__ = AsyncMock(return_value=False)
    mock_client_503.get = AsyncMock(return_value=resp_503)

    with patch("src.engines.paper_enricher.httpx.AsyncClient", return_value=mock_client_503), \
         patch.object(enricher, "_fetch_pwc_metadata", new_callable=AsyncMock, return_value=([], [])), \
         patch.object(enricher.abstract_extractor, "extract_entities", new_callable=AsyncMock, return_value={"methods": [], "datasets": [], "tasks": [], "metrics": []}):
        await enricher.enrich({"id": "openalex:W503", "openalex_id": "W503", "title": "Degraded Paper 1"})
        assert enricher.breakers["openalex"].state == "closed"
        await enricher.enrich({"id": "openalex:W503", "openalex_id": "W503", "title": "Degraded Paper 2"})
        assert enricher.breakers["openalex"].state == "open"


@pytest.mark.asyncio
async def test_resolver_circuit_breaker_in_enrich_by_identifier():
    """Verify enrich_by_identifier trips and recovers the resolver breaker under failures."""
    clock = FakeClock()
    enricher = PaperEnricher(timeout=0.05, failure_threshold=2, cooldown_seconds=30.0, clock=clock)

    resolved_paper = CanonicalPaper(
        canonical_id="arxiv:2401.00001",
        title="Recovered Paper",
        abstract="We evaluate LoRA on GSM8K.",
        arxiv_id="2401.00001",
    )

    resolve_mock = AsyncMock(side_effect=[
        RuntimeError("resolver error 1"),
        RuntimeError("resolver error 2"),
        resolved_paper,
    ])

    with patch.object(enricher.resolver, "resolve", resolve_mock), \
         patch.object(enricher, "_fetch_openalex_metadata", new_callable=AsyncMock, return_value=None), \
         patch.object(enricher, "_fetch_pwc_metadata", new_callable=AsyncMock, return_value=([], [])), \
         patch.object(enricher.abstract_extractor, "extract_entities", new_callable=AsyncMock, return_value={"methods": ["LoRA"], "datasets": ["GSM8K"], "tasks": [], "metrics": []}):

        # 2 consecutive resolver failures open the breaker
        res1 = await enricher.enrich_by_identifier("arxiv:2401.00001")
        res2 = await enricher.enrich_by_identifier("arxiv:2401.00001")
        assert res1["id"] == "arxiv:2401.00001"
        assert res2["id"] == "arxiv:2401.00001"
        assert enricher.breakers["resolver"].state == "open"
        assert resolve_mock.call_count == 2

        # Open circuit skips resolver
        await enricher.enrich_by_identifier("arxiv:2401.00001")
        assert resolve_mock.call_count == 2

        # Cooldown expires -> recovers
        clock.advance(30.0)
        res4 = await enricher.enrich_by_identifier("arxiv:2401.00001")
        assert resolve_mock.call_count == 3
        assert res4["title"] == "Recovered Paper"
        assert enricher.breakers["resolver"].state == "closed"


@pytest.mark.asyncio
async def test_pwc_client_raise_on_error_trips_enricher_breaker(tmp_path):
    """Verify PWC 503/network errors propagate when raise_on_error=True and trip enricher breaker."""
    clock = FakeClock()
    offline_provider = MagicMock(complete=AsyncMock(side_effect=RuntimeError("offline")))
    extractor = AbstractEntityExtractor(provider=offline_provider, db_path=str(tmp_path / "pwc_err.db"))
    if True:
        enricher = PaperEnricher(
            abstract_extractor=extractor,
            timeout=0.5,
            failure_threshold=2,
            cooldown_seconds=30.0,
            clock=clock,
        )

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = AsyncMock(side_effect=httpx.ConnectTimeout("pwc down"))

        raw_paper = {
            "id": "arxiv:2499.99993",
            "arxiv_id": "2499.99993",
            "title": "FlashAttention: Fast and Memory-Efficient Exact Attention",
            "abstract": "We propose FlashAttention evaluated on ImageNet.",
            "topics": ["Deep Learning"],
            "referenced_works": ["W1"],
            "year": 2024,
        }

        with patch("src.engines.paperswithcode.httpx.AsyncClient", return_value=mock_client):
            res1 = await enricher.enrich(raw_paper)
            assert enricher.breakers["paperswithcode"].consecutive_failures == 1
            assert enricher.breakers["paperswithcode"].state == "closed"
            assert "FlashAttention" in res1["methods"]

            res2 = await enricher.enrich(raw_paper)
            assert enricher.breakers["paperswithcode"].state == "open"
            assert "FlashAttention" in res2["methods"]

            calls_before = mock_client.get.call_count
            await enricher.enrich(raw_paper)
            assert mock_client.get.call_count == calls_before
