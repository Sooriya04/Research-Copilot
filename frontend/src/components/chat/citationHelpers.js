/**
 * Pure multi-paper citation, grouping, tinting, and scope-limit helpers.
 * Kept framework-free so both React components and node --test can import directly.
 */

export const MAX_CHAT_PAPERS = 5;

/**
 * Normalize backend `papers[]` array into `[{ paperId, index, title }]`.
 * Tolerates both `{index, paper_id, title}` and `{paper_index, paper_title, paperId}`,
 * as well as missing/non-array inputs.
 */
export function normalizePapersList(papers) {
  if (!Array.isArray(papers)) return [];
  const out = [];
  for (let i = 0; i < papers.length; i += 1) {
    const p = papers[i];
    if (!p || typeof p !== 'object') continue;
    const rawIdx = p.index ?? p.paper_index ?? p.paperIndex;
    const parsedIdx = Number.parseInt(rawIdx, 10);
    const index = Number.isFinite(parsedIdx) && parsedIdx > 0 ? parsedIdx : i + 1;
    const paperId = p.paper_id || p.paperId || p.id || null;
    const title = p.title || p.paper_title || p.paperTitle || paperId || `Paper ${index}`;
    const chunksUsed = typeof p.chunks_used === 'number' ? p.chunks_used : null;
    out.push({
      paperId,
      index,
      title,
      ...(chunksUsed !== null ? { chunksUsed } : {}),
    });
  }
  return out;
}

export function isAbstractEvidence(level) {
  return level === 'abstract_only' || level === 'title_only';
}

export function isDiscoveryPaperId(rawId) {
  const s = String(rawId || '').trim();
  if (!s) return false;
  return /^(?:https?:\/\/(?:www\.)?openalex\.org\/|openalex:|https?:\/\/(?:dx\.)?doi\.org\/|doi:|10\.\d{4,9}\/|https?:\/\/(?:export\.)?arxiv\.org\/|arxiv:|\d{4}\.\d{4,5}(?:v\d+)?(?:\.pdf)?$)/i.test(
    s
  );
}

/**
 * Derive minimal per-paper states from message citations (used for history-loaded
 * messages that don't persist `paper_states`). No in-flight ingest stage text.
 */
export function derivePaperStatesFromCitations(citations = []) {
  if (!Array.isArray(citations) || citations.length === 0) return [];
  const byKey = new Map();
  for (const c of citations) {
    if (!c || typeof c !== 'object') continue;
    const key = c.paper_id || (c.paper_index != null ? `idx:${c.paper_index}` : 'default');
    const level = c.evidence_level || 'full_text';
    const existing = byKey.get(key);
    if (!existing) {
      byKey.set(key, {
        paper_id: c.paper_id || null,
        state: level,
        title: c.paper_title || c.paper_id || 'Paper',
      });
    } else if (existing.state === 'full_text' && isAbstractEvidence(level)) {
      existing.state = level;
    }
  }
  return Array.from(byKey.values());
}

/**
 * Format the muted notice above an assistant message when any paper is abstract_only/title_only.
 * When `paperStates` is absent (history reload), derives states from `citations`.
 */
export function formatPaperStatesNotice(paperStates = [], citations = null) {
  const sourceStates =
    Array.isArray(paperStates) && paperStates.length > 0
      ? paperStates
      : derivePaperStatesFromCitations(citations);
  if (sourceStates.length === 0) return null;
  const usable = sourceStates.filter((ps) => ps && ps.state && ps.state !== 'missing');
  const affected = usable.filter((ps) => isAbstractEvidence(ps.state));
  if (affected.length === 0) return null;

  const tooltip = affected
    .map((ps) => ps.title || ps.paper_id || 'Paper')
    .filter(Boolean)
    .join(', ');

  const inFlight = affected.find(
    (ps) => ps.ingest && (ps.ingest.state === 'queued' || ps.ingest.state === 'running')
  );

  if (usable.length === 1) {
    const only = affected[0];
    if (inFlight) {
      const stageRaw = inFlight.ingest.stage || inFlight.ingest.state;
      const stageText = stageRaw ? `${stageRaw}…` : 'in progress…';
      return {
        text: `Answering from the abstract — reading the full paper (${stageText})`,
        tooltip,
      };
    }
    return {
      text:
        only.state === 'title_only'
          ? 'Only the title is available for this paper'
          : "Answering from the abstract only (full text isn't indexed)",
      tooltip,
    };
  }
  if (inFlight) {
    return {
      text: `${affected.length} of ${usable.length} papers: abstract only — reading full papers in background`,
      tooltip,
    };
  }
  return {
    text: `${affected.length} of ${usable.length} papers: abstract only`,
    tooltip,
  };
}

/**
 * Pure helper to remove a failing paper from the current scope selection.
 */
export function removePaperFromScope(paperIds = [], targetPaperId = null) {
  const list = Array.isArray(paperIds) ? paperIds : [];
  if (!targetPaperId) {
    return { nextPaperIds: [], nextScopeMode: 'single' };
  }
  const nextPaperIds = list.filter((id) => id !== targetPaperId);
  return {
    nextPaperIds,
    nextScopeMode: nextPaperIds.length > 1 ? 'selected' : 'single',
  };
}

/**
 * Stable 1..5 tint slot for a 1-based paper index, cycling safely beyond 5.
 * Returns null if index is not a positive integer.
 */
export function getPaperTintIndex(paperIndex) {
  const n = Number.parseInt(paperIndex, 10);
  if (!Number.isFinite(n) || n < 1) return null;
  return ((n - 1) % 5) + 1;
}

export function truncateTitle(title, maxLen = 60) {
  const s = String(title || '').trim();
  if (s.length <= maxLen) return s;
  return `${s.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`;
}

function escapeAttr(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/**
 * Replace inline citation tags outside <pre>/<code> blocks with clickable chips.
 * Supports multi-paper `[P2 p.4]` / `[P2 p.4 · Methods]`, single-paper `[p.4]` / `[p.4 · Methods]`,
 * and web `[Web: domain]` / `[Web Source N]`.
 */
export function injectCitationChips(
  html,
  { papers = [], citations = [], enablePaper = true, enableWeb = true } = {}
) {
  if (!html) return '';
  if (!enablePaper && !enableWeb) return html;

  const normPapers = normalizePapersList(papers);
  const paperByIndex = new Map(normPapers.map((p) => [p.index, p]));
  const citsList = Array.isArray(citations) ? citations : [];

  const findCitationEvidence = (pIdx, paperId, page) => {
    const pg = Number(page);
    const match = citsList.find((c) => {
      if (Number(c?.page) !== pg) return false;
      if (pIdx != null && c?.paper_index != null) return Number(c.paper_index) === pIdx;
      if (paperId && c?.paper_id) return c.paper_id === paperId;
      return true;
    });
    return match?.evidence_level || 'full_text';
  };

  const preStash = [];
  let out = String(html).replace(/<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>/gi, (m) => {
    const ph = `@@@HTML_CODE_${preStash.length}@@@`;
    preStash.push(m);
    return ph;
  });

  if (enablePaper) {
    // Multi-paper: [P2 p.4] or [P2 p.4 · Methods]
    out = out.replace(
      /\[P(\d+)\s+p\.?\s*(\d+)(?:\s*[·•-]\s*([^\]]+))?\]/gi,
      (_, pIdxRaw, page, section) => {
        const pIdx = Number.parseInt(pIdxRaw, 10);
        const sec = (section || '').trim();
        const label = `P${pIdx} · p.${page}`;
        const resolved = paperByIndex.get(pIdx);

        if (!resolved) {
          const tip = sec ? `p.${page} · ${sec}` : `p.${page}`;
          return `<span class="rc-inline-cite paper untinted" title="${escapeAttr(tip)}">${label}</span>`;
        }

        const tint = getPaperTintIndex(pIdx);
        const evLevel = findCitationEvidence(pIdx, resolved.paperId, page);
        const isAbs = isAbstractEvidence(evLevel);
        const shortTitle = truncateTitle(resolved.title, 60);
        const tipBase = sec
          ? `${shortTitle} · p.${page} · ${sec}`
          : `${shortTitle} · p.${page}`;
        const tip = isAbs ? `${tipBase} (from abstract)` : tipBase;
        const secAttr = sec ? ` data-cite-section="${escapeAttr(sec)}"` : '';
        const pidAttr = resolved.paperId ? ` data-cite-paper-id="${escapeAttr(resolved.paperId)}"` : '';
        const absClass = isAbs ? ' abstract-only' : '';
        const absSuffix = isAbs ? '<span class="rc-cite-abs-tag">abs</span>' : '';
        return `<button type="button" class="rc-inline-cite paper rc-cite-tint-${tint}${absClass}" data-cite-type="paper" data-cite-paper-idx="${pIdx}"${pidAttr} data-cite-page="${page}"${secAttr} data-cite-evidence="${escapeAttr(evLevel)}" title="${escapeAttr(tip)}">${label}${absSuffix}</button>`;
      }
    );

    // Single-paper: [p.4] or [p.4 · Methods]
    out = out.replace(
      /\[p\.?\s*(\d+)(?:\s*[·•-]\s*([^\]]+))?\]/gi,
      (_, page, section) => {
        const sec = (section || '').trim();
        const evLevel = findCitationEvidence(null, null, page);
        const isAbs = isAbstractEvidence(evLevel);
        const secAttr = sec ? ` data-cite-section="${escapeAttr(sec)}"` : '';
        const label = sec ? `p.${page} · ${sec}` : `p.${page}`;
        const tip = isAbs ? `${label} (from abstract)` : '';
        const tipAttr = tip ? ` title="${escapeAttr(tip)}"` : '';
        const absClass = isAbs ? ' abstract-only' : '';
        const absSuffix = isAbs ? '<span class="rc-cite-abs-tag">abs</span>' : '';
        return `<button type="button" class="rc-inline-cite paper${absClass}" data-cite-type="paper" data-cite-page="${page}"${secAttr} data-cite-evidence="${escapeAttr(evLevel)}"${tipAttr}>${label}${absSuffix}</button>`;
      }
    );
  }

  if (enableWeb) {
    out = out.replace(/\[Web:\s*([^\]]+)\]/gi, (_, domain) => {
      const cleanDom = domain.trim();
      return `<button type="button" class="rc-inline-cite web" data-cite-type="web" data-cite-domain="${escapeAttr(cleanDom)}"><span class="rc-inline-cite-globe" aria-hidden="true">🌐</span><span>${cleanDom}</span></button>`;
    });

    out = out.replace(/\[Web Source\s+(\d+)\]/gi, (_, idx) => {
      return `<button type="button" class="rc-inline-cite web" data-cite-type="web-idx" data-cite-index="${idx}"><span class="rc-inline-cite-globe" aria-hidden="true">🌐</span><span>Web ${idx}</span></button>`;
    });
  }

  return out.replace(/@@@HTML_CODE_(\d+)@@@/g, (_, idx) => preStash[Number(idx)] || '');
}

/**
 * Resolve a clicked inline citation chip to a target `{ paperId, page, section, title, citation }`.
 */
export function resolveCitationTarget(
  chip,
  citations = [],
  papers = [],
  fallbackPaperId = null,
  fallbackPaperTitle = null
) {
  const page = Number(chip?.page) || 1;
  const section = chip?.section || '';
  const paperIndex = chip?.paperIndex != null ? Number(chip.paperIndex) : null;
  const normPapers = normalizePapersList(papers);
  const paperMeta =
    (paperIndex != null ? normPapers.find((p) => p.index === paperIndex) : null) ||
    (chip?.paperId ? normPapers.find((p) => p.paperId === chip.paperId) : null) ||
    null;

  const targetPaperId = chip?.paperId || paperMeta?.paperId || null;

  const match =
    (Array.isArray(citations)
      ? citations.find((c) => {
          const samePage = Number(c.page) === page;
          if (!samePage) return false;
          if (paperIndex != null && c.paper_index != null) {
            return Number(c.paper_index) === paperIndex;
          }
          if (targetPaperId && c.paper_id) {
            return c.paper_id === targetPaperId;
          }
          return true;
        })
      : null) || null;

  const resolvedPaperId =
    match?.paper_id || targetPaperId || (paperIndex == null ? fallbackPaperId : null);
  const resolvedTitle =
    match?.paper_title || paperMeta?.title || (paperIndex == null ? fallbackPaperTitle : null);
  const evidenceLevel = match?.evidence_level || chip?.evidenceLevel || 'full_text';
  const openIn = isAbstractEvidence(evidenceLevel) || !resolvedPaperId ? 'drawer' : 'reader';

  return {
    paperId: resolvedPaperId,
    paperIndex: match?.paper_index ?? paperIndex,
    page: match?.page || page,
    section: match?.section || section,
    title: resolvedTitle,
    excerpt: match?.excerpt || match?.quote || '',
    highlight_rects: match?.highlight_rects || [],
    evidence_level: evidenceLevel,
    openIn,
    citation: match || {
      page,
      section,
      paper_id: resolvedPaperId,
      paper_title: resolvedTitle,
      paper_index: paperIndex,
      excerpt: '',
      evidence_level: evidenceLevel,
    },
  };
}

/**
 * Group citations by paper for multi-paper sources list.
 * Preserves paper order from `papers` when available.
 */
export function groupCitationsByPaper(citations = [], papers = []) {
  const normPapers = normalizePapersList(papers);
  const metaById = new Map();
  const metaByIndex = new Map();
  for (const p of normPapers) {
    if (p.paperId) metaById.set(p.paperId, p);
    metaByIndex.set(p.index, p);
  }

  const groups = new Map();
  for (const c of citations || []) {
    if (!c) continue;
    const pIdx = c.paper_index != null ? Number(c.paper_index) : null;
    const meta =
      (pIdx != null ? metaByIndex.get(pIdx) : null) ||
      (c.paper_id ? metaById.get(c.paper_id) : null) ||
      null;
    const key = c.paper_id || (meta ? `idx:${meta.index}` : `title:${c.paper_title || 'Paper'}`);
    if (!groups.has(key)) {
      const idx = meta?.index ?? pIdx ?? groups.size + 1;
      groups.set(key, {
        key,
        paperId: c.paper_id || meta?.paperId || null,
        paperIndex: idx,
        tintIndex: getPaperTintIndex(idx),
        title: c.paper_title || meta?.title || `Paper ${idx}`,
        items: [],
      });
    }
    groups.get(key).items.push(c);
  }

  return Array.from(groups.values()).sort((a, b) => (a.paperIndex || 99) - (b.paperIndex || 99));
}

/**
 * Enforce max-5 paper selection limit for UI checkboxes.
 */
export function togglePaperSelection(selectedIds = [], paperId, max = MAX_CHAT_PAPERS) {
  const list = Array.isArray(selectedIds) ? selectedIds : [];
  if (list.includes(paperId)) {
    return list.filter((id) => id !== paperId);
  }
  if (list.length >= max) {
    return list;
  }
  return [...list, paperId];
}
