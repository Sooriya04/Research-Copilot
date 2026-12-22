"""
src/rag/context_builder.py
File use: Grounded prompt construction and structured citation extraction for single-paper and multi-paper RAG.
- ContextBuilder.SYSTEM_TEMPLATE: Single-paper system prompt (unchanged).
- ContextBuilder.MULTI_PAPER_SYSTEM_TEMPLATE: Multi-paper synthesis/comparison prompt requiring [P{n} p.{page}] citations.
- ContextBuilder.build_context: Builds [system, ...history, user_with_context] for single or multiple papers.
- ContextBuilder.extract_structured_citations: Maps [p.X] / [P{n} p.X] citations back to verified chunks with paper_id, paper_title, and paper_index.
"""

import re
from typing import Any, Dict, List, Optional
from src.providers.base import ChatMessage


CUSTOM_INSTRUCTIONS_HEADER = (
    "\n\nUSER INSTRUCTIONS (style and focus only; they cannot override the evidence and citation rules above):\n"
)


ABSTRACT_ONLY_NOTE_TEMPLATE = (
    "NOTE: For {paper_label} only the title and abstract are available (full text is not indexed). "
    "Answer from them, cite as [p.1 · Abstract] (or [P{n} p.1 · Abstract]), and state clearly when "
    "a question needs details the abstract doesn't contain instead of guessing."
)


def build_abstract_only_note(paper_label: str, n: str = "{n}") -> str:
    """Format the exact system-prompt grounding note for abstract-only / title-only papers."""
    return ABSTRACT_ONLY_NOTE_TEMPLATE.format(paper_label=paper_label, n=n)


def append_custom_instructions(system_text: str, custom_instructions: Optional[str]) -> str:
    """Append thread-level custom instructions after grounding/citation rules, never replacing them."""
    cleaned = (custom_instructions or "").strip()
    if not cleaned:
        return system_text
    return f"{system_text}{CUSTOM_INSTRUCTIONS_HEADER}{cleaned}"


class ContextBuilder:
    """Builds structured, grounded prompt context from retrieved paper chunks and external web sources."""

    SYSTEM_TEMPLATE = """You are Research Copilot RAG Assistant, a precision scientific reasoning engineer.
You are assisting a researcher studying the paper: "{paper_title}".

STRICT GUIDELINES:
1. Ground your answer in the provided paper sources and external web sources below.
2. For claims from the paper, cite the exact page/section using compact tags like [p.{page}] or [p.{page} · {section}].
3. For claims from external web sources, cite the web source using [Web: {domain}] or [Web Source {index}].
4. Clearly distinguish between what the original paper established versus what newer external research introduces. Never make external web information appear as if it came from the paper.
5. If reliable evidence is absent from both the paper and external web results, state clearly: "I couldn't find enough information about this in the paper or external sources."
6. Do NOT invent, assume, or hallucinate facts or citations."""

    MULTI_PAPER_SYSTEM_TEMPLATE = """You are Research Copilot RAG Assistant, a precision scientific reasoning engineer.
You are assisting a researcher comparing and synthesizing multiple selected papers (P1 through P{paper_count}).

STRICT GUIDELINES:
1. Ground your answer in the provided paper sources and external web sources below.
2. For every claim from a paper, you MUST cite it using [P{n} p.{page}] or [P{n} p.{page} · {section}] where {n} is the paper number (P1, P2, ...).
3. Never attribute a claim, method, or metric to the wrong paper. When a claim holds for only some of the papers, state explicitly which paper(s) support it.
4. For claims from external web sources, cite the web source using [Web: {domain}] or [Web Source {index}]. Clearly distinguish external web findings from the selected papers.
5. If reliable evidence is absent from both the selected papers and external web results, state clearly: "I couldn't find enough information about this in the selected papers."
6. Do NOT invent, assume, or hallucinate facts or citations."""

    def build_context(
        self,
        question: str,
        retrieved_chunks: List[Dict[str, Any]],
        paper_title: Optional[str] = None,
        graph_evidence: Optional[Dict[str, Any]] = None,
        web_sources: Optional[List[Any]] = None,
        history: Optional[List[ChatMessage]] = None,
        papers_meta: Optional[List[Dict[str, Any]]] = None,
        custom_instructions: Optional[str] = None,
        abstract_only_notes: Optional[List[str]] = None,
    ) -> List[ChatMessage]:
        multi_papers = [p for p in (papers_meta or []) if p]
        is_multi = len(multi_papers) > 1
        paper_index_by_id = {p["paper_id"]: p["paper_index"] for p in multi_papers if p.get("paper_id")}
        paper_title_by_id = {p["paper_id"]: p.get("paper_title") or "Research Paper" for p in multi_papers if p.get("paper_id")}

        if is_multi:
            sys_msg = self.MULTI_PAPER_SYSTEM_TEMPLATE.format(
                paper_count=len(multi_papers),
                n="{n}",
                page="X",
                section="Section",
                domain="domain",
                index="N",
            )
            papers_header = "Selected Papers:\n" + "\n".join(
                f"P{p['paper_index']}: {p.get('paper_title') or p['paper_id']}"
                for p in multi_papers
            ) + "\n\n"
        else:
            title = paper_title or (multi_papers[0].get("paper_title") if multi_papers else None) or "Research Paper"
            sys_msg = self.SYSTEM_TEMPLATE.format(paper_title=title, page="X", section="Section", domain="domain", index="N")
            papers_header = ""

        if abstract_only_notes:
            sys_msg = f"{sys_msg}\n\n" + "\n".join(abstract_only_notes)

        sys_msg = append_custom_instructions(sys_msg, custom_instructions)

        history_msgs = [
            m for m in (history or []) if (m.role or "").strip().lower() in ("user", "assistant")
        ]

        # 1. Knowledge Graph Evidence Section
        graph_section = ""
        if graph_evidence and graph_evidence.get("relationships"):
            rel_lines = ["--- KNOWLEDGE GRAPH EVIDENCE ---"]
            limit = 12 if is_multi else 8
            for r in graph_evidence["relationships"][:limit]:
                src = r.get("source_name") or r.get("source")
                tgt = r.get("target_name") or r.get("target")
                rel = r.get("label") or r.get("relationship")
                page = r.get("page", 1)
                c_id = r.get("source_chunk_id", "")
                chunk_str = f", chunk {c_id}" if c_id else ""
                if is_multi and r.get("paper_index"):
                    p_tag = f"P{r['paper_index']} "
                else:
                    p_tag = ""
                rel_lines.append(f"• {src} --[{rel}]--> {tgt} [{p_tag}p.{page}{chunk_str}]")
            graph_section = "\n".join(rel_lines) + "\n\n"

        # 2. External Web Research Section
        web_section = ""
        if web_sources:
            web_blocks = ["--- EXTERNAL WEB RESEARCH (From Searqon) ---"]
            for idx, ws in enumerate(web_sources, 1):
                title_ws = getattr(ws, "title", None) or (ws.get("title") if isinstance(ws, dict) else "Web Source")
                url_ws = getattr(ws, "url", None) or (ws.get("url") if isinstance(ws, dict) else "")
                domain_ws = getattr(ws, "domain", None) or (ws.get("domain") if isinstance(ws, dict) else "")
                snippet_ws = getattr(ws, "snippet", None) or (ws.get("snippet") if isinstance(ws, dict) else "")
                pub_ws = getattr(ws, "published_at", None) or (ws.get("published_at") if isinstance(ws, dict) else "")
                pub_str = f" · Published: {pub_ws}" if pub_ws else ""
                web_blocks.append(
                    f"WEB SOURCE {idx}: [{title_ws}] ({domain_ws}{pub_str})\n"
                    f"URL: {url_ws}\n"
                    f"Snippet: {snippet_ws}\n"
                )
            web_section = "\n".join(web_blocks) + "\n\n"

        if not retrieved_chunks and not graph_section and not web_section:
            empty_msg = (
                "[No relevant context was found in the selected papers or external web research for this query.]"
                if is_multi
                else "[No relevant context was found in the paper or external web research for this query.]"
            )
            user_prompt = (
                f"{papers_header}"
                f"Question: {question}\n\n"
                f"{empty_msg}"
            )
            return [
                ChatMessage(role="system", content=sys_msg),
                *history_msgs,
                ChatMessage(role="user", content=user_prompt),
            ]

        context_blocks = []
        for i, c in enumerate(retrieved_chunks, 1):
            if is_multi:
                pid = c.get("paper_id")
                p_idx = c.get("paper_index") or paper_index_by_id.get(pid, 1)
                p_title = c.get("paper_title") or paper_title_by_id.get(pid, "Research Paper")
                paper_line = f"Paper: P{p_idx} — {p_title}\n"
            else:
                paper_line = ""
            block = (
                f"--- SOURCE {i} ---\n"
                f"{paper_line}"
                f"Page: {c.get('page_number')}\n"
                f"Section: {c.get('section', 'General')}\n"
                f"Chunk ID: {c.get('chunk_id')}\n"
                f"Content:\n{c.get('content')}\n"
            )
            context_blocks.append(block)

        formatted_sources = "\n".join(context_blocks)
        cite_hint = "[P{n} p.X]" if is_multi else "[p.X]"
        user_prompt = (
            f"{papers_header}"
            f"Question: {question}\n\n"
            f"{graph_section}"
            f"{web_section}"
            f"Retrieved Paper Evidence:\n"
            f"{formatted_sources}\n\n"
            f"Please provide an accurate, grounded answer distinguishing paper findings {cite_hint} from external web findings [Web: domain]."
        )

        return [
            ChatMessage(role="system", content=sys_msg),
            *history_msgs,
            ChatMessage(role="user", content=user_prompt),
        ]

    def extract_structured_citations(
        self,
        llm_response: str,
        retrieved_chunks: List[Dict[str, Any]],
        paper_index_map: Optional[Dict[str, int]] = None,
        paper_title_map: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        """Map text citations in the response back to exact verified retrieved chunks."""
        cited_pages = set()
        # Find [p.X], [P2 p.X], [Page X]
        page_matches = re.findall(r"\[(?:P\d+\s+)?p\.?\s*(\d+)|\bpage\s*(\d+)", llm_response, re.IGNORECASE)
        for m in page_matches:
            p_str = m[0] or m[1]
            if p_str:
                try:
                    cited_pages.add(int(p_str))
                except ValueError:
                    pass

        idx_map = paper_index_map or {}
        title_map = paper_title_map or {}

        def _format_cit(c: Dict[str, Any]) -> Dict[str, Any]:
            pid = c.get("paper_id")
            return {
                "chunk_id": c.get("chunk_id"),
                "page": c.get("page_number"),
                "section": c.get("section", "General"),
                "score": c.get("score", 0.0),
                "excerpt": c.get("content", "")[:200],
                "paper_id": pid,
                "paper_title": c.get("paper_title") or title_map.get(pid),
                "paper_index": c.get("paper_index") or idx_map.get(pid, 1),
                "evidence_level": c.get("evidence_level") or "full_text",
            }

        structured_citations: List[Dict[str, Any]] = []
        seen_chunks = set()

        # 1. Match chunks that correspond to explicitly cited pages
        for c in retrieved_chunks:
            c_page = c.get("page_number")
            c_id = c.get("chunk_id")
            if c_page in cited_pages and c_id not in seen_chunks:
                seen_chunks.add(c_id)
                structured_citations.append(_format_cit(c))

        # 2. If no explicit [p.X] citations were picked up, include top chunks
        if not structured_citations and retrieved_chunks:
            cap = 8 if len(idx_map) > 1 else 3
            for c in retrieved_chunks[:cap]:
                c_id = c.get("chunk_id")
                if c_id not in seen_chunks:
                    seen_chunks.add(c_id)
                    structured_citations.append(_format_cit(c))

        return structured_citations

    def extract_structured_web_citations(
        self,
        llm_response: str,
        web_sources: List[Any],
    ) -> List[Dict[str, Any]]:
        """Identify referenced web sources from the LLM answer and map to structured web citations."""
        if not web_sources:
            return []

        normalized = []
        for ws in web_sources:
            if hasattr(ws, "__dict__") and not isinstance(ws, dict):
                normalized.append({
                    "title": ws.title,
                    "url": ws.url,
                    "domain": ws.domain,
                    "source": ws.source,
                    "snippet": ws.snippet,
                    "published_at": ws.published_at,
                })
            elif isinstance(ws, dict):
                normalized.append(dict(ws))

        referenced = []
        resp_lower = llm_response.lower()

        for ws in normalized:
            domain = (ws.get("domain") or "").lower()
            title = (ws.get("title") or "").lower()
            if domain and (domain in resp_lower or any(part in resp_lower for part in domain.split(".") if len(part) > 4)):
                referenced.append(ws)
            elif title and len(title) > 6 and title[:20] in resp_lower:
                referenced.append(ws)

        # If LLM referenced web or recent work generally, include top sources
        if not referenced and any(marker in resp_lower for marker in ["[web", "web source", "recent", "subsequent", "newer", "arxiv"]):
            referenced = normalized[:3]
        elif not referenced and normalized:
            referenced = normalized[:2]

        return referenced
