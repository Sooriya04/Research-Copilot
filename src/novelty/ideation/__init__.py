"""Paper-Analysis-grounded Idea Generation package (Task 3 of 8)."""

from src.novelty.ideation.cache import IdeationCache, make_ideation_cache_key
from src.novelty.ideation.context import (
    AnalysisCell,
    IdeationContext,
    MAX_IDEATION_PAPERS,
    PaperAnalysisInput,
    build_ideation_context,
    strip_citations,
)
from src.novelty.ideation.generator import (
    IDEATION_MAX_TOKENS,
    IDEATION_SYSTEM_PROMPT,
    IDEATION_TEMPERATURE,
    build_ideation_messages,
    run_ideation_call,
)
from src.novelty.ideation.schemas import (
    DroppedIdea,
    IdeaCard,
    IdeaRef,
    IdeationResult,
    PROMPT_VERSION,
    PaperInputStatus,
    VALID_STRATEGIES,
    make_idea_id,
)
from src.novelty.ideation.service import generate_ideas
from src.novelty.ideation.verify import verify_ideas

__all__ = [
    "AnalysisCell",
    "DroppedIdea",
    "IDEATION_MAX_TOKENS",
    "IDEATION_SYSTEM_PROMPT",
    "IDEATION_TEMPERATURE",
    "IdeaCard",
    "IdeaRef",
    "IdeationCache",
    "IdeationContext",
    "IdeationResult",
    "MAX_IDEATION_PAPERS",
    "PROMPT_VERSION",
    "PaperAnalysisInput",
    "PaperInputStatus",
    "VALID_STRATEGIES",
    "build_ideation_context",
    "build_ideation_messages",
    "generate_ideas",
    "make_idea_id",
    "make_ideation_cache_key",
    "run_ideation_call",
    "strip_citations",
    "verify_ideas",
]
