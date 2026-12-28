/**
 * Pure data layer, SSE client, reducer, edit state machine, markdown formatter,
 * polling, and mock mode for the Research Ideas Proposal Drawer (Task 7 of 8).
 * Reuses iterateSseStream from chat/streamClient.js and helpers from noveltyRuns.js.
 */

import { iterateSseStream } from '../components/chat/streamClient.js';
import {
  FIELD_LABELS,
  isIdeasMockEnabled,
  parseRawNoveltySseEvent,
} from './noveltyRuns.js';

export const TEXT_SECTION_KEYS = [
  'problem_statement',
  'motivation',
  'hypothesis',
  'proposed_method',
  'technical_details',
  'difference_from_prior_art',
  'experiment_plan',
  'expected_outcomes',
  'risks_and_limitations',
];

export const LIST_SECTION_KEYS = ['datasets', 'baselines', 'metrics'];

export const PROPOSAL_SECTION_ORDER = [...TEXT_SECTION_KEYS, ...LIST_SECTION_KEYS];

export const PROPOSAL_SECTION_TITLES = {
  problem_statement: 'Problem',
  motivation: 'Motivation',
  hypothesis: 'Hypothesis',
  proposed_method: 'Proposed method',
  technical_details: 'Technical details',
  difference_from_prior_art: 'How it differs from prior work',
  experiment_plan: 'Experiment plan',
  expected_outcomes: 'Expected outcomes',
  risks_and_limitations: 'Risks and limitations',
  datasets: 'Datasets',
  baselines: 'Baselines',
  metrics: 'Metrics',
};

export const PROPOSAL_MD_TITLES = {
  problem_statement: 'Problem Statement',
  motivation: 'Motivation',
  hypothesis: 'Testable Hypothesis',
  proposed_method: 'Proposed Method',
  technical_details: 'Technical Details',
  difference_from_prior_art: 'Difference from Prior Art',
  experiment_plan: 'Experiment Plan',
  expected_outcomes: 'Expected Outcomes',
  risks_and_limitations: 'Risks and Limitations',
  datasets: 'Datasets',
  baselines: 'Baselines',
  metrics: 'Metrics',
};

export const MAX_SECTION_TEXT_CHARS = 4000;
export const MAX_LIST_ITEMS = 6;
export const PROPOSAL_POLL_INTERVAL_MS = 3000;
export const PROPOSAL_POLL_MAX_MS = 5 * 60 * 1000;

export const PROPOSAL_STAGE_LABELS = {
  building_context: 'Building context',
  generating: 'Writing the proposal',
  verifying: 'Checking it against your sources',
};

export const SOURCE_TAG_COPY = {
  paper: {
    label: 'From the papers',
    tooltip: 'Mentioned in the source papers',
    suggested: false,
  },
  suggested: {
    label: 'Suggested',
    tooltip: 'Added from general knowledge, please verify',
    suggested: true,
  },
};

export const PROPOSAL_UI_COPY = {
  unavailable: "Proposals aren't available on this backend.",
  busy: 'Another step is still running',
  olderVersionBar: 'Viewing an older version',
  restoreVersion: 'Restore as new version',
  staleBanner: 'The papers or the literature check behind this idea changed since this was written.',
  abstractOnlyLine: 'Based partly on abstracts only',
  expectedOutcomesNote: 'Predictions, not results',
  regenerateConfirm: 'Creates a new version. Your edits stay in version history.',
  conflictMessage: 'A newer version exists. Reload the latest version to continue editing.',
  ideaDeleted: 'This idea was deleted.',
  partialStatus: 'Draft',
  editedStatus: 'Edited',
  generatingStatus: 'Generating…',
  copySuccess: 'Copied',
};

export const PROPOSAL_ERROR_COPY = {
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
    message: 'The proposal request timed out before finishing.',
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  },
  invalid_output: {
    message: 'The model returned an unusable proposal draft.',
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  },
  busy: {
    message: PROPOSAL_UI_COPY.busy,
    action: 'poll',
    actionLabel: '',
    retryable: true,
  },
  not_found: {
    message: PROPOSAL_UI_COPY.ideaDeleted,
    action: 'close',
    actionLabel: 'Close',
    retryable: false,
  },
  unavailable: {
    message: PROPOSAL_UI_COPY.unavailable,
    action: 'none',
    actionLabel: '',
    retryable: false,
  },
};

export function canDevelopIdea(idea, runActive = false) {
  if (runActive) return false;
  const cs = idea?.check_status;
  return cs !== 'pending' && cs !== 'running';
}

export function getDevelopButtonLabel(hasProposal = false) {
  return hasProposal ? 'View proposal' : 'Develop into proposal';
}

export function mapProposalError(code, fallbackMessage = '', httpStatus = 0) {
  let key = String(code || '').trim();
  if (!key) {
    if (httpStatus === 409) key = 'busy';
    else if (httpStatus === 404) key = 'not_found';
    else if (httpStatus === 401 || httpStatus === 403) key = 'bad_key';
    else if (httpStatus === 429) key = 'rate_limited';
    else if (httpStatus === 504) key = 'timeout';
  }
  const spec = PROPOSAL_ERROR_COPY[key];
  if (spec) {
    return {
      code: key,
      message:
        fallbackMessage && key !== 'bad_key' && key !== 'provider_unavailable' && key !== 'busy'
          ? spec.message || fallbackMessage
          : spec.message,
      action: spec.action,
      actionLabel: spec.actionLabel,
      retryable: spec.retryable,
    };
  }
  return {
    code: key || 'unknown',
    message: fallbackMessage || 'Something went wrong while generating the proposal.',
    action: 'retry',
    actionLabel: 'Try again',
    retryable: true,
  };
}

export function mapWarningText(raw) {
  const s = String(raw || '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low.includes('contains novelty claim') || low.includes('removed novelty claim') || low.includes('novelty claim')) {
    return "This text makes a claim of newness that the literature check can't back up.";
  }
  if (low.includes('removed unsupported number')) {
    return 'A number not found in the source notes was removed from Expected outcomes.';
  }
  if (low.includes('retagged') || low.includes('re-labeled') || low.includes('suggested')) {
    return 'Some items not found in the papers were labeled as suggested.';
  }
  if (low.includes('invalid grounding') || low.includes('removed invalid')) {
    return 'Some unverified source references were removed.';
  }
  if (low.includes('trimmed') || low.includes('word limit')) {
    return 'One or more sections were shortened to stay within length limits.';
  }
  if (low.includes('dropped') && low.includes('chunk')) {
    return 'Full-text excerpts were trimmed to fit the model context window.';
  }
  return s;
}

export function collectProposalWarnings(proposal) {
  const raw = [];
  if (Array.isArray(proposal?.warnings)) {
    raw.push(...proposal.warnings);
  }
  const sections = proposal?.sections || {};
  for (const key of PROPOSAL_SECTION_ORDER) {
    const sec = sections[key];
    if (Array.isArray(sec?.warnings)) {
      raw.push(...sec.warnings);
    }
  }
  const seen = new Set();
  const out = [];
  for (const item of raw) {
    const mapped = mapWarningText(item);
    if (mapped && !seen.has(mapped)) {
      seen.add(mapped);
      out.push(mapped);
    }
  }
  return out;
}

export function formatProposalStaleReasons(reasons) {
  if (!Array.isArray(reasons) || reasons.length === 0) {
    return ['A referenced paper analysis or literature check changed.'];
  }
  return reasons.map((r) => {
    if (typeof r === 'string') return r;
    const field = FIELD_LABELS[r.field] || r.field || '';
    if (r.kind === 'verdict' || r.reason === 'verdict_changed') {
      return 'Literature check verdict changed.';
    }
    if (field) {
      const why = r.reason === 'missing' ? 'missing' : r.reason === 'paper_removed' ? 'paper removed' : 'changed';
      return `${field} (${why})`;
    }
    return r.reason || 'Source changed';
  });
}

export function resolveGroundingChips(grounding, idea) {
  if (!Array.isArray(grounding) || grounding.length === 0) return [];
  const refs = Array.isArray(idea?.card?.refs) ? idea.card.refs : Array.isArray(idea?.refs) ? idea.refs : [];
  const closest = Array.isArray(idea?.verdict?.closest) ? idea.verdict.closest : [];

  const paperByIdx = new Map();
  for (const r of refs) {
    if (r?.paper_index != null) {
      paperByIdx.set(`P${r.paper_index}`, r.paper_title || r.paper_id || `P${r.paper_index}`);
    }
  }

  return grounding
    .map((g, i) => {
      if (!g || typeof g !== 'object') return null;
      if (g.paper && g.field) {
        const paperLabel = String(g.paper).trim();
        const fieldLabel = FIELD_LABELS[g.field] || g.field;
        const paperTitle = paperByIdx.get(paperLabel) || '';
        return {
          key: `p-${paperLabel}-${g.field}-${i}`,
          kind: paperTitle ? 'paper' : 'unknown',
          label: `${paperLabel} · ${fieldLabel}`,
          tooltip: paperTitle ? `${paperTitle} — ${fieldLabel}` : `${paperLabel} · ${fieldLabel}`,
          href: null,
        };
      }
      if (g.prior_art) {
        const paRaw = String(g.prior_art).trim();
        const paLow = paRaw.toLowerCase();
        const match = closest.find((cp) => {
          const t = String(cp?.title || '').toLowerCase();
          return t && (t.includes(paLow) || paLow.includes(t.split(':')[0]));
        });
        const short = paRaw.length > 36 ? `${paRaw.slice(0, 35).trim()}…` : paRaw;
        const href = match ? match.url || match.pdf_url || (match.doi ? `https://doi.org/${match.doi}` : null) : null;
        return {
          key: `pa-${paRaw}-${i}`,
          kind: match ? 'prior_art' : 'unknown',
          label: `Prior art: ${short}`,
          tooltip: match?.title || paRaw,
          href,
        };
      }
      return null;
    })
    .filter(Boolean);
}

export function getSourceTagMeta(source) {
  return source === 'paper' ? SOURCE_TAG_COPY.paper : SOURCE_TAG_COPY.suggested;
}

export function formatRelativeTime(iso, nowMs = Date.now()) {
  if (!iso) return '';
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return '';
  const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (diffSec < 60) return 'just now';
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins} min ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

export function buildVersionOptions(versions, activeVersion, nowMs = Date.now()) {
  const list = Array.isArray(versions) ? [...versions] : [];
  list.sort((a, b) => (Number(b.version) || 0) - (Number(a.version) || 0));
  const latestVersion = list.length > 0 ? Number(list[0].version) : Number(activeVersion) || 1;
  return {
    latestVersion,
    isOlderVersion: Number(activeVersion) < latestVersion,
    options: list.map((v) => {
      const src = v.source === 'edited' ? 'edited' : v.status === 'partial' ? 'draft' : 'generated';
      const ago = formatRelativeTime(v.created_at, nowMs);
      return {
        version: Number(v.version),
        label: `Version ${v.version} · ${src}${ago ? ` · ${ago}` : ''}`,
      };
    }),
  };
}

export function slugifyFilename(title, version = 1) {
  const base = String(title || 'proposal')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60) || 'proposal';
  return `${base}-v${version}.md`;
}

export function formatProposalMarkdownClient(
  proposal,
  { closestPapers = [], model = null, createdAt = null, version = null } = {}
) {
  const p = proposal || {};
  const lines = [`# ${p.title || 'Research Proposal'}`];
  if (p.summary && String(p.summary).trim()) {
    lines.push('', String(p.summary).trim());
  }
  if (p.prior_art_note && String(p.prior_art_note).trim()) {
    lines.push('', `> **Prior-art check:** ${String(p.prior_art_note).trim()}`);
  }

  const formatG = (grounding) => {
    if (!Array.isArray(grounding) || grounding.length === 0) return '';
    const parts = [];
    for (const g of grounding) {
      if (!g || typeof g !== 'object') continue;
      if (g.paper && g.field) {
        parts.push(`${g.paper} · ${FIELD_LABELS[g.field] || g.field}`);
      } else if (g.prior_art) {
        parts.push(`prior art: ${g.prior_art}`);
      }
    }
    return parts.length > 0 ? ` (${parts.join('; ')})` : '';
  };

  const escapeMdListPipe = (str) => String(str || '').replace(/\|/g, '\\|');

  const sections = p.sections || {};
  for (const key of PROPOSAL_SECTION_ORDER) {
    const sec = sections[key];
    if (!sec || typeof sec !== 'object') continue;
    const heading = PROPOSAL_MD_TITLES[key] || key;
    if (LIST_SECTION_KEYS.includes(key)) {
      const items = Array.isArray(sec.items) ? sec.items : [];
      if (items.length === 0) continue;
      lines.push('', `## ${heading}`);
      for (const it of items) {
        if (!it || typeof it !== 'object') continue;
        const name = escapeMdListPipe(String(it.name || '').trim());
        const src = String(it.source || 'suggested');
        const note = it.note ? ` — ${escapeMdListPipe(it.note)}` : '';
        lines.push(`- **${name}** \`[${src}]\`${note}${formatG(it.grounding)}`);
      }
    } else {
      const text = String(sec.text || '').trim();
      if (!text) continue;
      lines.push('', `## ${heading}`, `${text}${formatG(sec.grounding)}`);
    }
  }

  if (Array.isArray(closestPapers) && closestPapers.length > 0) {
    lines.push('', '## Closest Prior Art');
    for (const cp of closestPapers.slice(0, 5)) {
      if (!cp || typeof cp !== 'object') continue;
      const t = cp.title || 'Untitled';
      const yr = cp.year || 'n/d';
      const lbl = cp.label || 'related';
      const url = cp.url || cp.pdf_url || '';
      const labelMd = url ? `[${t}](${url})` : t;
      const diff = cp.differs ? ` — ${cp.differs}` : '';
      lines.push(`- **${labelMd}** (${yr}, \`${lbl}\`)${diff}`);
    }
  }

  const footerBits = [];
  if (createdAt) footerBits.push(String(createdAt).slice(0, 10));
  if (model) footerBits.push(`model: ${model}`);
  if (version != null) footerBits.push(`v${version}`);
  if (footerBits.length > 0) {
    lines.push('', '---', `*Generated ${footerBits.join(' · ')}*`);
  }

  return `${lines.join('\n').trim()}\n`;
}

/* -------------------- Drawer Reducer -------------------- */

export function createInitialProposalState() {
  return {
    phase: 'idle', // idle | loading | generating | polling | ready | error
    stage: null, // building_context | generating | verifying
    stageMessage: '',
    version: null,
    status: null, // done | partial | failed
    source: null, // generated | edited
    provider: null,
    model: null,
    createdAt: null,
    proposal: null, // { title, summary, prior_art_note, evidence_level, warnings, sections }
    streamedKeys: [],
    stale: false,
    staleReasons: [],
    versions: [],
    editedSections: [],
    error: null,
  };
}

export function hydrateProposalRecord(rec) {
  if (!rec || typeof rec !== 'object') return createInitialProposalState();
  return {
    phase: 'ready',
    stage: null,
    stageMessage: '',
    version: rec.version ?? 1,
    status: rec.status || 'done',
    source: rec.source || 'generated',
    provider: rec.provider || null,
    model: rec.model || null,
    createdAt: rec.created_at || null,
    proposal: rec.proposal || null,
    streamedKeys: Object.keys(rec.proposal?.sections || {}),
    stale: Boolean(rec.stale),
    staleReasons: Array.isArray(rec.stale_reasons) ? rec.stale_reasons : [],
    versions: Array.isArray(rec.versions) ? rec.versions : [],
    editedSections: Array.isArray(rec.edited_sections) ? rec.edited_sections : [],
    error: null,
  };
}

export function applyProposalSseEvent(state, eventName, payload) {
  const base = state || createInitialProposalState();
  const data = payload && typeof payload === 'object' ? payload : {};

  switch (eventName) {
    case 'status': {
      const stage = data.stage || base.stage;
      return {
        ...base,
        phase: 'generating',
        stage,
        stageMessage: data.message || PROPOSAL_STAGE_LABELS[stage] || 'Working…',
        error: null,
      };
    }

    case 'section': {
      const key = data.key;
      if (!key) return base;
      const curProposal = base.proposal || { sections: {}, warnings: [] };
      const curSections = { ...(curProposal.sections || {}) };
      const content = data.content && typeof data.content === 'object' ? data.content : {};
      curSections[key] = LIST_SECTION_KEYS.includes(key)
        ? {
            items: Array.isArray(content.items) ? content.items : [],
            grounding: Array.isArray(data.grounding) ? data.grounding : content.grounding || [],
            warnings: Array.isArray(data.warnings) ? data.warnings : [],
          }
        : {
            text: typeof content.text === 'string' ? content.text : typeof data.content === 'string' ? data.content : '',
            grounding: Array.isArray(data.grounding) ? data.grounding : content.grounding || [],
            warnings: Array.isArray(data.warnings) ? data.warnings : [],
          };
      const streamedKeys = base.streamedKeys.includes(key) ? base.streamedKeys : [...base.streamedKeys, key];
      return {
        ...base,
        phase: 'generating',
        proposal: { ...curProposal, sections: curSections },
        streamedKeys,
      };
    }

    case 'result': {
      if (data.proposal) {
        return {
          ...hydrateProposalRecord(data),
          phase: 'ready',
        };
      }
      return {
        ...base,
        phase: 'ready',
        proposal: data,
        streamedKeys: Object.keys(data.sections || {}),
      };
    }

    case 'error': {
      const err = mapProposalError(data.code, data.message || '');
      return {
        ...base,
        phase: base.proposal ? 'ready' : 'error',
        error: err,
      };
    }

    case 'done': {
      const finalStatus = data.status || base.status || 'done';
      return {
        ...base,
        phase: base.error && !base.proposal ? 'error' : 'ready',
        stage: null,
        stageMessage: '',
        status: finalStatus,
        version: data.version ?? base.version,
      };
    }

    default:
      return base;
  }
}

/* -------------------- Edit State Machine -------------------- */

export function createEditDraft(proposal) {
  const sections = proposal?.sections || {};
  const draft = {};
  for (const key of PROPOSAL_SECTION_ORDER) {
    const sec = sections[key];
    if (LIST_SECTION_KEYS.includes(key)) {
      draft[key] = {
        items: Array.isArray(sec?.items)
          ? sec.items.map((it) => ({
              name: String(it?.name || ''),
              note: String(it?.note || ''),
              source: it?.source === 'paper' ? 'paper' : 'suggested',
            }))
          : [],
      };
    } else {
      draft[key] = { text: typeof sec?.text === 'string' ? sec.text : '' };
    }
  }
  return draft;
}

export function computeDirtySections(originalDraft, currentDraft) {
  const dirty = [];
  for (const key of PROPOSAL_SECTION_ORDER) {
    if (JSON.stringify(originalDraft?.[key] ?? null) !== JSON.stringify(currentDraft?.[key] ?? null)) {
      dirty.push(key);
    }
  }
  return dirty;
}

export function validateEditDraft(draft, dirtyKeys) {
  const errors = {};
  for (const key of dirtyKeys) {
    if (LIST_SECTION_KEYS.includes(key)) {
      const items = draft?.[key]?.items || [];
      if (items.length > MAX_LIST_ITEMS) {
        errors[key] = `Maximum ${MAX_LIST_ITEMS} items allowed.`;
      } else if (items.some((it) => !String(it?.name || '').trim())) {
        errors[key] = 'Each item needs a name.';
      }
    } else {
      const text = String(draft?.[key]?.text || '');
      if (text.length > MAX_SECTION_TEXT_CHARS) {
        errors[key] = `Maximum ${MAX_SECTION_TEXT_CHARS} characters allowed.`;
      }
    }
  }
  return errors;
}

export function buildEditPayload(draft, dirtyKeys, baseVersion) {
  const sections = {};
  for (const key of dirtyKeys) {
    if (LIST_SECTION_KEYS.includes(key)) {
      sections[key] = {
        items: (draft[key]?.items || []).slice(0, MAX_LIST_ITEMS).map((it) => ({
          name: String(it.name || '').trim(),
          source: it.source === 'paper' ? 'paper' : 'suggested',
          ...(String(it.note || '').trim() ? { note: String(it.note).trim() } : {}),
        })),
      };
    } else {
      sections[key] = { text: String(draft[key]?.text || '') };
    }
  }
  return { sections, base_version: Number(baseVersion) };
}

export function decideEntryAction(getResult) {
  if (getResult?.unavailable) return 'unavailable';
  if (getResult?.busy) return 'poll';
  if (getResult?.notFound) return 'expand';
  if (getResult?.record) return 'show';
  return 'error';
}

/* -------------------- API helpers (with mock mode) -------------------- */

const _mockProposalStore = new Map();

export async function fetchProposal(runId, ideaId, { version = null, fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) {
    return mockFetchProposal(runId, ideaId, version);
  }
  const qs = version != null ? `?version=${encodeURIComponent(version)}` : '';
  try {
    const res = await fetchFn(
      `/api/v1/novelty/proposals/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}${qs}`
    );
    if (res.status === 404) return { notFound: true, record: null };
    if (res.status === 409) return { busy: true, record: null };
    if (res.status === 405) return { unavailable: true, record: null };
    if (!res.ok) return { error: mapProposalError('', '', res.status), record: null };
    const data = await res.json();
    return { notFound: false, record: data };
  } catch {
    return { unavailable: true, record: null };
  }
}

export async function expandProposalStream(
  runId,
  ideaId,
  body = {},
  { signal, onEvent, fetchFn = fetch } = {}
) {
  if (isIdeasMockEnabled()) {
    return runMockExpandStream(runId, ideaId, body, { signal, onEvent });
  }
  let res;
  try {
    res = await fetchFn(
      `/api/v1/novelty/ideas/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}/expand`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
        signal,
      }
    );
  } catch (err) {
    if (err?.name === 'AbortError') return { aborted: true, error: null };
    return { aborted: false, error: mapProposalError('unavailable', '', 0) };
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
    return { aborted: false, error: mapProposalError(code, msg, res.status) };
  }

  if (!res.body) return { aborted: false, error: null };

  let fatalError = null;
  try {
    for await (const ev of iterateSseStream(res.body, signal, parseRawNoveltySseEvent)) {
      if (!ev) continue;
      if (ev.type === 'error') {
        fatalError = mapProposalError(ev.payload?.code, ev.payload?.message || '');
      }
      onEvent?.(ev.type, ev.payload);
    }
  } catch (err) {
    if (err?.name === 'AbortError') return { aborted: true, error: null };
    return { aborted: false, error: mapProposalError('timeout', 'Stream interrupted.') };
  }
  return { aborted: false, error: fatalError };
}

export async function saveProposalEdit(
  runId,
  ideaId,
  payload,
  { fetchFn = fetch } = {}
) {
  if (isIdeasMockEnabled()) {
    return mockSaveEdit(runId, ideaId, payload);
  }
  try {
    const res = await fetchFn(
      `/api/v1/novelty/proposals/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}`,
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }
    );
    if (res.status === 409) {
      return { ok: false, conflict: true, error: mapProposalError('conflict', PROPOSAL_UI_COPY.conflictMessage, 409) };
    }
    if (!res.ok) {
      let errBody = {};
      try {
        errBody = await res.json();
      } catch {
        errBody = {};
      }
      const msg = errBody?.error?.message || errBody?.message || '';
      return { ok: false, conflict: false, error: mapProposalError('', msg, res.status) };
    }
    const data = await res.json();
    return { ok: true, record: data };
  } catch {
    return { ok: false, conflict: false, error: mapProposalError('unavailable') };
  }
}

export async function deleteProposal(runId, ideaId, { fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) {
    _mockProposalStore.delete(`${runId}:${ideaId}`);
    return { ok: true };
  }
  try {
    const res = await fetchFn(
      `/api/v1/novelty/proposals/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}`,
      { method: 'DELETE' }
    );
    if (res.status === 404) return { ok: true, notFound: true };
    return { ok: res.ok };
  } catch {
    return { ok: false };
  }
}

export async function fetchProposalMarkdown(runId, ideaId, { fetchFn = fetch } = {}) {
  if (isIdeasMockEnabled()) {
    const list = _mockProposalStore.get(`${runId}:${ideaId}`) || [];
    const latest = list[0];
    return latest
      ? { ok: true, markdown: formatProposalMarkdownClient(latest.proposal, { model: latest.model, createdAt: latest.created_at, version: latest.version }) }
      : { ok: false, markdown: '' };
  }
  try {
    const res = await fetchFn(
      `/api/v1/novelty/proposals/${encodeURIComponent(runId)}/${encodeURIComponent(ideaId)}/export.md`
    );
    if (!res.ok) return { ok: false, markdown: '' };
    return { ok: true, markdown: await res.text() };
  } catch {
    return { ok: false, markdown: '' };
  }
}

export async function pollProposalUntilReady(
  runId,
  ideaId,
  {
    intervalMs = PROPOSAL_POLL_INTERVAL_MS,
    maxMs = PROPOSAL_POLL_MAX_MS,
    signal,
    fetchFn = fetchProposal,
    sleepFn = defaultSleep,
    nowFn = Date.now,
  } = {}
) {
  const started = nowFn();
  while (!signal?.aborted && nowFn() - started < maxMs) {
    const res = await fetchFn(runId, ideaId);
    if (res?.record) return { stoppedReason: 'ready', record: res.record };
    if (res?.unavailable) return { stoppedReason: 'unavailable', record: null };
    try {
      await sleepFn(intervalMs, signal);
    } catch {
      return { stoppedReason: 'aborted', record: null };
    }
  }
  return { stoppedReason: signal?.aborted ? 'aborted' : 'timeout', record: null };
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

/* -------------------- Mock Mode (VITE_CHAT_MOCK=1) -------------------- */

function buildMockProposalBody(ideaId) {
  return {
    idea_id: ideaId,
    title: 'Adaptive Rank Allocation for Layer-wise LoRA Finetuning',
    summary: 'Dynamically reallocate LoRA ranks across transformer layers using rolling gradient variance.',
    evidence_level: ideaId === 'idea-m3' ? 'abstract_only' : 'full_text',
    prior_art_note: 'No close match among 47 papers searched across Semantic Scholar and OpenAlex.',
    warnings: ideaId === 'idea-m3' ? ['contains novelty claim'] : [],
    sections: {
      problem_statement: {
        text: 'Uniform LoRA rank allocation wastes adapter parameters on saturated layers while under-allocating capacity to high-variance layers.',
        grounding: [{ paper: 'P1', field: 'limitations' }],
      },
      motivation: {
        text: 'Low-budget finetuning runs on 7B–13B models frequently hit memory ceilings before matching full-finetuning quality.',
        grounding: [{ paper: 'P1', field: 'results' }],
      },
      hypothesis: {
        text: 'Reallocating the same total rank budget every 200 steps improves validation accuracy by at least 1.5 points on instruction benchmarks versus fixed uniform rank.',
        grounding: [{ paper: 'P1', field: 'methodology' }],
      },
      proposed_method: {
        text: '1. Initialize all LoRA layers with uniform rank $r_0$.\n2. Track exponential moving average of gradient norms.\n3. Prune low-energy singular directions and reassign budget to top-variance layers.',
        grounding: [{ paper: 'P1', field: 'algorithms' }],
      },
      technical_details: {
        text: 'Score layer $l$ with $s_l = \\text{EMA}(\\|\\nabla B_l A_l\\|_F)$ and normalize ranks so $\\sum_l r_l = R_{\\text{total}}$.',
        grounding: [{ paper: 'P1', field: 'algorithms' }],
      },
      difference_from_prior_art: {
        text: 'Prior work uses fixed or manually tuned schedules per block rather than online gradient-norm reallocation.',
        grounding: [{ prior_art: 'Q-KVServe' }],
      },
      experiment_plan: {
        text: 'Evaluate on 7B decoder models with fixed total rank budget. Ablations: (a) reallocation frequency, (b) EMA decay, (c) energy threshold.',
        grounding: [{ paper: 'P1', field: 'experiments' }],
      },
      expected_outcomes: {
        text: 'Higher downstream accuracy at matched parameter count and lower wasted capacity in upper layers.',
        grounding: [],
      },
      risks_and_limitations: {
        text: 'Frequent rank changes may briefly destabilize Adam optimizer moments.',
        grounding: [],
      },
      datasets: {
        items: [
          { name: 'Alpaca-cleaned', source: 'paper', note: 'Instruction tuning split' },
          { name: 'GSM8K', source: 'suggested', note: 'Reasoning check' },
        ],
      },
      baselines: {
        items: [
          { name: 'Uniform LoRA (r=16)', source: 'paper' },
          { name: 'DoRA', source: 'suggested' },
        ],
      },
      metrics: {
        items: [
          { name: 'Exact match', source: 'paper' },
          { name: 'Peak VRAM (GB)', source: 'suggested' },
        ],
      },
    },
  };
}

function mockFetchProposal(runId, ideaId, version) {
  const key = `${runId}:${ideaId}`;
  const list = _mockProposalStore.get(key);
  if (!list || list.length === 0) return { notFound: true, record: null };
  const target = version != null ? list.find((r) => r.version === Number(version)) : list[0];
  if (!target) return { notFound: true, record: null };
  return {
    notFound: false,
    record: {
      ...target,
      versions: list.map((r) => ({
        version: r.version,
        created_at: r.created_at,
        source: r.source,
        status: r.status,
        model: r.model,
      })),
    },
  };
}

function mockSaveEdit(runId, ideaId, payload) {
  const txt = JSON.stringify(payload.sections || {}).toLowerCase();
  if (txt.includes('mock conflict')) {
    return {
      ok: false,
      conflict: true,
      error: mapProposalError('conflict', PROPOSAL_UI_COPY.conflictMessage, 409),
    };
  }
  const key = `${runId}:${ideaId}`;
  const list = _mockProposalStore.get(key) || [];
  const latest = list[0];
  if (!latest || latest.version !== Number(payload.base_version)) {
    return {
      ok: false,
      conflict: true,
      error: mapProposalError('conflict', PROPOSAL_UI_COPY.conflictMessage, 409),
    };
  }
  const mergedSections = { ...(latest.proposal.sections || {}) };
  for (const [k, v] of Object.entries(payload.sections || {})) {
    mergedSections[k] = { ...(mergedSections[k] || {}), ...v };
  }
  const next = {
    ...latest,
    version: latest.version + 1,
    source: 'edited',
    edited_sections: Object.keys(payload.sections || {}),
    created_at: new Date().toISOString(),
    proposal: { ...latest.proposal, sections: mergedSections },
  };
  list.unshift(next);
  _mockProposalStore.set(key, list.slice(0, 5));
  return {
    ok: true,
    record: {
      ...next,
      versions: list.slice(0, 5).map((r) => ({
        version: r.version,
        created_at: r.created_at,
        source: r.source,
        status: r.status,
        model: r.model,
      })),
    },
  };
}

async function runMockExpandStream(runId, ideaId, _body, { signal, onEvent } = {}) {
  const sleep = (ms) => defaultSleep(ms, signal);
  try {
    onEvent?.('status', { stage: 'building_context', message: 'Building context' });
    await sleep(250);
    onEvent?.('status', { stage: 'generating', message: 'Writing the proposal' });
    const full = buildMockProposalBody(ideaId);
    for (const key of PROPOSAL_SECTION_ORDER) {
      await sleep(180);
      const sec = full.sections[key];
      onEvent?.('section', { key, content: sec, grounding: sec.grounding || [], warnings: [] });
    }
    onEvent?.('status', { stage: 'verifying', message: 'Checking it against your sources' });
    await sleep(200);
    const key = `${runId}:${ideaId}`;
    const existing = _mockProposalStore.get(key) || [];
    const nextVer = existing.length > 0 ? existing[0].version + 1 : 1;
    const rec = {
      version: nextVer,
      status: 'done',
      source: 'generated',
      provider: 'agy',
      model: 'mock-model',
      created_at: new Date().toISOString(),
      stale: ideaId === 'idea-m2',
      stale_reasons: ideaId === 'idea-m2' ? [{ field: 'methodology', reason: 'changed' }] : [],
      edited_sections: [],
      proposal: full,
    };
    existing.unshift(rec);
    _mockProposalStore.set(key, existing.slice(0, 5));
    const withVersions = {
      ...rec,
      versions: existing.slice(0, 5).map((r) => ({
        version: r.version,
        created_at: r.created_at,
        source: r.source,
        status: r.status,
        model: r.model,
      })),
    };
    onEvent?.('result', withVersions);
    onEvent?.('done', { status: 'done', version: nextVer });
    return { aborted: false, error: null };
  } catch {
    return { aborted: true, error: null };
  }
}
