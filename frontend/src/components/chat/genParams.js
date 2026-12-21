/**
 * Pure generation-parameter & provider-capability helpers for Research Chat.
 * Handles temperature (0.0-2.0) and max_tokens (16-32768) persistence per provider:model,
 * clamping/validation, and runtime-learned unsupported parameter tracking.
 */

export const MIN_TEMPERATURE = 0.0;
export const MAX_TEMPERATURE = 2.0;
export const MIN_MAX_TOKENS = 16;
export const MAX_MAX_TOKENS = 32768;

export const UNSUPPORTED_PARAMS = {
  agy: ['temperature', 'max_tokens'],
  antigravity: ['temperature', 'max_tokens'],
};

export const LEARNED_UNSUPPORTED_KEY = 'rc.chat.params.learned_unsupported';

const defaultStorage = () => (typeof localStorage !== 'undefined' ? localStorage : null);

export function getParamStorageKey(provider, model) {
  const p = String(provider || 'default').trim().toLowerCase() || 'default';
  const m = String(model || 'default').trim() || 'default';
  return `rc.chat.params.${p}:${m}`;
}

export function clampTemperature(val) {
  if (val === '' || val === null || val === undefined) return null;
  const num = Number(val);
  if (!Number.isFinite(num)) return null;
  const clamped = Math.min(MAX_TEMPERATURE, Math.max(MIN_TEMPERATURE, num));
  return Math.round(clamped * 10) / 10;
}

export function clampMaxTokens(val) {
  if (val === '' || val === null || val === undefined) {
    return { value: null, clamped: false };
  }
  const num = Number.parseInt(String(val).trim(), 10);
  if (!Number.isFinite(num)) {
    return { value: null, clamped: false };
  }
  if (num < MIN_MAX_TOKENS) {
    return { value: MIN_MAX_TOKENS, clamped: true };
  }
  if (num > MAX_MAX_TOKENS) {
    return { value: MAX_MAX_TOKENS, clamped: true };
  }
  return { value: num, clamped: false };
}

export function loadGenParams(provider, model, storage = defaultStorage()) {
  const empty = { temperature: null, max_tokens: null };
  if (!storage) return empty;
  try {
    const raw = storage.getItem(getParamStorageKey(provider, model));
    if (!raw) return empty;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return empty;
    return {
      temperature: clampTemperature(parsed.temperature),
      max_tokens: clampMaxTokens(parsed.max_tokens).value,
    };
  } catch {
    return empty;
  }
}

export function saveGenParams(provider, model, params, storage = defaultStorage()) {
  const next = {
    temperature: clampTemperature(params?.temperature),
    max_tokens: clampMaxTokens(params?.max_tokens).value,
  };
  if (!storage) return next;
  try {
    const key = getParamStorageKey(provider, model);
    if (next.temperature === null && next.max_tokens === null) {
      storage.removeItem(key);
    } else {
      storage.setItem(key, JSON.stringify(next));
    }
  } catch {
    // ignore storage quota errors
  }
  return next;
}

export function resetGenParams(provider, model, storage = defaultStorage()) {
  if (storage) {
    try {
      storage.removeItem(getParamStorageKey(provider, model));
    } catch {
      // ignore
    }
  }
  return { temperature: null, max_tokens: null };
}

/**
 * Return an object containing ONLY explicitly set generation parameters (omits unset/null).
 */
export function buildParamFields(params) {
  const out = {};
  if (!params || typeof params !== 'object') return out;
  if (typeof params.temperature === 'number' && Number.isFinite(params.temperature)) {
    out.temperature = params.temperature;
  }
  if (typeof params.max_tokens === 'number' && Number.isFinite(params.max_tokens)) {
    out.max_tokens = Math.trunc(params.max_tokens);
  }
  return out;
}

function loadLearnedMap(storage = defaultStorage()) {
  if (!storage) return {};
  try {
    const raw = storage.getItem(LEARNED_UNSUPPORTED_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

export function getUnsupportedParams(provider, storage = defaultStorage()) {
  const p = String(provider || '').trim().toLowerCase();
  if (!p) return [];
  const staticList = UNSUPPORTED_PARAMS[p] || [];
  const learnedMap = loadLearnedMap(storage);
  const learnedList = Array.isArray(learnedMap[p]) ? learnedMap[p] : [];
  return Array.from(new Set([...staticList, ...learnedList]));
}

export function learnUnsupportedParams(provider, ignoredList, storage = defaultStorage()) {
  const p = String(provider || '').trim().toLowerCase();
  if (!p || !Array.isArray(ignoredList) || ignoredList.length === 0) return [];
  const learnedMap = loadLearnedMap(storage);
  const existing = Array.isArray(learnedMap[p]) ? learnedMap[p] : [];
  const merged = Array.from(new Set([...existing, ...ignoredList.filter((x) => typeof x === 'string')]));
  learnedMap[p] = merged;
  if (storage) {
    try {
      storage.setItem(LEARNED_UNSUPPORTED_KEY, JSON.stringify(learnedMap));
    } catch {
      // ignore
    }
  }
  return merged;
}
