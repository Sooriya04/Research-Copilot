/**
 * Pure ingest status store, poller, debounced enqueue coordinator, and mock timeline
 * for Task I3b ("Select = ingest"). Framework-free core with a thin React hook.
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { getPaperIdentity } from '../../utils/researchState.js';
import { isAbstractEvidence } from './citationHelpers.js';

export const INGEST_POLL_FAST_MS = 1500;
export const INGEST_POLL_SLOW_MS = 5000;
export const INGEST_BACKOFF_AFTER_MS = 60_000;
export const INGEST_MAX_POLL_MS = 10 * 60_000;
export const INGEST_DEBOUNCE_MS = 300;
export const INGEST_ENQUEUE_BATCH_SIZE = 10;
export const INGEST_STATUS_BATCH_SIZE = 50;

export const INGEST_STAGE_LABELS = {
  resolving: 'Finding paper',
  fetching_pdf: 'Downloading PDF',
  parsing: 'Parsing',
  chunking: 'Splitting',
  embedding: 'Indexing',
  storing: 'Saving',
};

export const INGEST_ERROR_MESSAGES = {
  paywalled: 'This paper is behind a paywall',
  no_text_extracted: 'This PDF looks scanned (no text). Upload a text-based PDF',
  too_large: 'PDF is too large',
  not_a_pdf: "Couldn't download the PDF",
  download_failed: "Couldn't download the PDF",
  parse_failed: "Couldn't parse the PDF",
  internal_error: 'Something went wrong',
  cancelled: 'Cancelled',
  paper_not_found: 'Paper not found',
  no_pdf_available: 'No downloadable PDF was found. Answers use the abstract.',
};

const VALID_STATES = new Set([
  'not_ingested',
  'queued',
  'running',
  'ready',
  'abstract_only',
  'failed',
]);

let ingestApiAvailable = true;

export function isIngestApiAvailable() {
  return ingestApiAvailable;
}

export function resetIngestApiAvailability() {
  ingestApiAvailable = true;
}

function isMockEnabled() {
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env?.VITE_CHAT_MOCK === '1') {
      return true;
    }
  } catch {
    // Ignore non-Vite runtimes (node --test)
  }
  return typeof globalThis !== 'undefined' && globalThis.__RC_CHAT_MOCK__ === true;
}

export function isIngestInFlight(state) {
  return state === 'queued' || state === 'running';
}

export function isIngestTerminal(state) {
  return (
    state === 'ready' ||
    state === 'abstract_only' ||
    state === 'failed' ||
    state === 'not_ingested'
  );
}

export function getIngestStageLabel(stage) {
  if (!stage) return '';
  return INGEST_STAGE_LABELS[stage] || String(stage).replace(/_/g, ' ');
}

export function getIngestErrorMessage(errorCode, fallbackMessage = '') {
  if (errorCode && INGEST_ERROR_MESSAGES[errorCode]) {
    return INGEST_ERROR_MESSAGES[errorCode];
  }
  return fallbackMessage || 'Something went wrong';
}

export function normalizeIngestItem(raw, fallbackPaperId = null) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const paperId = src.paper_id || src.paperId || fallbackPaperId || null;
  const rawState = String(src.state || src.status || 'not_ingested').toLowerCase();
  const state = VALID_STATES.has(rawState) ? rawState : 'not_ingested';
  const rawProgress = Number(src.progress);
  const progress = Number.isFinite(rawProgress)
    ? Math.max(0, Math.min(100, Math.round(rawProgress)))
    : state === 'ready' || state === 'abstract_only'
      ? 100
      : 0;

  return {
    paperId,
    canonicalId: src.canonical_id || src.canonicalId || paperId,
    state,
    stage: state === 'running' ? src.stage || null : null,
    progress,
    chunkCount: Number.isFinite(Number(src.chunk_count ?? src.chunkCount))
      ? Number(src.chunk_count ?? src.chunkCount)
      : 0,
    pageCount: Number.isFinite(Number(src.page_count ?? src.pageCount))
      ? Number(src.page_count ?? src.pageCount)
      : 0,
    embeddingState: src.embedding_state ?? src.embeddingState ?? null,
    graphState: src.graph_state ?? src.graphState ?? null,
    errorCode: src.error_code ?? src.errorCode ?? null,
    errorMessage: src.error_message ?? src.errorMessage ?? src.error ?? null,
    ingestedAt: src.ingested_at ?? src.ingestedAt ?? null,
    timedOut: Boolean(src.timedOut),
    updatedAt: Date.now(),
  };
}

/**
 * Resolve effective citation/evidence state for a paper.
 * Ingest state wins when known (`ready` overrides I1b `paperStatesMap`).
 */
export function resolveEffectivePaperState(paperId, statusMap, paperStatesMap = {}) {
  const item = statusMap instanceof Map ? statusMap.get(paperId) : statusMap?.[paperId];
  if (item?.state === 'ready') return 'full_text';
  if (item?.state === 'abstract_only') return 'abstract_only';
  return paperStatesMap?.[paperId] || null;
}

/**
 * Pure badge view-model for `PaperStatusBadge` and unit tests.
 */
export function getPaperBadgeViewModel(statusItem, { paperStateFallback = null, isSelected = false } = {}) {
  const state = statusItem?.state || null;

  if (!statusItem || state === 'not_ingested') {
    if (isAbstractEvidence(paperStateFallback)) {
      return {
        visible: true,
        kind: 'abstract_only',
        label: 'Abstract only',
        tooltip: 'No downloadable PDF was found. Answers use the abstract.',
        progress: 0,
        showProgress: false,
        showCancel: false,
        showRetry: false,
        showReadButton: false,
        showUploadButton: true,
        keywordTag: false,
        keywordTooltip: '',
        graphNote: '',
      };
    }
    if (!isSelected) {
      return { visible: false, kind: 'none', label: '' };
    }
    return {
      visible: true,
      kind: 'not_ingested',
      label: 'Not read yet',
      tooltip: 'Download and index the full text of this paper.',
      progress: 0,
      showProgress: false,
      showCancel: false,
      showRetry: false,
      showReadButton: true,
      showUploadButton: false,
      keywordTag: false,
      keywordTooltip: '',
      graphNote: '',
    };
  }

  if (statusItem.timedOut && isIngestInFlight(state)) {
    return {
      visible: true,
      kind: 'timed_out',
      label: 'Still working… check back',
      tooltip: 'Ingestion is taking longer than expected. Answers still work from the abstract.',
      progress: statusItem.progress || 0,
      showProgress: false,
      showCancel: false,
      showRetry: false,
      showReadButton: false,
      showUploadButton: false,
      keywordTag: false,
      keywordTooltip: '',
      graphNote: '',
    };
  }

  if (state === 'queued') {
    return {
      visible: true,
      kind: 'queued',
      label: 'Queued',
      tooltip: 'Waiting to download and index the full paper.',
      progress: 0,
      showProgress: false,
      showCancel: true,
      showRetry: false,
      showReadButton: false,
      showUploadButton: false,
      keywordTag: false,
      keywordTooltip: '',
      graphNote: '',
    };
  }

  if (state === 'running') {
    const stageLabel = getIngestStageLabel(statusItem.stage);
    return {
      visible: true,
      kind: 'running',
      label: stageLabel ? `Reading… ${stageLabel}` : 'Reading…',
      tooltip: stageLabel
        ? `${stageLabel} (${statusItem.progress || 0}%)`
        : `Reading paper (${statusItem.progress || 0}%)`,
      progress: statusItem.progress || 0,
      showProgress: true,
      showCancel: false,
      showRetry: false,
      showReadButton: false,
      showUploadButton: false,
      keywordTag: false,
      keywordTooltip: '',
      graphNote: '',
    };
  }

  if (state === 'ready') {
    const emb = statusItem.embeddingState;
    const isKeywordOnly = emb === 'lexical_only' || emb === 'none' || emb === 'partial';
    const graphNote = statusItem.graphState === 'running' ? 'building graph…' : '';
    const tipParts = ['Full text indexed'];
    if (statusItem.chunkCount > 0) tipParts.push(`${statusItem.chunkCount} chunks`);
    if (graphNote) tipParts.push(graphNote);
    return {
      visible: true,
      kind: 'ready',
      label: 'Ready',
      tooltip: tipParts.join(' · '),
      progress: 100,
      showProgress: false,
      showCancel: false,
      showRetry: false,
      showReadButton: false,
      showUploadButton: false,
      keywordTag: isKeywordOnly,
      keywordTooltip: isKeywordOnly
        ? 'Semantic search will turn on once embeddings finish'
        : '',
      graphNote,
    };
  }

  if (state === 'abstract_only') {
    return {
      visible: true,
      kind: 'abstract_only',
      label: 'Abstract only',
      tooltip: 'No downloadable PDF was found. Answers use the abstract.',
      progress: 100,
      showProgress: false,
      showCancel: false,
      showRetry: false,
      showReadButton: false,
      showUploadButton: true,
      keywordTag: false,
      keywordTooltip: '',
      graphNote: '',
    };
  }

  // failed
  return {
    visible: true,
    kind: 'failed',
    label: statusItem.errorCode === 'cancelled' ? 'Cancelled' : "Couldn't read paper",
    tooltip: getIngestErrorMessage(statusItem.errorCode, statusItem.errorMessage),
    progress: 0,
    showProgress: false,
    showCancel: false,
    showRetry: true,
    showReadButton: false,
    showUploadButton: false,
    keywordTag: false,
    keywordTooltip: '',
    graphNote: '',
  };
}

export function getScopeChipIngestSummary(paperIds = [], statusMap) {
  const ids = Array.isArray(paperIds) ? paperIds : [];
  let inFlightCount = 0;
  for (const id of ids) {
    const item = statusMap instanceof Map ? statusMap.get(id) : statusMap?.[id];
    if (item && isIngestInFlight(item.state) && !item.timedOut) {
      inFlightCount += 1;
    }
  }
  return {
    inFlightCount,
    showDot: inFlightCount > 0,
    tooltip:
      inFlightCount === 0
        ? ''
        : inFlightCount === 1
          ? 'Reading 1 paper…'
          : `Reading ${inFlightCount} papers…`,
  };
}

// ---------- In-memory Mock Timeline (VITE_CHAT_MOCK=1) ----------
const MOCK_STAGES = [
  { stage: 'resolving', progress: 5 },
  { stage: 'fetching_pdf', progress: 20 },
  { stage: 'parsing', progress: 40 },
  { stage: 'chunking', progress: 55 },
  { stage: 'embedding', progress: 70 },
  { stage: 'storing', progress: 90 },
];
const mockEntries = new Map();

function evaluateMockItem(paperId) {
  const entry = mockEntries.get(paperId);
  if (!entry) {
    return normalizeIngestItem({ paper_id: paperId, state: 'not_ingested' }, paperId);
  }
  if (entry.cancelled) {
    return normalizeIngestItem(
      { paper_id: paperId, state: 'failed', error_code: 'cancelled', error_message: 'Cancelled' },
      paperId
    );
  }
  const idLower = String(paperId || '').toLowerCase();
  const elapsed = Date.now() - entry.startedAt;
  const stepMs = idLower.includes('slow') ? 3400 : 800;

  if (elapsed < 400) {
    return normalizeIngestItem({ paper_id: paperId, state: 'queued', progress: 0 }, paperId);
  }
  const stageIdx = Math.floor((elapsed - 400) / stepMs);
  if (stageIdx < MOCK_STAGES.length) {
    const st = MOCK_STAGES[stageIdx];
    return normalizeIngestItem(
      { paper_id: paperId, state: 'running', stage: st.stage, progress: st.progress },
      paperId
    );
  }
  if (idLower.includes('nopdf')) {
    return normalizeIngestItem(
      { paper_id: paperId, state: 'abstract_only', error_code: 'no_pdf_available', progress: 100 },
      paperId
    );
  }
  if (idLower.includes('paywall')) {
    return normalizeIngestItem(
      { paper_id: paperId, state: 'failed', error_code: 'paywalled', error_message: 'HTTP 403' },
      paperId
    );
  }
  if (idLower.includes('scanned')) {
    return normalizeIngestItem(
      {
        paper_id: paperId,
        state: 'failed',
        error_code: 'no_text_extracted',
        error_message: 'No text extracted',
      },
      paperId
    );
  }
  return normalizeIngestItem(
    {
      paper_id: paperId,
      state: 'ready',
      progress: 100,
      chunk_count: 14,
      page_count: 9,
      embedding_state: idLower.includes('lexical') ? 'lexical_only' : 'full',
      graph_state: 'done',
      ingested_at: new Date().toISOString(),
    },
    paperId
  );
}

// ---------- Pure Poller ----------
export function createIngestPoller({
  fetchStatus,
  setTimeoutFn = (fn, ms) => setTimeout(fn, ms),
  clearTimeoutFn = (id) => clearTimeout(id),
  nowFn = () => Date.now(),
  isHiddenFn = () => (typeof document !== 'undefined' ? Boolean(document.hidden) : false),
  onUpdate,
  onTransition,
  onDisabled,
} = {}) {
  let trackedIds = [];
  let timerId = null;
  let inFlight = false;
  let activeAbort = null;
  let stopped = false;
  let pollingStartedAt = null;
  let initialRestoreDone = false;
  const lastKnownState = new Map();

  const clearTimer = () => {
    if (timerId != null) {
      clearTimeoutFn(timerId);
      timerId = null;
    }
  };

  const scheduleNext = (hasActive) => {
    clearTimer();
    if (stopped || !hasActive || isHiddenFn() || !ingestApiAvailable) return;
    const elapsed = pollingStartedAt != null ? nowFn() - pollingStartedAt : 0;
    if (elapsed >= INGEST_MAX_POLL_MS) {
      const timedOutItems = [];
      for (const id of trackedIds) {
        const prev = lastKnownState.get(id);
        if (prev && isIngestInFlight(prev.state)) {
          const next = { ...prev, timedOut: true, updatedAt: nowFn() };
          lastKnownState.set(id, next);
          timedOutItems.push(next);
        }
      }
      if (timedOutItems.length > 0 && onUpdate) {
        onUpdate(timedOutItems);
      }
      return;
    }
    const delay = elapsed >= INGEST_BACKOFF_AFTER_MS ? INGEST_POLL_SLOW_MS : INGEST_POLL_FAST_MS;
    timerId = setTimeoutFn(() => {
      timerId = null;
      pollOnce();
    }, delay);
  };

  const pollOnce = async () => {
    if (stopped || inFlight || !ingestApiAvailable || trackedIds.length === 0) return;
    if (isHiddenFn()) return;

    inFlight = true;
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    activeAbort = controller;

    try {
      const updates = [];
      for (let i = 0; i < trackedIds.length; i += INGEST_STATUS_BATCH_SIZE) {
        const batch = trackedIds.slice(i, i + INGEST_STATUS_BATCH_SIZE);
        const res = await fetchStatus(batch, { signal: controller?.signal });
        if (res?.disabled) {
          ingestApiAvailable = false;
          onDisabled?.();
          return;
        }
        const items = Array.isArray(res?.results) ? res.results : [];
        for (let j = 0; j < batch.length; j += 1) {
          const reqId = batch[j];
          const raw = items.find((it) => (it?.paper_id || it?.paperId) === reqId) || items[j];
          const norm = normalizeIngestItem(raw, reqId);
          const prev = lastKnownState.get(reqId);
          lastKnownState.set(reqId, norm);
          updates.push(norm);
          if (initialRestoreDone && prev && prev.state !== norm.state) {
            onTransition?.(reqId, prev.state, norm.state, norm);
          }
        }
      }
      initialRestoreDone = true;
      if (updates.length > 0) onUpdate?.(updates);

      const hasActive = trackedIds.some((id) => isIngestInFlight(lastKnownState.get(id)?.state));
      if (hasActive) {
        if (pollingStartedAt == null) pollingStartedAt = nowFn();
      } else {
        pollingStartedAt = null;
      }
      scheduleNext(hasActive);
    } catch (err) {
      if (err?.name === 'AbortError') return;
      ingestApiAvailable = false;
      onDisabled?.();
    } finally {
      if (activeAbort === controller) activeAbort = null;
      inFlight = false;
    }
  };

  return {
    setIds(ids, { seedMap } = {}) {
      const clean = Array.from(new Set((ids || []).map((x) => String(x || '').trim()).filter(Boolean)));
      trackedIds = clean;
      if (seedMap instanceof Map) {
        for (const [k, v] of seedMap.entries()) {
          if (!lastKnownState.has(k) && v) lastKnownState.set(k, v);
        }
      }
      if (clean.length === 0) {
        clearTimer();
        return;
      }
      if (!isHiddenFn() && ingestApiAvailable) {
        pollOnce();
      }
    },
    refresh() {
      if (!stopped && !isHiddenFn() && trackedIds.length > 0 && ingestApiAvailable) {
        pollingStartedAt = pollingStartedAt ?? nowFn();
        pollOnce();
      }
    },
    onVisibilityChange(hidden) {
      if (hidden) {
        clearTimer();
      } else if (trackedIds.length > 0 && ingestApiAvailable) {
        pollOnce();
      }
    },
    stop() {
      stopped = true;
      clearTimer();
      if (activeAbort) {
        activeAbort.abort();
        activeAbort = null;
      }
    },
  };
}

// ---------- Pure Debounced ensureIngestion ----------
export function createEnsureIngestion({
  enqueueFn,
  getStatus,
  onOptimisticUpdate,
  setTimeoutFn = (fn, ms) => setTimeout(fn, ms),
  clearTimeoutFn = (id) => clearTimeout(id),
  debounceMs = INGEST_DEBOUNCE_MS,
} = {}) {
  const pending = new Map();
  let timerId = null;

  const flush = async () => {
    timerId = null;
    if (!ingestApiAvailable || pending.size === 0) {
      pending.clear();
      return [];
    }
    const entries = Array.from(pending.values());
    pending.clear();
    const out = [];

    for (let i = 0; i < entries.length; i += INGEST_ENQUEUE_BATCH_SIZE) {
      const slice = entries.slice(i, i + INGEST_ENQUEUE_BATCH_SIZE);
      const bodyPapers = slice.map((e) => e.payload);
      const force = slice.some((e) => e.force);
      const res = await enqueueFn(bodyPapers, { force });
      if (res?.disabled) {
        ingestApiAvailable = false;
        return out;
      }
      const results = Array.isArray(res?.results) ? res.results : [];
      for (const raw of results) {
        const norm = normalizeIngestItem(raw);
        if (norm.paperId) {
          out.push(norm);
          onOptimisticUpdate?.(norm);
        }
      }
    }
    return out;
  };

  return function ensureIngestion(papers, { workspaceId = null, force = false } = {}) {
    if (!ingestApiAvailable) return;
    const list = Array.isArray(papers) ? papers : papers ? [papers] : [];
    let added = false;

    for (const p of list) {
      const paperId = typeof p === 'string' ? p.trim() : getPaperIdentity(p);
      if (!paperId) continue;

      const existing = getStatus?.(paperId);
      if (!force && existing) {
        if (
          existing.state === 'queued' ||
          existing.state === 'running' ||
          existing.state === 'ready' ||
          existing.state === 'abstract_only' ||
          existing.state === 'failed'
        ) {
          continue;
        }
      }

      const payload = { paper_id: paperId };
      if (workspaceId) payload.workspace_id = workspaceId;
      if (p && typeof p === 'object') {
        if (p.title) payload.title = p.title;
        if (p.doi) payload.doi = p.doi;
        if (p.arxiv_id) payload.arxiv_id = p.arxiv_id;
        if (p.openalex_id) payload.openalex_id = p.openalex_id;
        if (p.pdf_url) payload.pdf_url = p.pdf_url;
        if (p.abstract) payload.abstract = p.abstract;
      }
      pending.set(paperId, { payload, force: Boolean(force) });
      added = true;
    }

    if (!added) return;
    if (timerId != null) clearTimeoutFn(timerId);
    if (debounceMs <= 0) {
      flush();
    } else {
      timerId = setTimeoutFn(() => {
        flush();
      }, debounceMs);
    }
  };
}

// ---------- Default Fetch Transport + Shared Session Store ----------
const sharedStatusMap = new Map();
const subscribers = new Set();
let activePoller = null;

function notifySubscribers() {
  const snap = new Map(sharedStatusMap);
  for (const fn of subscribers) {
    try {
      fn(snap);
    } catch {
      // Ignore subscriber errors
    }
  }
}

function upsertSharedItems(items) {
  let changed = false;
  for (const item of items || []) {
    if (!item?.paperId) continue;
    sharedStatusMap.set(item.paperId, item);
    changed = true;
  }
  if (changed) notifySubscribers();
}

export function getIngestStatusSnapshot() {
  return new Map(sharedStatusMap);
}

export function subscribeIngestStatus(listener) {
  subscribers.add(listener);
  return () => subscribers.delete(listener);
}

async function defaultFetchStatus(ids, { signal } = {}) {
  if (!ingestApiAvailable) return { disabled: true, results: [] };
  if (isMockEnabled()) {
    return { results: ids.map((id) => evaluateMockItem(id)) };
  }
  try {
    const q = encodeURIComponent(ids.join(','));
    const res = await fetch(`/api/v1/papers/ingest/status?ids=${q}`, { signal });
    if (res.status === 404) return { disabled: true, results: [] };
    if (!res.ok) return { results: [] };
    return await res.json();
  } catch (err) {
    if (err?.name === 'AbortError') throw err;
    return { disabled: true, results: [] };
  }
}

async function defaultEnqueue(papers, { force = false } = {}) {
  if (!ingestApiAvailable) return { disabled: true, results: [] };
  if (isMockEnabled()) {
    const now = Date.now();
    const results = papers.map((p) => {
      if (!mockEntries.has(p.paper_id) || force) {
        mockEntries.set(p.paper_id, { startedAt: now, cancelled: false });
      }
      return evaluateMockItem(p.paper_id);
    });
    return { results };
  }
  try {
    const res = await fetch('/api/v1/papers/ingest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ papers, force }),
    });
    if (res.status === 404) return { disabled: true, results: [] };
    if (!res.ok) return { results: [] };
    return await res.json();
  } catch {
    return { disabled: true, results: [] };
  }
}

const defaultEnsureIngestion = createEnsureIngestion({
  enqueueFn: defaultEnqueue,
  getStatus: (id) => sharedStatusMap.get(id),
  onOptimisticUpdate: (item) => {
    upsertSharedItems([item]);
    activePoller?.refresh();
  },
});

export function ensureIngestion(papers, opts = {}) {
  defaultEnsureIngestion(papers, opts);
}

export function seedUploadedPaperIngest(paperId, ingestPayload) {
  if (!paperId || !ingestPayload) return;
  const norm = normalizeIngestItem(
    { ...ingestPayload, paper_id: paperId, state: ingestPayload.state || 'queued' },
    paperId
  );
  if (isMockEnabled()) {
    mockEntries.set(paperId, { startedAt: Date.now(), cancelled: false });
  }
  upsertSharedItems([norm]);
  activePoller?.refresh();
}

export async function retryPaperIngest(paperId, paperMeta = null, workspaceId = null) {
  if (!paperId || !ingestApiAvailable) return null;
  if (isMockEnabled()) {
    mockEntries.set(paperId, { startedAt: Date.now(), cancelled: false });
    const item = evaluateMockItem(paperId);
    upsertSharedItems([item]);
    activePoller?.refresh();
    return item;
  }
  try {
    const res = await fetch(`/api/v1/papers/${encodeURIComponent(paperId)}/ingest`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        force: true,
        ...(workspaceId ? { workspace_id: workspaceId } : {}),
        ...(paperMeta?.title ? { title: paperMeta.title } : {}),
        ...(paperMeta?.doi ? { doi: paperMeta.doi } : {}),
        ...(paperMeta?.arxiv_id ? { arxiv_id: paperMeta.arxiv_id } : {}),
        ...(paperMeta?.openalex_id ? { openalex_id: paperMeta.openalex_id } : {}),
        ...(paperMeta?.pdf_url ? { pdf_url: paperMeta.pdf_url } : {}),
      }),
    });
    if (res.status === 404) {
      ingestApiAvailable = false;
      return null;
    }
    if (!res.ok) return null;
    const data = await res.json();
    const norm = normalizeIngestItem(data, paperId);
    upsertSharedItems([norm]);
    activePoller?.refresh();
    return norm;
  } catch {
    return null;
  }
}

export async function cancelPaperIngest(paperId) {
  if (!paperId || !ingestApiAvailable) return null;
  if (isMockEnabled()) {
    const existing = mockEntries.get(paperId);
    if (existing) existing.cancelled = true;
    const item = evaluateMockItem(paperId);
    upsertSharedItems([item]);
    return item;
  }
  try {
    const res = await fetch(`/api/v1/papers/ingest/${encodeURIComponent(paperId)}`, {
      method: 'DELETE',
    });
    if (!res.ok) return null;
    const data = await res.json();
    const norm = normalizeIngestItem(data, paperId);
    upsertSharedItems([norm]);
    return norm;
  } catch {
    return null;
  }
}

/**
 * Thin React hook that subscribes to shared ingest status and polls the active paperIds.
 */
export function useIngestStatus(paperIds = [], { onTransition } = {}) {
  const [statusMap, setStatusMap] = useState(() => getIngestStatusSnapshot());
  const onTransitionRef = useRef(onTransition);
  onTransitionRef.current = onTransition;

  const idsKey = useMemo(() => {
    const clean = Array.from(new Set((paperIds || []).filter(Boolean))).sort();
    return clean.join('\u0001');
  }, [paperIds]);

  useEffect(() => {
    const unsub = subscribeIngestStatus(setStatusMap);
    return unsub;
  }, []);

  useEffect(() => {
    const ids = idsKey ? idsKey.split('\u0001') : [];
    const poller = createIngestPoller({
      fetchStatus: defaultFetchStatus,
      onUpdate: upsertSharedItems,
      onTransition: (paperId, fromState, toState, item) => {
        onTransitionRef.current?.(paperId, fromState, toState, item);
      },
    });
    activePoller = poller;
    poller.setIds(ids, { seedMap: sharedStatusMap });

    const onVis = () => {
      if (typeof document !== 'undefined') {
        poller.onVisibilityChange(Boolean(document.hidden));
      }
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVis);
    }

    return () => {
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVis);
      }
      poller.stop();
      if (activePoller === poller) activePoller = null;
    };
  }, [idsKey]);

  return statusMap;
}
