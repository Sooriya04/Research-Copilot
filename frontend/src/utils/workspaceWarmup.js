/**
 * Pure workspace warm-up client and debounced/deduped scheduler (Task I4b).
 * Tells the backend which workspace is active so it can warm paper indexes in the background.
 * Feature-detected: first 404/405 or network failure disables for the session with zero spam.
 */

export const WARMUP_DEBOUNCE_MS = 800;
export const WARMUP_DEDUPE_MS = 5 * 60_000;
export const WARMUP_FORCE_MIN_INTERVAL_MS = 60_000;

let warmupApiAvailable = true;

export function isWarmupApiAvailable() {
  return warmupApiAvailable;
}

export function resetWarmupApiAvailability() {
  warmupApiAvailable = true;
}

function isMockEnabled() {
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env?.VITE_CHAT_MOCK === '1') {
      return true;
    }
  } catch {
    // Non-Vite runtime (node --test)
  }
  return typeof globalThis !== 'undefined' && globalThis.__RC_CHAT_MOCK__ === true;
}

export function isWorkspaceDeactivated(storage) {
  try {
    const store = storage || (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!store) return false;
    return store.getItem('rc_workspace_deactivated') === 'true';
  } catch {
    return false;
  }
}

export function normalizeWarmupResponse(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const toCount = (val) => {
    const n = Number(val);
    return Number.isFinite(n) && n >= 0 ? n : 0;
  };
  return {
    ok: true,
    warming: toCount(src.warming),
    papersTotal: toCount(src.papers_total ?? src.papersTotal),
    skippedNotIngested: toCount(src.skipped_not_ingested ?? src.skippedNotIngested),
  };
}

/**
 * POST /api/v1/workspaces/{workspaceId}/activate
 * Returns normalized { ok, warming, papersTotal, skippedNotIngested } or null on 404/405/network/abort.
 */
export async function activateWorkspace(workspaceId, { fetchFn, signal } = {}) {
  const id = typeof workspaceId === 'string' ? workspaceId.trim() : '';
  if (!id || !warmupApiAvailable) return null;

  if (isMockEnabled()) {
    return normalizeWarmupResponse({
      warming: 3,
      papers_total: 5,
      skipped_not_ingested: 2,
    });
  }

  const doFetch = fetchFn || (typeof fetch === 'function' ? fetch : null);
  if (!doFetch) return null;

  try {
    const res = await doFetch(`/api/v1/workspaces/${encodeURIComponent(id)}/activate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal,
    });
    if (!res) {
      warmupApiAvailable = false;
      return null;
    }
    if (res.status === 404 || res.status === 405) {
      warmupApiAvailable = false;
      return null;
    }
    if (!res.ok) {
      return null;
    }
    let body = {};
    try {
      body = typeof res.json === 'function' ? await res.json() : {};
    } catch {
      body = {};
    }
    return normalizeWarmupResponse(body);
  } catch (err) {
    if (err?.name === 'AbortError') {
      return null;
    }
    // Network error / server unreachable: disable for the rest of the session
    warmupApiAvailable = false;
    return null;
  }
}

export function createWarmupScheduler({
  activate = activateWorkspace,
  debounceMs = WARMUP_DEBOUNCE_MS,
  dedupeMs = WARMUP_DEDUPE_MS,
  forceMinIntervalMs = WARMUP_FORCE_MIN_INTERVAL_MS,
  now = () => Date.now(),
  setTimeoutFn = setTimeout,
  clearTimeoutFn = clearTimeout,
  isDeactivated = isWorkspaceDeactivated,
  isAvailable = isWarmupApiAvailable,
} = {}) {
  let timer = null;
  let seq = 0;
  let activeController = null;
  let disabled = false;
  let lastActivatedId = null;
  let lastActivatedAt = 0;
  let lastForcedAt = 0;
  let lastResult = null;
  let pendingId = null;
  let pendingForce = false;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeoutFn(timer);
      timer = null;
    }
  };

  const abortInFlight = () => {
    if (activeController) {
      try {
        activeController.abort();
      } catch {
        // Ignore abort errors
      }
      activeController = null;
    }
  };

  const runNow = async (workspaceId, force) => {
    if (disabled || !isAvailable() || isDeactivated()) return null;

    const ts = now();
    if (!force && lastActivatedId === workspaceId && ts - lastActivatedAt < dedupeMs) {
      return lastResult;
    }
    if (force && lastActivatedId === workspaceId && lastForcedAt > 0 && ts - lastForcedAt < forceMinIntervalMs) {
      return lastResult;
    }

    abortInFlight();
    const mySeq = ++seq;
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    activeController = controller;

    let result = null;
    try {
      result = await activate(workspaceId, { signal: controller?.signal });
    } catch {
      result = null;
    }

    if (mySeq !== seq) {
      // Stale response; a newer request superseded this one
      return null;
    }
    activeController = null;

    if (!isAvailable()) {
      disabled = true;
      return null;
    }
    if (result && result.ok) {
      lastActivatedId = workspaceId;
      lastActivatedAt = now();
      if (force) lastForcedAt = lastActivatedAt;
      lastResult = result;
    }
    return result;
  };

  return {
    schedule(workspaceId, { force = false } = {}) {
      const id = typeof workspaceId === 'string' ? workspaceId.trim() : '';
      if (!id || disabled || !isAvailable() || isDeactivated()) return;

      const ts = now();
      if (!force && lastActivatedId === id && ts - lastActivatedAt < dedupeMs) {
        return;
      }
      if (force && lastActivatedId === id && lastForcedAt > 0 && ts - lastForcedAt < forceMinIntervalMs) {
        return;
      }

      // If switching to a different workspace or forcing, cancel any stale pending timer
      pendingId = id;
      pendingForce = force;
      clearTimer();
      timer = setTimeoutFn(() => {
        const targetId = pendingId;
        const targetForce = pendingForce;
        timer = null;
        pendingId = null;
        pendingForce = false;
        if (targetId) {
          void runNow(targetId, targetForce);
        }
      }, debounceMs);
    },

    cancel() {
      clearTimer();
      pendingId = null;
      pendingForce = false;
      seq += 1;
      abortInFlight();
    },

    getStatus() {
      return {
        disabled: disabled || !isAvailable(),
        lastActivatedId,
        lastActivatedAt,
        lastForcedAt,
        lastResult,
      };
    },
  };
}

export const warmupScheduler = createWarmupScheduler();
