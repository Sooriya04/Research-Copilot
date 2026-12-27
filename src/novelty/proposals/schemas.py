"""
src/novelty/proposals/schemas.py
File use: Section definitions, word limits, and pure markdown exporter for Task 5 proposals.
"""

from typing import Any, Dict, List, Optional

SECTION_ORDER: tuple[str, ...] = (
    "problem_statement",
    "motivation",
    "hypothesis",
    "proposed_method",
    "technical_details",
    "difference_from_prior_art",
    "experiment_plan",
    "expected_outcomes",
    "risks_and_limitations",
    "datasets",
    "baselines",
    "metrics",
)

TEXT_SECTION_LIMITS: Dict[str, int] = {
    "problem_statement": 70,
    "motivation": 80,
    "hypothesis": 40,
    "proposed_method": 170,
    "technical_details": 130,
    "difference_from_prior_art": 110,
    "experiment_plan": 130,
    "expected_outcomes": 60,
    "risks_and_limitations": 90,
}

LIST_SECTION_KEYS: tuple[str, ...] = ("datasets", "baselines", "metrics")
MAX_LIST_ITEMS = 6

SECTION_TITLES: Dict[str, str] = {
    "problem_statement": "Problem Statement",
    "motivation": "Motivation",
    "hypothesis": "Testable Hypothesis",
    "proposed_method": "Proposed Method",
    "technical_details": "Technical Details",
    "difference_from_prior_art": "Difference from Prior Art",
    "experiment_plan": "Experiment Plan",
    "expected_outcomes": "Expected Outcomes",
    "risks_and_limitations": "Risks and Limitations",
    "datasets": "Datasets",
    "baselines": "Baselines",
    "metrics": "Metrics",
}


def _format_grounding(grounding: Any) -> str:
    if not isinstance(grounding, list) or not grounding:
        return ""
    parts: List[str] = []
    for g in grounding:
        if not isinstance(g, dict):
            continue
        if g.get("paper") and g.get("field"):
            parts.append(f"{g['paper']} · {g['field']}")
        elif g.get("prior_art"):
            parts.append(f"prior art: {g['prior_art']}")
    return f" ({'; '.join(parts)})" if parts else ""


def render_proposal_markdown(
    proposal: Dict[str, Any],
    *,
    closest_papers: Optional[List[Dict[str, Any]]] = None,
    model: Optional[str] = None,
    created_at: Optional[str] = None,
) -> str:
    """Pure function rendering a proposal dict into clean Markdown."""
    lines: List[str] = [f"# {proposal.get('title') or 'Research Proposal'}"]
    if proposal.get("summary"):
        lines.extend(["", str(proposal["summary"]).strip()])
    if proposal.get("prior_art_note"):
        lines.extend(["", f"> **Prior-art check:** {proposal['prior_art_note']}"])

    sections = proposal.get("sections") or {}
    for key in SECTION_ORDER:
        sec = sections.get(key)
        if not isinstance(sec, dict):
            continue
        title = SECTION_TITLES.get(key, key)
        if key in LIST_SECTION_KEYS:
            items = sec.get("items") or []
            if not items:
                continue
            lines.extend(["", f"## {title}"])
            for it in items:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or "").strip()
                src = str(it.get("source") or "suggested")
                note = f" — {it['note']}" if it.get("note") else ""
                g_txt = _format_grounding(it.get("grounding"))
                lines.append(f"- **{name}** `[{src}]`{note}{g_txt}")
        else:
            text = str(sec.get("text") or "").strip()
            if not text:
                continue
            g_txt = _format_grounding(sec.get("grounding"))
            lines.extend(["", f"## {title}", f"{text}{g_txt}"])

    if closest_papers:
        lines.extend(["", "## Closest Prior Art"])
        for cp in closest_papers[:5]:
            if not isinstance(cp, dict):
                continue
            t = cp.get("title") or "Untitled"
            yr = cp.get("year") or "n/d"
            lbl = cp.get("label") or "related"
            url = cp.get("url")
            label_md = f"[{t}]({url})" if url else t
            diff = f" — {cp['differs']}" if cp.get("differs") else ""
            lines.append(f"- **{label_md}** ({yr}, `{lbl}`){diff}")

    footer_bits = []
    if created_at:
        footer_bits.append(str(created_at)[:10])
    if model:
        footer_bits.append(f"model: {model}")
    if footer_bits:
        lines.extend(["", "---", f"*Generated {' · '.join(footer_bits)}*"])

    return "\n".join(lines).strip() + "\n"
