/**
 * Pure embedder health store, polling scheduler, view-models, and mock mode
 * for Task I2b. Framework-free core with a thin React hook.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

export const EMBEDDER_POLL_HEALTHY_MS = 60_000;
export const EMBEDDER_POLL_DOWN_MS = 15_000;
export const EMBEDDER_REFRESH_DEBOUNCE_MS = 400;
export const EMBEDDER_RECOVER_CONFIRM_MS = 3000;

export const LEXICAL_REASON_TOOLTIPS = {
  embedder_unavailable:
    'The embedding server was unavailable, so this answer used keyword matching.',
  model_missing:
    "The embedding model isn't installed, so this answer used keyword matching.",
  papers_not_embedded:
    "These papers aren't embedded yet, so this answer used keyword matching. They'll be indexed automatically.",
  model_mismatch:
    'These papers were indexed with a different embedding model and will be re-indexed automatically.',
};

let embedderApiAvailable = true;

export function isEmbedderApiAvailable() {
  return embedderApiAvailable;
}

export function resetEmbedderApiAvailability() {
  embedderApiAvailable = true;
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

export function normalizeEmbedderStatus(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const emb = src.embedder && typeof src.embedder === 'object' ? src.embedder : {};
  const err = emb.last_error && typeof emb.last_error === 'object' ? emb.last_error : null;
  const papers = src.papers && typeof src.papers === 'object' ? src.papers : {};
  const reembed = src.reembed && typeof src.reembed === 'object' ? src.reembed : {};

  const lexicalOnly = Number(papers.lexical_only) || 0;
  const partial = Number(papers.partial) || 0;
  const noneCount = Number(papers.none) || 0;

  return {
    available: emb.available !== false,
    model: typeof emb.model === 'string' && emb.model ? emb.model : 'nomic-embed-text',
    dim: typeof emb.dim === 'number' ? emb.dim : null,
    reason: err?.reason || null,
    message: err?.message || null,
    checkedAt: emb.checked_at || null,
    stalePapers: Math.max(0, lexicalOnly + partial + noneCount),
    reembed: {
      running: Boolean(reembed.running),
      queued: Math.max(0, Number(reembed.queued) || 0),
      done: Math.max(0, Number(reembed.done) || 0),
      failed: Math.max(0, Number(reembed.failed) || 0),
    },
  };
}

/**
 * Pure retrieval-mode answer tag view-model.
 * Returns null for hybrid, missing, or history-loaded messages.
 */
export function getRetrievalModeTag(retrievalMode, lexicalReason = null) {
  if (retrievalMode !== 'lexical') return null;
  const tooltip =
    (lexicalReason && LEXICAL_REASON_TOOLTIPS[lexicalReason]) ||
    LEXICAL_REASON_TOOLTIPS.embedder_unavailable;
  return {
    label: 'Keyword search',
    tooltip,
  };
}

/**
 * Pure banner view-model for EmbedderBanner and unit tests.
 */
export function getEmbedderBannerViewModel(
  status,
  {
    hasPaperInScope = false,
    apiAvailable = true,
    dismissedReason = null,
    reindexError = null,
    recoveredBanner = false,
  } = {}
) {
  if (!apiAvailable || !status) {
    return { visible: false, kind: 'hidden' };
  }

  if (status.available === false) {
    if (!hasPaperInScope && !(status.stalePapers > 0)) {
      return { visible: false, kind: 'hidden' };
    }
    const reasonKey = status.reason || 'unreachable';
    if (dismissedReason && dismissedReason === reasonKey) {
      return { visible: false, kind: 'hidden' };
    }
    if (status.reason === 'model_missing') {
      const model = status.model || 'nomic-embed-text';
      return {
        visible: true,
        kind: 'down',
        reason: 'model_missing',
        text: "Embedding model isn't installed. Answers use keyword search.",
        command: `ollama pull ${model}`,
        showCopyCommand: true,
        showCheckAgain: true,
        showDismiss: true,
        showReindexButton: false,
      };
    }
    if (status.reason === 'bad_response') {
      return {
        visible: true,
        kind: 'down',
        reason: 'bad_response',
        text: 'Embedding server returned an unexpected response. Answers use keyword search.',
        command: '',
        showCopyCommand: false,
        showCheckAgain: true,
        showDismiss: true,
        showReindexButton: false,
      };
    }
    return {
      visible: true,
      kind: 'down',
      reason: reasonKey,
      text: "Semantic search is off — the embedding server isn't reachable. Answers use keyword search.",
      command: '',
      showCopyCommand: false,
      showCheckAgain: true,
      showDismiss: true,
      showReindexButton: false,
    };
  }

  // Embedder is healthy
  const re = status.reembed || { running: false, queued: 0, done: 0 };
  const inProgress = re.running || re.queued > 0;
  if (status.stalePapers > 0 || inProgress) {
    const count = Math.max(status.stalePapers, re.queued || 0);
    const label = count === 1 ? '1 paper' : `${count} papers`;
    const progressSuffix = inProgress && re.done > 0 ? ` (${re.done} done)` : '';
    return {
      visible: true,
      kind: 'reindexing',
      reason: null,
      text: `Re-indexing ${label} for semantic search…${progressSuffix}`,
      command: '',
      showCopyCommand: false,
      showCheckAgain: false,
      showDismiss: false,
      showReindexButton: !inProgress,
      reindexError: reindexError || null,
    };
  }

  if (recoveredBanner) {
    return {
      visible: true,
      kind: 'recovered',
      reason: null,
      text: 'Semantic search is back',
      command: '',
      showCopyCommand: false,
      showCheckAgain: false,
      showDismiss: false,
      showReindexButton: false,
    };
  }

  return { visible: false, kind: 'hidden' };
}

// ---------- Pure Poller ----------
export function createEmbedderPoller({
  fetchStatus,
  setTimeoutFn = (fn, ms) => setTimeout(fn, ms),
  clearTimeoutFn = (id) => clearTimeout(id),
  isHiddenFn = () => (typeof document !== 'undefined' ? Boolean(document.hidden) : false),
  onUpdate,
  onDisabled,
  debounceMs = EMBEDDER_REFRESH_DEBOUNCE_MS,
} = {}) {
  let timerId = null;
  let debounceTimerId = null;
  let inFlight = false;
  let activeAbort = null;
  let stopped = false;

  const clearPollTimer = () => {
    if (timerId != null) {
      clearTimeoutFn(timerId);
      timerId = null;
    }
  };

  const clearDebounce = () => {
    if (debounceTimerId != null) {
      clearTimeoutFn(debounceTimerId);
      debounceTimerId = null;
    }
  };

  const scheduleNext = (available) => {
    clearPollTimer();
    if (stopped || isHiddenFn() || !embedderApiAvailable) return;
    const delay = available ? EMBEDDER_POLL_HEALTHY_MS : EMBEDDER_POLL_DOWN_MS;
    timerId = setTimeoutFn(() => {
      timerId = null;
      pollOnce();
    }, delay);
  };

  const pollOnce = async () => {
    if (stopped || inFlight || !embedderApiAvailable || isHiddenFn()) return;
    inFlight = true;
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    activeAbort = controller;

    try {
      const res = await fetchStatus({ signal: controller?.signal });
      if (res?.disabled) {
        embedderApiAvailable = false;
        clearPollTimer();
        onDisabled?.();
        return;
      }
      const norm = normalizeEmbedderStatus(res);
      onUpdate?.(norm);
      scheduleNext(norm.available);
    } catch (err) {
      if (err?.name === 'AbortError') return;
      embedderApiAvailable = false;
      clearPollTimer();
      onDisabled?.();
    } finally {
      if (activeAbort === controller) activeAbort = null;
      inFlight = false;
    }
  };

  return {
    start() {
      if (!stopped && !isHiddenFn() && embedderApiAvailable) {
        pollOnce();
      }
    },
    refreshNow() {
      clearDebounce();
      clearPollTimer();
      if (!stopped && !isHiddenFn() && embedderApiAvailable) {
        pollOnce();
      }
    },
    triggerDebouncedRefresh() {
      if (stopped || !embedderApiAvailable || isHiddenFn()) return;
      clearDebounce();
      debounceTimerId = setTimeoutFn(() => {
        debounceTimerId = null;
        pollOnce();
      }, debounceMs);
    },
    onVisibilityChange(hidden) {
      if (hidden) {
        clearPollTimer();
      } else if (!stopped && embedderApiAvailable) {
        pollOnce();
      }
    },
    stop() {
      stopped = true;
      clearPollTimer();
      clearDebounce();
      if (activeAbort) {
        activeAbort.abort();
        activeAbort = null;
      }
    },
  };
}

// ---------- Mock Scenarios (VITE_CHAT_MOCK=1) ----------
let mockScenario = 'healthy';
let mockReindexStep = 0;

export function setMockEmbedderScenario(promptOrName) {
  const s = String(promptOrName || '').toLowerCase();
  if (s.includes('mock embedder down') || s === 'down') {
    mockScenario = 'down';
    mockReindexStep = 0;
  } else if (s.includes('mock embedder model') || s === 'model') {
    mockScenario = 'model_missing';
    mockReindexStep = 0;
  } else if (s.includes('mock embedder up') || s === 'up') {
    mockScenario = 'recovering';
    mockReindexStep = 0;
  }
}

function getMockEmbedderPayload() {
  if (mockScenario === 'down') {
    return {
      embedder: {
        available: false,
        model: 'nomic-embed-text',
        dim: null,
        last_error: {
          reason: 'unreachable',
          message: 'Embedding server unreachable at http://localhost:11434',
        },
        checked_at: new Date().toISOString(),
      },
      papers: { full: 0, lexical_only: 2, partial: 0, none: 0 },
      reembed: { running: false, queued: 0, done: 0, failed: 0 },
    };
  }
  if (mockScenario === 'model_missing') {
    return {
      embedder: {
        available: false,
        model: 'nomic-embed-text',
        dim: null,
        last_error: {
          reason: 'model_missing',
          message: "Embedding model 'nomic-embed-text' isn't installed. Run: ollama pull nomic-embed-text",
        },
        checked_at: new Date().toISOString(),
      },
      papers: { full: 0, lexical_only: 2, partial: 0, none: 0 },
      reembed: { running: false, queued: 0, done: 0, failed: 0 },
    };
  }
  if (mockScenario === 'recovering') {
    const queued = Math.max(0, 2 - mockReindexStep);
    const done = Math.min(2, mockReindexStep);
    mockReindexStep += 1;
    if (queued === 0) mockScenario = 'healthy';
    return {
      embedder: {
        available: true,
        model: 'nomic-embed-text',
        dim: 768,
        last_error: null,
        checked_at: new Date().toISOString(),
      },
      papers: { full: done, lexical_only: queued, partial: 0, none: 0 },
      reembed: { running: queued > 0, queued, done, failed: 0 },
    };
  }
  return {
    embedder: {
      available: true,
      model: 'nomic-embed-text',
      dim: 768,
      last_error: null,
      checked_at: new Date().toISOString(),
    },
    papers: { full: 2, lexical_only: 0, partial: 0, none: 0 },
    reembed: { running: false, queued: 0, done: 0, failed: 0 },
  };
}

// ---------- Default Transport & Thin Hook ----------
async function defaultFetchEmbedderStatus({ signal } = {}) {
  if (!embedderApiAvailable) return { disabled: true };
  if (isMockEnabled()) return getMockEmbedderPayload();
  try {
    const res = await fetch('/api/v1/rag/embedding-status', { signal });
    if (res.status === 404) return { disabled: true };
    if (!res.ok) return { disabled: true };
    return await res.json();
  } catch (err) {
    if (err?.name === 'AbortError') throw err;
    return { disabled: true };
  }
}

export async function requestReindexStale() {
  if (!embedderApiAvailable) return { ok: false, error: 'Embedder status API unavailable.' };
  if (isMockEnabled()) {
    mockScenario = 'recovering';
    mockReindexStep = 0;
    return { ok: true, queued: 2, error: null };
  }
  try {
    const res = await fetch('/api/v1/rag/reembed', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope: 'stale' }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg = data?.error?.message || data?.detail || `Re-index failed (${res.status}).`;
      return { ok: false, queued: 0, error: msg };
    }
    return { ok: true, queued: Number(data?.queued) || 0, error: null };
  } catch (err) {
    return { ok: false, queued: 0, error: err?.message || 'Network error starting re-index.' };
  }
}

export function useEmbedderStatus() {
  const [status, setStatus] = useState(null);
  const [apiAvailable, setApiAvailable] = useState(() => isEmbedderApiAvailable());
  const [recoveredBanner, setRecoveredBanner] = useState(false);
  const pollerRef = useRef(null);
  const prevDownOrStaleRef = useRef(false);
  const recoverTimerRef = useRef(null);

  useEffect(() => {
    const poller = createEmbedderPoller({
      fetchStatus: defaultFetchEmbedderStatus,
      onUpdate: (next) => {
        setStatus(next);
        const wasProblem = prevDownOrStaleRef.current;
        const isNowClean =
          next.available &&
          next.stalePapers === 0 &&
          !next.reembed.running &&
          next.reembed.queued === 0;
        if (wasProblem && isNowClean) {
          setRecoveredBanner(true);
          if (recoverTimerRef.current) clearTimeout(recoverTimerRef.current);
          recoverTimerRef.current = setTimeout(() => {
            setRecoveredBanner(false);
            recoverTimerRef.current = null;
          }, EMBEDDER_RECOVER_CONFIRM_MS);
        }
        prevDownOrStaleRef.current = !next.available || next.stalePapers > 0 || next.reembed.running;
      },
      onDisabled: () => {
        setApiAvailable(false);
        setStatus(null);
      },
    });
    pollerRef.current = poller;
    poller.start();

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
      if (recoverTimerRef.current) clearTimeout(recoverTimerRef.current);
      poller.stop();
      pollerRef.current = null;
    };
  }, []);

  const refreshNow = useCallback(() => {
    pollerRef.current?.refreshNow();
  }, []);

  const triggerDebouncedRefresh = useCallback(() => {
    pollerRef.current?.triggerDebouncedRefresh();
  }, []);

  return {
    status,
    apiAvailable,
    recoveredBanner,
    refreshNow,
    triggerDebouncedRefresh,
  };
}
