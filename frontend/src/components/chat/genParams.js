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

export function formatUsageLatency(latencyMs) {
  if (typeof latencyMs !== 'number' || !Number.isFinite(latencyMs) || latencyMs < 0) {
    return '';
  }
  if (latencyMs < 1000) {
    return `${Math.round(latencyMs)}ms`;
  }
  if (latencyMs < 10000) {
    return `${(latencyMs / 1000).toFixed(1)}s`;
  }
  return `${Math.round(latencyMs / 1000)}s`;
}

export function formatCustomParamsTooltip(params) {
  if (!params || typeof params !== 'object') return '';
  const parts = [];
  if (typeof params.temperature === 'number' && Number.isFinite(params.temperature)) {
    parts.push(`temperature ${params.temperature}`);
  }
  if (typeof params.max_tokens === 'number' && Number.isFinite(params.max_tokens)) {
    parts.push(`max tokens ${params.max_tokens}`);
  }
  return parts.length > 0 ? `Custom settings: ${parts.join(', ')}` : '';
}

export function formatParamsNotes(params) {
  if (!params || typeof params !== 'object') {
    return { honoredText: '', clampedText: '', ignoredText: '' };
  }
  const ignored = Array.isArray(params.params_ignored) ? params.params_ignored : [];
  const honoredParts = [];
  if (typeof params.temperature === 'number' && !ignored.includes('temperature')) {
    honoredParts.push(`temperature ${params.temperature}`);
  }
  if (typeof params.max_tokens === 'number' && !ignored.includes('max_tokens')) {
    honoredParts.push(`max tokens ${params.max_tokens}`);
  }
  const honoredText = honoredParts.join(', ');
  const clampedText =
    params.max_tokens_clamped && typeof params.max_tokens === 'number'
      ? `max tokens limited to ${params.max_tokens} to fit context`
      : '';
  const ignoredLabels = ignored.map((p) => (p === 'max_tokens' ? 'max tokens' : p));
  const ignoredText =
    ignoredLabels.length > 0 ? `provider ignored: ${ignoredLabels.join(', ')}` : '';
  return { honoredText, clampedText, ignoredText };
}

export function formatUsageTooltip({ provider, usage, params } = {}) {
  const lines = [];
  if (provider) lines.push(`Provider: ${provider}`);
  if (usage && typeof usage === 'object') {
    if (typeof usage.latency_ms === 'number') {
      lines.push(`Total latency: ${formatUsageLatency(usage.latency_ms)}`);
    }
    if (typeof usage.first_token_ms === 'number') {
      lines.push(`First token: ${formatUsageLatency(usage.first_token_ms)}`);
    }
    const prefix = usage.estimated ? '~' : '';
    const estSuffix = usage.estimated ? ' (estimated)' : '';
    const pt = usage.prompt_tokens;
    const ct = usage.completion_tokens;
    const tot = usage.total_tokens ?? (pt != null && ct != null ? pt + ct : null);
    if (tot != null || pt != null || ct != null) {
      const detail =
        pt != null && ct != null ? `${prefix}${pt} in / ${prefix}${ct} out` : `${prefix}${tot} total`;
      lines.push(`Tokens: ${detail}${estSuffix}`);
    }
  }
  const { honoredText, clampedText, ignoredText } = formatParamsNotes(params);
  if (honoredText) lines.push(honoredText);
  if (clampedText) lines.push(clampedText);
  if (ignoredText) lines.push(ignoredText);
  return lines.join('\n');
}

export function getLengthGuardState(text, warnAt, maxLen) {
  const length = typeof text === 'string' ? text.length : 0;
  return {
    length,
    showCounter: length > warnAt,
    atLimit: length >= maxLen,
    overLimit: length > maxLen,
    label: `${length.toLocaleString()} / ${maxLen.toLocaleString()}`,
  };
}

export function buildCreateThreadBody({
  workspaceId = null,
  paperId = null,
  title = 'New Chat',
  draftSystemPrompt = '',
} = {}) {
  const body = { title: title || 'New Chat' };
  if (workspaceId) body.workspace_id = workspaceId;
  if (paperId) body.paper_id = paperId;
  const cleanPrompt = String(draftSystemPrompt || '').trim();
  if (cleanPrompt) body.system_prompt = cleanPrompt;
  return body;
}

