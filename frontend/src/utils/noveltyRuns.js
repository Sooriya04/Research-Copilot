/**
 * Pure data layer, SSE client, reducer, view-model helpers, ranking, polling,
 * options persistence, and mock mode for the Research Ideas page (/ideas).
 * Reuses iterateSseStream from chat/streamClient.js.
 */

import { iterateSseStream } from '../components/chat/streamClient.js';

export const IDEAS_OPTIONS_KEY = 'rc.ideas.options';
export const MAX_IDEAS_PAPERS = 8;
export const MAX_NOTE_LENGTH = 2000;
export const MAX_FOCUS_LENGTH = 300;
export const MIN_IDEAS_COUNT = 3;
export const MAX_IDEAS_COUNT = 12;

export const STRATEGY_LABELS = {
  gap_filling: 'Fills a gap',
  combination: 'Combination',
  contradiction: 'Resolves a conflict',
  extension: 'Extension',
};

export const STRATEGY_KEYS = Object.keys(STRATEGY_LABELS);

export const FIELD_LABELS = {
  objective: 'Objective',
  methodology: 'Methodology',
  algorithms: 'Algorithms',
  novelty: 'Contributions',
  experiments: 'Experiments',
  metrics: 'Metrics',
  results: 'Results',
  limitations: 'Limitations',
};

export const CLOSEST_LABEL_MAP = {
  same_idea: 'same idea',
  partial_overlap: 'partial',
  background: 'background',
  unrelated: 'unrelated',
};

export const VERDICT_BADGE_COPY = {
  no_close_match: {
    key: 'no_close_match',
    label: 'No close match found',
    tone: 'green',
    icon: 'check',
  },
  insufficient_search: {
    key: 'insufficient_search',
    label: 'Search incomplete',
    tone: 'neutral',
    icon: 'help',
  },
  partial_overlap: {
    key: 'partial_overlap',
    label: 'Partial overlap',
    tone: 'amber',
    icon: 'alert',
  },
  close_match: {
    key: 'close_match',
    label: 'Close match exists',
    tone: 'red',
    icon: 'x',
  },
  pending: {
    key: 'pending',
    label: 'Checking…',
    tone: 'pending',
    icon: 'spinner',
  },
  running: {
    key: 'running',
    label: 'Checking…',
    tone: 'pending',
    icon: 'spinner',
  },
  failed: {
    key: 'failed',
    label: 'Check failed',
    tone: 'red',
    icon: 'alert',
  },
  skipped: {
    key: 'skipped',
    label: 'Not checked',
    tone: 'neutral',
    icon: 'minus',
  },
};

export const VERDICT_INFO_TOOLTIP = 'A literature check, not a proof of originality.';

export const VERDICT_RANK_ORDER = {
  no_close_match: 0,
  insufficient_search: 1,
  partial_overlap: 2,
  close_match: 3,
};

export const FILTER_CHIPS = [
  { key: 'all', label: 'All' },
  { key: 'no_close_match', label: 'No close match' },
  { key: 'partial_overlap', label: 'Partial overlap' },
  { key: 'close_match', label: 'Close match' },
  { key: 'insufficient_search', label: 'Incomplete' },
  { key: 'unchecked', label: 'Unchecked / Failed' },
];

export const SOURCE_LABELS = {
  semantic_scholar: 'Semantic Scholar',
  openalex: 'OpenAlex',
  searqon: 'Searqon',
};

export const DEFAULT_IDEAS_OPTIONS = {
  count: 8,
  focus: '',
  strategies: [...STRATEGY_KEYS],
  check_prior_art: true,
  recent_months: 12,
};

export const ERROR_COPY = {
  bad_key: {
    message: 'Check your provider settings — the API key was rejected or is missing.',
    action: 'configure',
    actionLabel: 'Configure providers',
    retryable: false,
  },
  provider_unavailable: {
    message: 'Check your provider settings — the selected model is currently unavailable.',
    action: 'configure',
    actionLabel: 'Configure providers',
    retryable: false,
  },
  rate_limited: {
    message: 'The provider rate limit was reached. Wait a moment and try again.',
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  },
  timeout: {
    message: 'The request timed out before finishing.',
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  },
  invalid_output: {
    message: 'The model returned an unusable response.',
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  },
  no_usable_analysis: {
    message: 'None of the selected papers could be analyzed.',
    action: 'analysis',
    actionLabel: 'Open Paper Analysis',
    retryable: false,
  },
  paper_not_found: {
    message: "A selected paper isn't available anymore.",
    action: 'remove_paper',
    actionLabel: 'Remove missing paper',
    retryable: false,
  },
  busy: {
    message: 'A run is already in progress for these papers.',
    action: 'show_running',
    actionLabel: 'Show it',
    retryable: false,
  },
  deadline: {
    message: 'Some literature checks did not finish before the time limit.',
    action: 'none',
    actionLabel: '',
    retryable: true,
  },
  interrupted: {
    message: 'This run was interrupted before it finished.',
    action: 'retry',
    actionLabel: 'Start new run',
    retryable: true,
  },
  unavailable: {
    message: "Research Ideas isn't available on this backend.",
    action: 'none',
    actionLabel: '',
    retryable: false,
  },
};

export const UI_COPY = {
  pageTitle: 'Research Ideas',
  pageSubtitle: 'Directions drawn from your analyzed papers, each checked against the literature.',
  unavailableMessage: "Research Ideas isn't available on this backend.",
  emptyTitle: 'No ideas generated yet',
  emptyBody:
    'Pick up to 8 papers from your library and run a check to surface concrete research directions grounded in the literature.',
  noPapersBody: 'Select papers in your Library or Discover first to generate research directions.',
  developComingSoon: 'Coming soon',
  staleBadge: 'Source analysis changed',
  bgRunningLabel: 'Running in the background',
  cancelledNote: 'Run cancelled — finished checks were saved.',
  warningPrefix: 'Some notes about this run',
  genericRunError: 'Something went wrong while running the check.',
  invalidRefWarning: "Some references couldn't be verified",
  abstractOnlyWarning: 'Based on abstract only',
};

export function isIdeasMockEnabled() {
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env?.VITE_CHAT_MOCK === '1') {
      return true;
    }
  } catch {
    // Non-Vite runtime (node --test)
  }
  return typeof globalThis !== 'undefined' && globalThis.__RC_CHAT_MOCK__ === true;
}

export function getStoredChatProvider(storage) {
  try {
    const store = storage || (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!store) return { provider: '', model: '' };
    return {
      provider: (store.getItem('rc_chat_provider') || '').trim(),
      model: (store.getItem('rc_chat_model') || '').trim(),
    };
  } catch {
    return { provider: '', model: '' };
  }
}

export function capSelectedPapers(papers, max = MAX_IDEAS_PAPERS) {
  const list = Array.isArray(papers) ? papers : [];
  return {
    visible: list.slice(0, max),
    overflowCount: Math.max(0, list.length - max),
  };
}

export function normalizeIdeasOptions(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const countNum = Number(src.count);
  const count = Number.isFinite(countNum)
    ? Math.max(MIN_IDEAS_COUNT, Math.min(MAX_IDEAS_COUNT, Math.round(countNum)))
    : DEFAULT_IDEAS_OPTIONS.count;
  const focus = typeof src.focus === 'string' ? src.focus.slice(0, MAX_FOCUS_LENGTH) : '';
  const validStrats = Array.isArray(src.strategies)
    ? src.strategies.filter((s) => STRATEGY_KEYS.includes(s))
    : [];
  const strategies = validStrats.length > 0 ? validStrats : [...STRATEGY_KEYS];
  const recentRaw = Number(src.recent_months);
  const recent_months = [6, 12, 24].includes(recentRaw) ? recentRaw : 12;
  const check_prior_art = src.check_prior_art !== false;
  return { count, focus, strategies, check_prior_art, recent_months };
}

export function loadIdeasOptions(storage) {
  try {
    const store = storage || (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!store) return { ...DEFAULT_IDEAS_OPTIONS, strategies: [...STRATEGY_KEYS] };
    const raw = store.getItem(IDEAS_OPTIONS_KEY);
    if (!raw) return { ...DEFAULT_IDEAS_OPTIONS, strategies: [...STRATEGY_KEYS] };
    return normalizeIdeasOptions(JSON.parse(raw));
  } catch {
    return { ...DEFAULT_IDEAS_OPTIONS, strategies: [...STRATEGY_KEYS] };
  }
}

export function saveIdeasOptions(opts, storage) {
  const normalized = normalizeIdeasOptions(opts);
  try {
    const store = storage || (typeof localStorage !== 'undefined' ? localStorage : null);
    if (store) store.setItem(IDEAS_OPTIONS_KEY, JSON.stringify(normalized));
  } catch {
    // Ignore quota errors
  }
  return normalized;
}

export function mapIdeasError(code, fallbackMessage = '', httpStatus = 0) {
  let key = String(code || '').trim();
  if (!key) {
    if (httpStatus === 409) key = 'busy';
    else if (httpStatus === 404) key = 'paper_not_found';
    else if (httpStatus === 401 || httpStatus === 403) key = 'bad_key';
    else if (httpStatus === 429) key = 'rate_limited';
    else if (httpStatus === 504) key = 'timeout';
  }
  const spec = ERROR_COPY[key];
  if (spec) {
    return {
      code: key,
      message: fallbackMessage && key !== 'bad_key' && key !== 'provider_unavailable'
        ? (spec.message || fallbackMessage)
        : spec.message,
      action: spec.action,
      actionLabel: spec.actionLabel,
      retryable: spec.retryable,
    };
  }
  return {
    code: key || 'unknown',
    message: fallbackMessage || UI_COPY.genericRunError,
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  };
}

export function parseRawNoveltySseEvent(rawEvent, rawData) {
  const type = String(rawEvent || 'message').trim().toLowerCase();
  if (!rawData) return null;
  try {
    const payload = JSON.parse(rawData);
    return { type, payload: payload && typeof payload === 'object' ? payload : {} };
  } catch {
    return null;
  }
}

export function rankKeyForIdea(idea) {
  const vs = idea?.verdict_status ?? idea?.verdict?.status ?? null;
  const rank = Object.prototype.hasOwnProperty.call(VERDICT_RANK_ORDER, vs)
    ? VERDICT_RANK_ORDER[vs]
    : 4;
  const pos = Number.isFinite(idea?.position) ? idea.position : 9999;
  return [rank, pos];
}

export function sortIdeasByVerdict(ideas) {
  const list = Array.isArray(ideas) ? [...ideas] : [];
  list.sort((a, b) => {
    const [ra, pa] = rankKeyForIdea(a);
    const [rb, pb] = rankKeyForIdea(b);
    if (ra !== rb) return ra - rb;
    return pa - pb;
  });
  return list;
}

/**
 * Reorder helper that defers visual re-ranking while a card is expanded or hovered.
 */
export function resolveDisplayedIdeas(ideas, previousOrderIds, { holdOrder = false } = {}) {
  const list = Array.isArray(ideas) ? ideas : [];
  if (!holdOrder || !Array.isArray(previousOrderIds) || previousOrderIds.length === 0) {
    return list;
  }
  const byId = new Map(list.map((it) => [it.id, it]));
  const result = [];
  for (const id of previousOrderIds) {
    if (byId.has(id)) {
      result.push(byId.get(id));
      byId.delete(id);
    }
  }
  for (const it of byId.values()) {
    result.push(it);
  }
  return result;
}

export function createInitialRunState() {
  return {
    runId: null,
    status: 'idle', // idle | running | completed | partial | failed | cancelled
    backgroundPolling: false,
    stage: null, // ensuring_analysis | generating | checking | done
    statusMessage: '',
    paperStates: {}, // paper_id -> { paper_id, paper_title, state }
    analysisTotal: 0,
    ideas: [], // array of stored-idea-shaped objects
    checkSubStatus: {}, // idea_id -> short string
    pendingReorder: false,
    warnings: [],
    timings: null,
    params: null,
    paperIds: [],
    error: null,
    startedAt: null,
  };
}

function normalizeIdeaCard(raw, idx = 0) {
  if (!raw || typeof raw !== 'object') return null;
  if (raw.card && typeof raw.card === 'object') {
    return {
      ...raw,
      id: raw.id || raw.card.id,
      position: Number.isFinite(raw.position) ? raw.position : idx,
      card: raw.card,
      check_status: raw.check_status || 'pending',
      verdict_status: raw.verdict_status ?? raw.verdict?.status ?? null,
      verdict: raw.verdict || null,
      stale: Boolean(raw.stale),
      stale_reasons: Array.isArray(raw.stale_reasons) ? raw.stale_reasons : [],
      verdict_age_days: raw.verdict_age_days ?? null,
      verdict_old: Boolean(raw.verdict_old),
      user_note: typeof raw.user_note === 'string' ? raw.user_note : '',
    };
  }
  return {
    id: raw.id,
    position: idx,
    card: raw,
    check_status: 'pending',
    verdict_status: null,
    verdict: null,
    check_error_code: null,
    check_error_message: null,
    stale: false,
    stale_reasons: [],
    verdict_age_days: null,
    verdict_old: false,
    user_note: '',
  };
}

export function formatCheckSubStatus(payload) {
  const stage = payload?.stage || '';
  if (stage === 'queries') return 'Writing queries…';
  if (stage === 'searching') return 'Searching literature…';
  if (stage === 'candidates') {
    const n = Number(payload?.count);
    return Number.isFinite(n) && n > 0 ? `Found ${n} papers…` : 'Ranking candidates…';
  }
  if (stage === 'judging') {
    const n = Number(payload?.count);
    return Number.isFinite(n) && n > 0 ? `Judging ${n} papers…` : 'Judging papers…';
  }
  return 'Checking…';
}

export function applyRunSseEvent(state, eventName, payload) {
  const base = state || createInitialRunState();
  const data = payload && typeof payload === 'object' ? payload : {};

  switch (eventName) {
    case 'run':
      return {
        ...base,
        runId: data.run_id || base.runId,
        status: data.status || 'running',
        backgroundPolling: false,
        error: null,
      };

    case 'status': {
      const stage = data.stage || base.stage;
      return {
        ...base,
        stage,
        statusMessage: typeof data.message === 'string' ? data.message : base.statusMessage,
      };
    }

    case 'analysis': {
      const pid = data.paper_id;
      if (!pid) return base;
      return {
        ...base,
        stage: 'ensuring_analysis',
        paperStates: {
          ...base.paperStates,
          [pid]: {
            paper_id: pid,
            paper_title: data.paper_title || '',
            state: data.state || 'ready',
          },
        },
      };
    }

    case 'ideas': {
      const incoming = Array.isArray(data.ideas) ? data.ideas : [];
      const ideas = incoming.map((c, i) => normalizeIdeaCard(c, i)).filter(Boolean);
      const checkSubStatus = {};
      ideas.forEach((it) => {
        if (it.check_status === 'pending') checkSubStatus[it.id] = 'Queued…';
      });
      return {
        ...base,
        runId: data.run_id || base.runId,
        stage: 'checking',
        ideas,
        checkSubStatus,
      };
    }

    case 'check': {
      const id = data.idea_id;
      if (!id) return base;
      const ideas = base.ideas.map((it) =>
        it.id === id && it.check_status !== 'done'
          ? { ...it, check_status: 'running' }
          : it
      );
      return {
        ...base,
        stage: 'checking',
        ideas,
        checkSubStatus: {
          ...base.checkSubStatus,
          [id]: formatCheckSubStatus(data),
        },
      };
    }

    case 'verdict': {
      const id = data.idea_id;
      if (!id) return base;
      const verdict = data.verdict || null;
      const ideas = base.ideas.map((it) =>
        it.id === id
          ? {
              ...it,
              check_status: 'done',
              verdict_status: verdict?.status ?? it.verdict_status,
              verdict,
              check_error_code: null,
              check_error_message: null,
              stale: false,
              stale_reasons: [],
            }
          : it
      );
      const nextSub = { ...base.checkSubStatus };
      delete nextSub[id];
      return {
        ...base,
        ideas,
        checkSubStatus: nextSub,
      };
    }

    case 'result': {
      const incomingIdeas = Array.isArray(data.ideas)
        ? data.ideas.map((it, i) => normalizeIdeaCard(it, i)).filter(Boolean)
        : sortIdeasByVerdict(base.ideas);
      return {
        ...base,
        runId: data.id || data.run_id || base.runId,
        status: data.status || base.status,
        stage: 'done',
        ideas: sortIdeasByVerdict(incomingIdeas),
        warnings: Array.isArray(data.warnings) ? data.warnings : base.warnings,
        timings: data.timings || base.timings,
        params: data.params || base.params,
        paperIds: Array.isArray(data.paper_ids) ? data.paper_ids : base.paperIds,
        checkSubStatus: {},
        pendingReorder: true,
        error: data.error_code
          ? mapIdeasError(data.error_code, data.error_message || '')
          : base.error,
      };
    }

    case 'error': {
      const mapped = mapIdeasError(data.code, data.message || '');
      return {
        ...base,
        status: base.ideas.length > 0 ? 'partial' : 'failed',
        error: mapped,
      };
    }

    case 'done': {
      const finalStatus = data.status || (base.error && base.ideas.length === 0 ? 'failed' : 'completed');
      return {
        ...base,
        runId: data.run_id || base.runId,
        status: finalStatus,
        stage: 'done',
        backgroundPolling: false,
        checkSubStatus: {},
      };
    }

    default:
      return base;
  }
}

export function hydrateStateFromRun(runObj) {
  if (!runObj || typeof runObj !== 'object') return createInitialRunState();
  const ideas = Array.isArray(runObj.ideas)
    ? sortIdeasByVerdict(runObj.ideas.map((it, i) => normalizeIdeaCard(it, i)).filter(Boolean))
    : [];
  const isRunning = runObj.status === 'running';
  return {
    runId: runObj.id || null,
    status: runObj.status || 'completed',
    backgroundPolling: isRunning,
    stage: isRunning ? 'checking' : 'done',
    statusMessage: isRunning ? UI_COPY.bgRunningLabel : '',
    paperStates: {},
    analysisTotal: Array.isArray(runObj.paper_ids) ? runObj.paper_ids.length : 0,
    ideas,
    checkSubStatus: {},
    pendingReorder: false,
    warnings: Array.isArray(runObj.warnings) ? runObj.warnings : [],
    timings: runObj.timings || null,
    params: runObj.params || null,
    paperIds: Array.isArray(runObj.paper_ids) ? runObj.paper_ids : [],
    error: runObj.error_code ? mapIdeasError(runObj.error_code, runObj.error_message || '') : null,
    startedAt: runObj.created_at ? Date.parse(runObj.created_at) || null : null,
  };
}

export function getBadgeViewModel(idea) {
  const cs = idea?.check_status;
  if (cs === 'pending' || cs === 'running') return VERDICT_BADGE_COPY[cs];
  if (cs === 'failed') return VERDICT_BADGE_COPY.failed;
  if (cs === 'skipped') return VERDICT_BADGE_COPY.skipped;
  const vs = idea?.verdict_status ?? idea?.verdict?.status ?? null;
  if (vs && VERDICT_BADGE_COPY[vs]) return VERDICT_BADGE_COPY[vs];
  return VERDICT_BADGE_COPY.skipped;
}

export function formatCoverageLine(coverage) {
  if (!coverage || typeof coverage !== 'object') return '';
  const n = Number(coverage.papers_searched) || 0;
  const sources = Array.isArray(coverage.sources)
    ? coverage.sources
        .filter((s) => s && (s.status === 'ok' || (Number(s.count) || 0) > 0))
        .map((s) => SOURCE_LABELS[s.name] || s.name)
    : [];
  const parts = [`Searched ${n} ${n === 1 ? 'paper' : 'papers'}`];
  if (sources.length > 0) parts.push(sources.join(', '));
  const win = Number(coverage.recent_window_months);
  if (Number.isFinite(win) && win > 0) parts.push(`last ${win} months`);
  return parts.join(' · ');
}

export function formatCoverageTooltip(coverage) {
  if (!coverage || typeof coverage !== 'object') return '';
  const lines = [];
  if (Array.isArray(coverage.sources) && coverage.sources.length > 0) {
    for (const s of coverage.sources) {
      const name = SOURCE_LABELS[s.name] || s.name;
      lines.push(`${name}: ${s.status || 'unknown'} (${Number(s.count) || 0})`);
    }
  }
  const judged = Number(coverage.candidates_judged) || 0;
  const noAbs = Number(coverage.candidates_without_abstract) || 0;
  lines.push(`Judged: ${judged} (${noAbs} without abstract)`);
  if (Array.isArray(coverage.caveats) && coverage.caveats.length > 0) {
    lines.push('Caveats:');
    for (const c of coverage.caveats) {
      lines.push(`- ${c}`);
    }
  }
  return lines.join('\n');
}

export function formatStaleReasons(reasons) {
  if (!Array.isArray(reasons) || reasons.length === 0) {
    return 'A referenced paper analysis changed since this check.';
  }
  return reasons
    .map((r) => {
      const field = FIELD_LABELS[r.field] || r.field || 'section';
      const why =
        r.reason === 'missing'
          ? 'missing'
          : r.reason === 'paper_removed'
          ? 'paper removed'
          : 'changed';
      return `${field} (${why})`;
    })
    .join(', ');
}

export function filterUserMeaningfulWarnings(warnings) {
  if (!Array.isArray(warnings)) return [];
  const out = [];
  for (const w of warnings) {
    const s = String(w || '').trim();
    if (!s) continue;
    const low = s.toLowerCase();
    // Suppress internal novelty-claim stripping warnings from the card UI
    if (low.includes('novelty claim') || low.includes('contains novelty')) continue;
    out.push(s);
  }
  return out;
}

export function buildRefChips(refs) {
  if (!Array.isArray(refs)) return [];
  return refs.map((r, i) => ({
    key: `${r.paper_id || i}-${r.field || i}`,
    label: `P${r.paper_index || i + 1} · ${FIELD_LABELS[r.field] || r.field || 'Note'}`,
    paperTitle: r.paper_title || r.paper_id || '',
    quote: r.quote_verified && r.quote ? r.quote : null,
    quoteVerified: Boolean(r.quote_verified),
  }));
}

export function buildIdeaCardViewModel(idea) {
  const card = idea?.card || {};
  const badge = getBadgeViewModel(idea);
  const verdict = idea?.verdict || null;
  const closest = Array.isArray(verdict?.closest) ? verdict.closest : [];
  const coverage = verdict?.coverage || null;
  const strategyLabel = STRATEGY_LABELS[card.strategy] || card.strategy || '';
  const refs = buildRefChips(card.refs);
  const isAbstract = card.evidence_level === 'abstract_only';
  const warnings = filterUserMeaningfulWarnings(card.warnings);
  if (isAbstract && !warnings.some((w) => w.toLowerCase().includes('abstract'))) {
    warnings.unshift(UI_COPY.abstractOnlyWarning);
  }
  return {
    id: idea?.id || card.id,
    title: card.title || 'Untitled idea',
    summary: card.summary || '',
    problem: card.problem || '',
    mechanism: card.mechanism || '',
    setting: card.setting || '',
    rationale: card.rationale || '',
    risk: card.risk || '',
    strategyLabel,
    badge,
    verdictSummary: verdict?.summary || '',
    coverageLine: formatCoverageLine(coverage),
    coverageTooltip: formatCoverageTooltip(coverage),
    closest: closest.map((c, idx) => ({
      ...c,
      key: c.doi || c.arxiv_id || c.url || `${c.title || 'p'}-${idx}`,
      labelText: CLOSEST_LABEL_MAP[c.label] || c.label || 'related',
      overlapsText:
        Array.isArray(c.overlaps) && c.overlaps.length > 0
          ? `overlaps: ${c.overlaps.join(', ')}`
          : '',
      verifiedQuote: c.quote_verified && c.quote ? c.quote : null,
    })),
    refs,
    isAbstract,
    warnings,
    stale: Boolean(idea?.stale),
    staleTooltip: idea?.stale ? formatStaleReasons(idea?.stale_reasons) : '',
    verdictOld: Boolean(idea?.verdict_old),
    verdictAgeDays: idea?.verdict_age_days ?? null,
    checkError:
      idea?.check_status === 'failed'
        ? idea?.check_error_message || idea?.check_error_code || 'Check failed'
        : null,
    userNote: typeof idea?.user_note === 'string' ? idea.user_note : '',
    defaultExpandClosest: badge.key === 'close_match',
  };
}

export function getFilterBucket(idea) {
  const cs = idea?.check_status;
  if (cs === 'failed' || cs === 'skipped') return 'unchecked';
  const vs = idea?.verdict_status ?? idea?.verdict?.status ?? null;
  if (vs === 'no_close_match') return 'no_close_match';
  if (vs === 'partial_overlap') return 'partial_overlap';
  if (vs === 'close_match') return 'close_match';
  if (vs === 'insufficient_search') return 'insufficient_search';
  if (cs === 'pending' || cs === 'running') return 'pending';
  return 'unchecked';
}

export function computeFilterCounts(ideas) {
  const list = Array.isArray(ideas) ? ideas : [];
  const counts = {
    all: list.length,
    no_close_match: 0,
    partial_overlap: 0,
    close_match: 0,
    insufficient_search: 0,
    unchecked: 0,
  };
  for (const it of list) {
    const b = getFilterBucket(it);
    if (Object.prototype.hasOwnProperty.call(counts, b)) {
      counts[b] += 1;
    }
  }
  return counts;
}

export function filterIdeasList(ideas, { filter = 'all', query = '' } = {}) {
  const list = Array.isArray(ideas) ? ideas : [];
  const q = String(query || '').trim().toLowerCase();
  return list.filter((it) => {
    if (filter && filter !== 'all') {
      if (getFilterBucket(it) !== filter) return false;
    }
    if (q) {
      const title = String(it?.card?.title || '').toLowerCase();
      const summary = String(it?.card?.summary || '').toLowerCase();
      if (!title.includes(q) && !summary.includes(q)) return false;
    }
    return true;
  });
}

export function formatSummaryBarText(ideas) {
  const c = computeFilterCounts(ideas);
  const parts = [`${c.all} ${c.all === 1 ? 'idea' : 'ideas'}`];
  if (c.no_close_match > 0) parts.push(`${c.no_close_match} with no close match`);
  if (c.partial_overlap > 0) parts.push(`${c.partial_overlap} partial overlap`);
  if (c.close_match > 0) parts.push(`${c.close_match} close match`);
  if (c.insufficient_search > 0) parts.push(`${c.insufficient_search} incomplete`);
  if (c.unchecked > 0) parts.push(`${c.unchecked} unchecked/failed`);
  return parts.join(' · ');
}

export function isTerminalRunStatus(status) {
  return ['completed', 'partial', 'failed', 'cancelled'].includes(status);
}

/* -------------------- API helpers (with mock mode) -------------------- */

export async function listNoveltyRuns({ workspaceId = null, limit = 20, offset = 0, fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) {
    return { available: true, runs: buildMockRunsList() };
  }
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (workspaceId) params.set('workspace_id', workspaceId);
  try {
    const res = await fetchFn(`/api/v1/novelty/runs?${params.toString()}`);
    if (res.status === 404 || res.status === 405) {
      return { available: false, runs: [] };
    }
    if (!res.ok) return { available: true, runs: [] };
    const data = await res.json();
    return { available: true, runs: Array.isArray(data?.runs) ? data.runs : [] };
  } catch {
    return { available: false, runs: [] };
  }
}

export async function getNoveltyRun(runId, { fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) {
    return buildMockRunById(runId);
  }
  try {
    const res = await fetchFn(`/api/v1/novelty/runs/${encodeURIComponent(runId)}`);
    if (res.status === 404) return { notFound: true, run: null };
    if (!res.ok) return { notFound: false, error: true, run: null };
    const data = await res.json();
    return { notFound: false, run: data };
  } catch {
    return { notFound: false, error: true, run: null };
  }
}

export async function patchIdeaNote(runId, ideaId, note, { fetchFn = fetch } = {}) {
  const trimmed = String(note ?? '').slice(0, MAX_NOTE_LENGTH);
  if (isIdeasMockEnabled()) return { ok: true, note: trimmed };
  try {
    const res = await fetchFn(
      `/api/v1/novelty/ideas/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user_note: trimmed }),
      }
    );
    return { ok: res.ok, note: trimmed };
  } catch {
    return { ok: false, note: trimmed };
  }
}

export async function softDeleteIdea(runId, ideaId, { fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) return { ok: true };
  try {
    const res = await fetchFn(
      `/api/v1/novelty/ideas/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}`,
      { method: 'DELETE' }
    );
    return { ok: res.ok };
  } catch {
    return { ok: false };
  }
}

export async function deleteNoveltyRun(runId, { fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) return { ok: true };
  try {
    const res = await fetchFn(`/api/v1/novelty/runs/${encodeURIComponent(runId)}`, {
      method: 'DELETE',
    });
    return { ok: res.ok };
  } catch {
    return { ok: false };
  }
}

export async function consumeNoveltySsePost(
  url,
  body,
  { signal, onEvent, fetchFn = fetch } = {}
) {
  let res;
  try {
    res = await fetchFn(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      signal,
    });
  } catch (err) {
    if (err?.name === 'AbortError') return { aborted: true, error: null };
    return { aborted: false, error: mapIdeasError('unavailable', '', 0) };
  }

  if (!res.ok) {
    let errBody = {};
    try {
      errBody = await res.json();
    } catch {
      errBody = {};
    }
    const code = errBody?.error?.code || errBody?.code || '';
    const msg = errBody?.error?.message || errBody?.message || '';
    return { aborted: false, error: mapIdeasError(code, msg, res.status) };
  }

  if (!res.body) return { aborted: false, error: null };

  let fatalError = null;
  try {
    for await (const ev of iterateSseStream(res.body, signal, parseRawNoveltySseEvent)) {
      if (!ev) continue;
      if (ev.type === 'error') {
        fatalError = mapIdeasError(ev.payload?.code, ev.payload?.message || '');
      }
      onEvent?.(ev.type, ev.payload);
    }
  } catch (err) {
    if (err?.name === 'AbortError') return { aborted: true, error: null };
    return { aborted: false, error: mapIdeasError('timeout', 'Stream interrupted.') };
  }
  return { aborted: false, error: fatalError };
}

export async function startNoveltyRunStream(body, { signal, onEvent, fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) {
    return runMockIdeasStream(body, { signal, onEvent });
  }
  return consumeNoveltySsePost('/api/v1/novelty/runs', body, { signal, onEvent, fetchFn });
}

export async function recheckIdeaStream(
  runId,
  ideaId,
  body = {},
  { signal, onEvent, fetchFn = fetch } = {}
) {
  if (isIdeasMockEnabled()) {
    return runMockRecheckStream(runId, ideaId, { signal, onEvent });
  }
  return consumeNoveltySsePost(
    `/api/v1/novelty/ideas/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}/recheck`,
    body,
    { signal, onEvent, fetchFn }
  );
}

/**
 * Poll GET /runs/{id} until terminal status or abort. Tolerates 404 (stops cleanly).
 */
export async function pollRunUntilTerminal(
  runId,
  {
    intervalMs = 3000,
    signal,
    onUpdate,
    fetchRun = getNoveltyRun,
    sleepFn = defaultSleep,
  } = {}
) {
  while (!signal?.aborted) {
    const res = await fetchRun(runId);
    if (res?.notFound) {
      return { stoppedReason: 'not_found', run: null };
    }
    if (res?.run) {
      onUpdate?.(res.run);
      if (isTerminalRunStatus(res.run.status)) {
        return { stoppedReason: 'terminal', run: res.run };
      }
    }
    try {
      await sleepFn(intervalMs, signal);
    } catch {
      return { stoppedReason: 'aborted', run: null };
    }
  }
  return { stoppedReason: 'aborted', run: null };
}

function defaultSleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new Error('Aborted'));
      return;
    }
    const id = setTimeout(resolve, ms);
    if (signal) {
      signal.addEventListener(
        'abort',
        () => {
          clearTimeout(id);
          reject(new Error('Aborted'));
        },
        { once: true }
      );
    }
  });
}

/* -------------------- Mock mode (VITE_CHAT_MOCK=1) -------------------- */

const MOCK_IDEAS = [
  {
    id: 'idea-m1',
    title: 'Adaptive Rank Allocation for Layer-wise LoRA Finetuning',
    summary:
      'Dynamically reallocate adapter rank budgets during training based on per-layer gradient variance instead of keeping a fixed uniform rank.',
    problem: 'Uniform LoRA rank wastes capacity on saturated layers while starving sensitive ones.',
    mechanism: 'Periodic SVD energy pruning and rank reallocation using rolling gradient norms.',
    setting: 'Low-budget finetuning of 7B–13B decoder models on instruction datasets.',
    strategy: 'gap_filling',
    rationale: 'Paper 1 notes uniform rank selection as a primary limitation in low-memory regimes.',
    risk: 'Extra optimizer state resets may cause short training instability.',
    evidence_level: 'full_text',
    warnings: [],
    refs: [
      {
        paper_id: 'p1',
        paper_title: 'LoRA: Low-Rank Adaptation',
        paper_index: 1,
        field: 'limitations',
        quote: 'Future work should investigate adaptive rank allocation across transformer layers.',
        quote_verified: true,
      },
    ],
  },
  {
    id: 'idea-m2',
    title: 'Blockwise Quantization Combined with Selective KV Eviction',
    summary:
      'Combine block-wise low-bit quantization-aware weights with attention-sink KV eviction to cut long-context serving memory.',
    problem: 'Long-context inference is bounded by both weight precision and KV-cache growth.',
    mechanism: 'Pair 4-bit block-AP weights with rolling heavy-hitter KV retention.',
    setting: 'Single-GPU 32K–64K token inference.',
    strategy: 'combination',
    rationale: 'Merges quantization gains from P2 with KV reduction findings in P1.',
    risk: 'Compounded approximation error on needle-in-a-haystack tasks.',
    evidence_level: 'full_text',
    warnings: [],
    refs: [
      {
        paper_id: 'p1',
        paper_title: 'LoRA: Low-Rank Adaptation',
        paper_index: 1,
        field: 'results',
        quote: 'Memory overhead scales linearly with sequence length.',
        quote_verified: true,
      },
      {
        paper_id: 'p2',
        paper_title: 'EfficientQAT',
        paper_index: 2,
        field: 'methodology',
        quote: 'Block-AP reduces quantization error while lowering training memory.',
        quote_verified: true,
      },
    ],
  },
  {
    id: 'idea-m3',
    title: 'Resolving Perplexity vs Downstream Drop in 2-Bit Training',
    summary:
      'Measure whether outlier-aware calibration explains the gap between strong WikiText perplexity and degraded reasoning accuracy at 2 bits.',
    problem: 'Published 2-bit benchmarks disagree on reasoning retention versus perplexity.',
    mechanism: 'Controlled ablation isolating activation outliers on identical calibration sets.',
    setting: '2-bit quantized 7B models evaluated on GSM8K and WikiText-2.',
    strategy: 'contradiction',
    rationale: 'P2 reports strong perplexity while P1 notes sharp downstream drops.',
    risk: 'Differences may stem from tokenizer or evaluation harness variance.',
    evidence_level: 'abstract_only',
    warnings: [],
    refs: [
      {
        paper_id: 'p2',
        paper_title: 'EfficientQAT',
        paper_index: 2,
        field: 'results',
        quote: 'Achieves competitive perplexity at 2-bit precision.',
        quote_verified: false,
      },
    ],
  },
  {
    id: 'idea-m4',
    title: 'Sparse Autoencoder Feature Pruning for Faster Routing',
    summary:
      'Prune dead and redundant sparse autoencoder latents to speed up mechanistic steering at inference time.',
    problem: 'Large sparse dictionaries add latency to activation steering pipelines.',
    mechanism: 'Thresholding activation frequency and cosine similarity of decoder vectors.',
    setting: 'Real-time steering of open-weight chat models.',
    strategy: 'extension',
    rationale: 'Extends dictionary scaling notes in P1.',
    risk: 'Over-pruning may discard rare safety-relevant features.',
    evidence_level: 'full_text',
    warnings: [],
    refs: [
      {
        paper_id: 'p1',
        paper_title: 'Sparse Autoencoders Study',
        paper_index: 1,
        field: 'limitations',
        quote: 'Inference overhead grows with dictionary width.',
        quote_verified: true,
      },
    ],
  },
  {
    id: 'idea-m5',
    title: 'Synthetic Calibration Data from Model Self-Distillation',
    summary:
      'Use self-generated domain prompts for quantization calibration when proprietary training data is unavailable.',
    problem: 'Calibration sets often mismatch deployment domains.',
    mechanism: 'Temperature-sampled self-generation filtered by entropy.',
    setting: 'Domain-specific enterprise LLM quantization.',
    strategy: 'extension',
    rationale: 'Addresses calibration domain shift noted in P2.',
    risk: 'Self-generated text may collapse rare token statistics.',
    evidence_level: 'full_text',
    warnings: [],
    refs: [
      {
        paper_id: 'p2',
        paper_title: 'EfficientQAT',
        paper_index: 2,
        field: 'limitations',
        quote: 'Calibration set quality strongly impacts low-bit accuracy.',
        quote_verified: true,
      },
    ],
  },
  {
    id: 'idea-m6',
    title: 'Early-Exit Gates for Speculative Decoding Drafts',
    summary:
      'Attach lightweight entropy gates to stop draft generation early when acceptance probability drops.',
    problem: 'Draft tokens wasted on low-agreement spans increase latency.',
    mechanism: 'Per-step entropy threshold calibrated on held-out traces.',
    setting: 'Batch-1 interactive code generation.',
    strategy: 'gap_filling',
    rationale: 'Targets draft waste noted in evaluation metrics.',
    risk: 'Threshold drift across programming languages.',
    evidence_level: 'full_text',
    warnings: [],
    refs: [
      {
        paper_id: 'p1',
        paper_title: 'LoRA: Low-Rank Adaptation',
        paper_index: 1,
        field: 'experiments',
        quote: 'Latency spikes occur when acceptance rates fall.',
        quote_verified: true,
      },
    ],
  },
];

const MOCK_VERDICTS = {
  'idea-m1': {
    status: 'no_close_match',
    summary: 'No close match among 47 papers searched across Semantic Scholar, OpenAlex (last 12 months included). This does not prove originality.',
    closest: [],
    coverage: {
      queries: ['adaptive rank allocation LoRA', 'dynamic rank finetuning 2025'],
      sources: [
        { name: 'semantic_scholar', status: 'ok', count: 28 },
        { name: 'openalex', status: 'ok', count: 19 },
      ],
      papers_searched: 47,
      candidates_judged: 12,
      candidates_without_abstract: 1,
      recent_window_months: 12,
      recent_papers_seen: 9,
      searched_at: new Date().toISOString(),
      caveats: [],
    },
  },
  'idea-m2': {
    status: 'partial_overlap',
    summary: 'Closest: Q-KVServe (2025) — overlaps on mechanism; focuses on FP8 cache instead of 4-bit block-AP weights.',
    closest: [
      {
        title: 'Q-KVServe: Joint Weight and KV Compression for Long Contexts',
        year: 2025,
        authors: ['A. Chen', 'B. Patel'],
        venue: 'arXiv',
        url: 'https://arxiv.org/abs/2501.00010',
        label: 'partial_overlap',
        overlaps: ['problem', 'mechanism'],
        quote: 'We compress KV caches alongside weight quantization for single-GPU serving.',
        quote_verified: true,
        differs: 'Uses FP8 KV quantization rather than rolling heavy-hitter eviction.',
        recent: true,
      },
    ],
    coverage: {
      queries: ['blockwise quantization KV eviction'],
      sources: [
        { name: 'semantic_scholar', status: 'ok', count: 20 },
        { name: 'openalex', status: 'ok', count: 15 },
      ],
      papers_searched: 35,
      candidates_judged: 12,
      candidates_without_abstract: 0,
      recent_window_months: 12,
      recent_papers_seen: 7,
      searched_at: new Date().toISOString(),
      caveats: [],
    },
  },
  'idea-m3': {
    status: 'insufficient_search',
    summary: 'Search incomplete — only 1 source responded and 14 papers were found.',
    closest: [],
    coverage: {
      queries: ['2-bit quantization perplexity reasoning'],
      sources: [
        { name: 'semantic_scholar', status: 'ok', count: 14 },
        { name: 'openalex', status: 'rate_limited', count: 0 },
      ],
      papers_searched: 14,
      candidates_judged: 6,
      candidates_without_abstract: 2,
      recent_window_months: 12,
      recent_papers_seen: 2,
      searched_at: new Date().toISOString(),
      caveats: ['only 1 source responded', 'fewer than 20 papers found'],
    },
  },
  'idea-m4': {
    status: 'close_match',
    summary: 'Closest: SlimSAE (2025) — overlaps on problem and mechanism; evaluates on Llama-3 instead of Mistral.',
    closest: [
      {
        title: 'SlimSAE: Pruning Dead Latents in Sparse Autoencoders',
        year: 2025,
        authors: ['M. Rivera', 'K. Tan'],
        venue: 'ICLR',
        url: 'https://arxiv.org/abs/2502.00022',
        label: 'same_idea',
        overlaps: ['problem', 'mechanism'],
        quote: 'We prune inactive and cosine-redundant SAE latents to accelerate steering.',
        quote_verified: true,
        differs: 'Evaluates on Llama-3 rather than Mistral models.',
        recent: true,
      },
      {
        title: 'Efficient Dictionary Steering at Scale',
        year: 2024,
        authors: ['L. Gomez'],
        venue: 'NeurIPS',
        url: 'https://arxiv.org/abs/2409.00033',
        label: 'partial_overlap',
        overlaps: ['problem'],
        quote: 'Steering latency scales with active dictionary size.',
        quote_verified: true,
        differs: 'Uses cached top-k lookups rather than pruning.',
        recent: false,
      },
    ],
    coverage: {
      queries: ['sparse autoencoder latent pruning steering'],
      sources: [
        { name: 'semantic_scholar', status: 'ok', count: 25 },
        { name: 'openalex', status: 'ok', count: 22 },
      ],
      papers_searched: 47,
      candidates_judged: 12,
      candidates_without_abstract: 0,
      recent_window_months: 12,
      recent_papers_seen: 11,
      searched_at: new Date().toISOString(),
      caveats: [],
    },
  },
};

function buildMockRunsList() {
  return [
    {
      id: 'mock-run-completed',
      created_at: new Date(Date.now() - 3600 * 1000).toISOString(),
      status: 'partial',
      paper_count: 2,
      paper_ids: ['p1', 'p2'],
      ideas_count: MOCK_IDEAS.length,
      verdict_counts: {
        no_close_match: 1,
        partial_overlap: 1,
        insufficient_search: 1,
        close_match: 1,
        unchecked: 2,
      },
      params: { count: 6, recent_months: 12 },
    },
    {
      id: 'mock-run-running',
      created_at: new Date().toISOString(),
      status: 'running',
      paper_count: 2,
      paper_ids: ['p1', 'p2'],
      ideas_count: 2,
      verdict_counts: {},
      params: { count: 6, recent_months: 12 },
    },
  ];
}

let mockPollTicks = 0;

function buildMockRunById(runId) {
  if (runId === 'mock-run-running') {
    mockPollTicks += 1;
    const finished = mockPollTicks >= 2;
    return {
      notFound: false,
      run: {
        id: 'mock-run-running',
        status: finished ? 'completed' : 'running',
        paper_ids: ['p1', 'p2'],
        created_at: new Date().toISOString(),
        warnings: [],
        ideas: MOCK_IDEAS.slice(0, 2).map((c, i) => ({
          id: c.id,
          position: i,
          card: c,
          check_status: finished ? 'done' : 'running',
          verdict_status: finished ? MOCK_VERDICTS[c.id].status : null,
          verdict: finished ? MOCK_VERDICTS[c.id] : null,
          stale: false,
          stale_reasons: [],
          verdict_old: false,
          user_note: '',
        })),
      },
    };
  }
  return {
    notFound: false,
    run: {
      id: runId || 'mock-run-completed',
      status: 'partial',
      paper_ids: ['p1', 'p2'],
      created_at: new Date(Date.now() - 3600 * 1000).toISOString(),
      warnings: ['1 idea was dropped because its references could not be verified.'],
      params: { count: 6, recent_months: 12 },
      ideas: MOCK_IDEAS.map((c, i) => {
        if (c.id === 'idea-m5') {
          return {
            id: c.id,
            position: i,
            card: c,
            check_status: 'failed',
            verdict_status: null,
            verdict: null,
            check_error_code: 'rate_limited',
            check_error_message: 'Rate limit exceeded during search',
            stale: true,
            stale_reasons: [{ paper_id: 'p2', field: 'limitations', reason: 'changed' }],
            verdict_old: false,
            user_note: '',
          };
        }
        if (c.id === 'idea-m6') {
          return {
            id: c.id,
            position: i,
            card: c,
            check_status: 'skipped',
            verdict_status: null,
            verdict: null,
            stale: false,
            stale_reasons: [],
            verdict_old: false,
            user_note: '',
          };
        }
        return {
          id: c.id,
          position: i,
          card: c,
          check_status: 'done',
          verdict_status: MOCK_VERDICTS[c.id].status,
          verdict: MOCK_VERDICTS[c.id],
          stale: c.id === 'idea-m2',
          stale_reasons:
            c.id === 'idea-m2' ? [{ paper_id: 'p2', field: 'methodology', reason: 'changed' }] : [],
          verdict_old: c.id === 'idea-m4',
          verdict_age_days: c.id === 'idea-m4' ? 42 : 0,
          user_note: '',
        };
      }),
    },
  };
}

async function runMockIdeasStream(body, { signal, onEvent } = {}) {
  const sleep = (ms) => defaultSleep(ms, signal);
  try {
    onEvent?.('run', { run_id: 'mock-run-live', status: 'running' });
    onEvent?.('status', { stage: 'ensuring_analysis', message: 'Checking paper analyses…' });
    await sleep(300);
    const pids = Array.isArray(body?.paper_ids) ? body.paper_ids : ['p1', 'p2'];
    for (const pid of pids) {
      onEvent?.('analysis', { paper_id: pid, paper_title: pid, state: 'ready' });
      await sleep(180);
    }
    onEvent?.('status', { stage: 'generating', message: 'Generating research directions…' });
    await sleep(450);
    onEvent?.('ideas', { run_id: 'mock-run-live', ideas: MOCK_IDEAS });
    for (const c of MOCK_IDEAS) {
      if (c.id === 'idea-m6') continue;
      onEvent?.('check', { idea_id: c.id, stage: 'searching' });
      await sleep(350);
      if (c.id === 'idea-m5') {
        continue;
      }
      onEvent?.('check', { idea_id: c.id, stage: 'judging', count: 12 });
      await sleep(350);
      onEvent?.('verdict', { idea_id: c.id, verdict: MOCK_VERDICTS[c.id] });
    }
    const finalRun = buildMockRunById('mock-run-live').run;
    onEvent?.('result', finalRun);
    onEvent?.('done', { status: 'partial', run_id: 'mock-run-live' });
    return { aborted: false, error: null };
  } catch {
    return { aborted: true, error: null };
  }
}

async function runMockRecheckStream(runId, ideaId, { signal, onEvent } = {}) {
  try {
    onEvent?.('check', { idea_id: ideaId, stage: 'searching' });
    await defaultSleep(350, signal);
    onEvent?.('check', { idea_id: ideaId, stage: 'judging', count: 12 });
    await defaultSleep(350, signal);
    onEvent?.('verdict', {
      idea_id: ideaId,
      verdict: MOCK_VERDICTS[ideaId] || MOCK_VERDICTS['idea-m1'],
    });
    onEvent?.('done', { status: 'completed', run_id: runId, idea_id: ideaId });
    return { aborted: false, error: null };
  } catch {
    return { aborted: true, error: null };
  }
}
