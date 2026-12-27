"""Proposal expansion package (Task 5 of 8)."""

from src.novelty.proposals.context import ProposalContext, build_proposal_context
from src.novelty.proposals.schemas import (
    LIST_SECTION_KEYS,
    MAX_LIST_ITEMS,
    SECTION_ORDER,
    TEXT_SECTION_LIMITS,
    render_proposal_markdown,
)
from src.novelty.proposals.service import (
    PROPOSAL_MAX_TOKENS,
    PROPOSAL_SYSTEM_PROMPT,
    PROPOSAL_TEMPERATURE,
    edit_proposal,
    expand_idea,
    get_default_proposal_store,
    get_proposal_with_stale,
    reset_expand_locks,
)
from src.novelty.proposals.store import MAX_VERSIONS_PER_IDEA, ProposalV2Store
from src.novelty.proposals.verify import build_prior_art_note, strip_newness_sentences, verify_proposal

__all__ = [
    "LIST_SECTION_KEYS",
    "MAX_LIST_ITEMS",
    "MAX_VERSIONS_PER_IDEA",
    "PROPOSAL_MAX_TOKENS",
    "PROPOSAL_SYSTEM_PROMPT",
    "PROPOSAL_TEMPERATURE",
    "ProposalContext",
    "ProposalV2Store",
    "SECTION_ORDER",
    "TEXT_SECTION_LIMITS",
    "build_prior_art_note",
    "build_proposal_context",
    "edit_proposal",
    "expand_idea",
    "get_default_proposal_store",
    "get_proposal_with_stale",
    "render_proposal_markdown",
    "reset_expand_locks",
    "strip_newness_sentences",
    "verify_proposal",
]
