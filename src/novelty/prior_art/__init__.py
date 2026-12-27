"""Prior-art verification package (new check pipeline + legacy PriorArtVerifier re-export)."""

from src.novelty.prior_art.cache import PriorArtCheckCache, make_prior_art_cache_key
from src.novelty.prior_art.judge import judge_candidates, parse_judge_output, verify_quote_in_candidate
from src.novelty.prior_art.legacy import PriorArtVerifier
from src.novelty.prior_art.prefilter import prefilter_candidates
from src.novelty.prior_art.queries import fallback_queries, write_queries
from src.novelty.prior_art.schemas import (
    Candidate,
    ClosestPaper,
    Coverage,
    CoverageSource,
    IdeaInput,
    Judgement,
    PROMPT_VERSION,
    Verdict,
)
from src.novelty.prior_art.service import check_idea, check_idea_with_timings, check_ideas
from src.novelty.prior_art.verdict import compute_verdict

__all__ = [
    "Candidate",
    "ClosestPaper",
    "Coverage",
    "CoverageSource",
    "IdeaInput",
    "Judgement",
    "PROMPT_VERSION",
    "PriorArtCheckCache",
    "PriorArtVerifier",
    "Verdict",
    "check_idea",
    "check_idea_with_timings",
    "check_ideas",
    "compute_verdict",
    "fallback_queries",
    "judge_candidates",
    "make_prior_art_cache_key",
    "parse_judge_output",
    "prefilter_candidates",
    "verify_quote_in_candidate",
    "write_queries",
]
