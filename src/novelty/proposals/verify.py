"""
src/novelty/proposals/verify.py
File use: Deterministic in-code verification and post-processing for expanded proposals.
- Removes invalid grounding refs.
- Retags "paper"-labeled datasets/baselines/metrics missing from context to "suggested".
- Strips sentences containing newness claims and counts them.
- Enforces closest-paper mentions or status prefix in `difference_from_prior_art`.
- Removes unsupported numbers in `expected_outcomes` and trims word limits.
- Builds code-only `prior_art_note` (never contains "novel").
"""

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from src.novelty.proposals.schemas import (
    LIST_SECTION_KEYS,
    MAX_LIST_ITEMS,
    SECTION_ORDER,
    TEXT_SECTION_LIMITS,
)

_NEWNESS_RE = re.compile(
    r"\b(?:novel|novelty|first to|unexplored|never been|no prior work|to the best of our knowledge)\b",
    re.IGNORECASE,
)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?%?\b")

_PRIOR_ART_PREFIX_MAP: Dict[Optional[str], str] = {
    None: "Prior-art check: not yet performed.",
    "skipped": "Prior-art check: skipped by user.",
    "insufficient_search": "Prior-art check: coverage was insufficient to rule out overlap.",
}


def _norm(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _in_corpus(needle: str, corpus_norm: str) -> bool:
    nn = _norm(needle)
    if not nn or not corpus_norm:
        return False
    if nn in corpus_norm:
        return True
    toks = nn.split()
    c_toks = corpus_norm.split()
    if not toks:
        return False
    matched = 0
    pos = 0
    for qt in toks:
        while pos < len(c_toks) and c_toks[pos] != qt:
            pos += 1
        if pos < len(c_toks):
            matched += 1
            pos += 1
    return (matched / len(toks)) >= 0.9


def strip_newness_sentences(text: str) -> Tuple[str, int]:
    """Remove sentences containing prohibited newness claims. Returns (cleaned, removed_count)."""
    if not text or not _NEWNESS_RE.search(text):
        return text, 0
    sents = _SENT_SPLIT_RE.split(text.strip())
    kept = []
    removed = 0
    for s in sents:
        if _NEWNESS_RE.search(s):
            removed += 1
        else:
            kept.append(s)
    return " ".join(kept).strip(), removed


def _trim_words(text: str, max_words: int, key: str, warnings: List[str]) -> str:
    words = [w for w in text.strip().split() if w]
    if len(words) > max_words:
        warnings.append(f"{key} trimmed to {max_words} words")
        return " ".join(words[:max_words])
    return " ".join(words)


def _filter_grounding(
    raw_grounding: Any,
    valid_refs: Set[Tuple[str, str]],
    valid_prior_art: Set[str],
) -> Tuple[List[Dict[str, Any]], int]:
    if not isinstance(raw_grounding, list):
        return [], 0
    kept: List[Dict[str, Any]] = []
    dropped = 0
    for g in raw_grounding:
        if not isinstance(g, dict):
            dropped += 1
            continue
        if g.get("paper") and g.get("field"):
            lbl = str(g["paper"]).strip().upper()
            fk = str(g["field"]).strip().lower()
            if (lbl, fk) in valid_refs:
                kept.append({"paper": lbl, "field": fk})
            else:
                dropped += 1
        elif g.get("prior_art"):
            pa_low = str(g["prior_art"]).strip().lower()
            if any(pa_low in vp or vp in pa_low for vp in valid_prior_art):
                kept.append({"prior_art": str(g["prior_art"]).strip()})
            else:
                dropped += 1
        else:
            dropped += 1
    return kept, dropped


def _strip_unsupported_numbers(text: str, corpus: str, warnings: List[str]) -> str:
    if not text:
        return text
    corpus_nums = set(_NUM_RE.findall(corpus or ""))
    sents = _SENT_SPLIT_RE.split(text.strip())
    kept: List[str] = []
    removed = False
    for s in sents:
        nums = _NUM_RE.findall(s)
        bad = [n for n in nums if n not in corpus_nums]
        if bad:
            removed = True
            # Drop sentence if it relies on an unsupported numeric claim
            continue
        kept.append(s)
    if removed:
        warnings.append("removed unsupported number")
    return " ".join(kept).strip()


def build_prior_art_note(verdict: Optional[Dict[str, Any]]) -> str:
    """Code-built prior-art note (never contains the word 'novel')."""
    if not verdict or not isinstance(verdict, dict):
        return "Prior-art check was not performed for this idea."
    st = verdict.get("status")
    cov = verdict.get("coverage") or {}
    searched = cov.get("papers_searched", 0)
    srcs = [s.get("name") for s in (cov.get("sources") or []) if isinstance(s, dict) and s.get("status") == "ok"]
    src_txt = ", ".join(srcs) if srcs else "configured sources"
    if st == "no_close_match":
        return f"No close match found among {searched} papers searched across {src_txt}."
    if st in ("close_match", "partial_overlap"):
        return f"Status: {st.replace('_', ' ')} ({searched} papers searched across {src_txt})."
    if st == "insufficient_search":
        return f"Coverage insufficient ({searched} papers searched across {src_txt})."
    return f"Prior-art status: {st or 'not checked'}."


def verify_section(
    key: str,
    raw_sec: Any,
    *,
    corpus: str,
    corpus_norm: str,
    valid_refs: Set[Tuple[str, str]],
    valid_prior_art: Set[str],
    warnings: List[str],
) -> Tuple[Dict[str, Any], int, int, bool]:
    """Verify one section. Returns (clean_section, removed_newness_cnt, dropped_refs_cnt, retagged_any)."""
    retagged_any = False
    removed_newness = 0
    dropped_refs = 0

    if key in LIST_SECTION_KEYS:
        raw_items = raw_sec.get("items") if isinstance(raw_sec, dict) else (raw_sec if isinstance(raw_sec, list) else [])
        clean_items: List[Dict[str, Any]] = []
        for it in (raw_items or [])[:MAX_LIST_ITEMS]:
            if isinstance(it, str):
                name = it.strip()
                src = "suggested"
                note = None
                g_raw = []
            elif isinstance(it, dict):
                name = str(it.get("name") or "").strip()
                src = "paper" if str(it.get("source") or "").lower() == "paper" else "suggested"
                note = str(it.get("note")).strip() if it.get("note") else None
                g_raw = it.get("grounding") or []
            else:
                continue
            if not name:
                continue
            if src == "paper" and not _in_corpus(name, corpus_norm):
                src = "suggested"
                retagged_any = True
            g_clean, d_cnt = _filter_grounding(g_raw, valid_refs, valid_prior_art)
            dropped_refs += d_cnt
            item_out: Dict[str, Any] = {"name": name, "source": src, "grounding": g_clean}
            if note:
                cleaned_note, n_cnt = strip_newness_sentences(note)
                removed_newness += n_cnt
                if cleaned_note:
                    item_out["note"] = cleaned_note
            clean_items.append(item_out)
        return {"items": clean_items}, removed_newness, dropped_refs, retagged_any

    raw_text = ""
    raw_g: Any = []
    if isinstance(raw_sec, dict):
        raw_text = str(raw_sec.get("text") or "").strip()
        raw_g = raw_sec.get("grounding") or []
    elif isinstance(raw_sec, str):
        raw_text = raw_sec.strip()

    text, n_cnt = strip_newness_sentences(raw_text)
    removed_newness += n_cnt
    if key == "expected_outcomes":
        text = _strip_unsupported_numbers(text, corpus, warnings)
    limit = TEXT_SECTION_LIMITS.get(key, 120)
    text = _trim_words(text, limit, key, warnings)
    g_clean, d_cnt = _filter_grounding(raw_g, valid_refs, valid_prior_art)
    dropped_refs += d_cnt
    return {"text": text, "grounding": g_clean}, removed_newness, dropped_refs, retagged_any


def verify_proposal(
    *,
    card: Dict[str, Any],
    raw_proposal: Dict[str, Any],
    verdict: Optional[Dict[str, Any]],
    corpus: str,
    valid_refs: Set[Tuple[str, str]],
    valid_prior_art: Set[str],
    closest_papers: List[Dict[str, Any]],
    evidence_level: str,
    base_warnings: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], str]:
    """Run full verification pass over a parsed proposal dict. Returns (proposal_dict, status)."""
    warnings = list(base_warnings or [])
    corpus_norm = _norm(corpus)
    raw_sections = raw_proposal.get("sections") if isinstance(raw_proposal.get("sections"), dict) else raw_proposal
    sections_out: Dict[str, Any] = {}
    total_newness = 0
    total_dropped_refs = 0
    retagged_any = False
    missing_sections: List[str] = []

    for key in SECTION_ORDER:
        clean_sec, rn, dr, rt = verify_section(
            key,
            raw_sections.get(key) if isinstance(raw_sections, dict) else None,
            corpus=corpus,
            corpus_norm=corpus_norm,
            valid_refs=valid_refs,
            valid_prior_art=valid_prior_art,
            warnings=warnings,
        )
        total_newness += rn
        total_dropped_refs += dr
        retagged_any = retagged_any or rt
        if key in LIST_SECTION_KEYS:
            if not clean_sec.get("items"):
                missing_sections.append(key)
        else:
            if not (clean_sec.get("text") or "").strip():
                missing_sections.append(key)
        sections_out[key] = clean_sec

    # difference_from_prior_art code-level enforcement
    v_status = (verdict or {}).get("status") if isinstance(verdict, dict) else None
    diff_sec = sections_out["difference_from_prior_art"]
    diff_text = diff_sec.get("text") or ""

    if v_status in ("close_match", "partial_overlap") and closest_papers:
        dt_low = diff_text.lower()
        appended: List[str] = []
        for cp in closest_papers[:5]:
            cp_title = str(cp.get("title") or "").strip()
            if not cp_title:
                continue
            short_toks = [t for t in _norm(cp_title).split() if len(t) > 3][:3]
            mentioned = cp_title.lower() in dt_low or (short_toks and all(t in dt_low for t in short_toks))
            if not mentioned:
                yr = cp.get("year") or "n/d"
                differs = (cp.get("differs") or "Differs in approach.").strip().rstrip(".")
                appended.append(f"Compared with {cp_title} ({yr}): {differs}.")
        if appended:
            diff_text = (diff_text + " " + " ".join(appended)).strip()
    elif v_status in _PRIOR_ART_PREFIX_MAP:
        prefix = _PRIOR_ART_PREFIX_MAP[v_status]
        if not diff_text.startswith(prefix):
            diff_text = f"{prefix} {diff_text}".strip()

    diff_sec["text"] = diff_text
    if diff_text and "difference_from_prior_art" in missing_sections:
        missing_sections.remove("difference_from_prior_art")

    if total_newness > 0:
        warnings.append(f"removed novelty claim ({total_newness})")
    if total_dropped_refs > 0:
        warnings.append(f"removed {total_dropped_refs} invalid grounding ref(s)")
    if retagged_any:
        warnings.append("retagged unverified 'paper' list item(s) to 'suggested'")
    if missing_sections:
        warnings.append(f"missing section(s): {', '.join(missing_sections)}")

    summary_raw = str(raw_proposal.get("summary") or card.get("summary") or "").strip()
    summary_clean, sum_n = strip_newness_sentences(summary_raw)
    if sum_n:
        warnings.append(f"removed novelty claim ({sum_n})")
    summary_clean = _trim_words(summary_clean or str(card.get("summary") or ""), 40, "summary", warnings)

    proposal_out = {
        "idea_id": card.get("id") or "",
        "title": card.get("title") or "Research Proposal",
        "summary": summary_clean,
        "evidence_level": evidence_level,
        "prior_art_note": build_prior_art_note(verdict),
        "sections": sections_out,
        "warnings": warnings,
    }
    status = "done" if not missing_sections else "partial"
    return proposal_out, status
