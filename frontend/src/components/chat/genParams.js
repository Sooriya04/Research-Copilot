/**
 * Pure generation-parameter & provider-capability helpers for Research Chat.
 * Handles temperature (0.0-2.0) and max_tokens (16-32768) persistence per provider:model,
 * clamping/validation, and runtime-learned unsupported parameter tracking.
 */

export const MIN_TEMPERATURE = 0.0;
export const MAX_TEMPERATURE = 2.0;
export const MIN_MAX_TOKENS = 16;
export const MAX_MAX_TOKENS = 32768;

// legacy fallback for backends without capabilities
export const UNSUPPORTED_PARAMS = {
  agy: ['temperature', 'max_tokens'],
  antigravity: ['temperature', 'max_tokens'],
};

export const LEARNED_UNSUPPORTED_KEY = 'rc.chat.params.learned_unsupported';

// In-memory store populated from GET /settings/providers and overridden by /settings/providers/{id}/models
const providerCapabilitiesMap = new Map();
const modelContextWindowMap = new Map();

function normPid(providerId) {
  return String(providerId || '').trim().toLowerCase();
}

export function normalizeCapabilities(raw) {
  if (!raw || typeof raw !== 'object') return null;
  if (
    typeof raw.supports_temperature !== 'boolean' &&
    typeof raw.supports_max_tokens !== 'boolean' &&
    typeof raw.supports_streaming !== 'boolean' &&
    typeof raw.reports_usage !== 'boolean'
  ) {
    return null;
  }
  return {
    supports_temperature:
      typeof raw.supports_temperature === 'boolean' ? raw.supports_temperature : true,
    supports_max_tokens:
      typeof raw.supports_max_tokens === 'boolean' ? raw.supports_max_tokens : true,
    supports_streaming:
      typeof raw.supports_streaming === 'boolean' ? raw.supports_streaming : true,
    reports_usage:
      typeof raw.reports_usage === 'boolean' ? raw.reports_usage : true,
  };
}

export function setProviderCapabilities(providerId, capabilities) {
  const pid = normPid(providerId);
  const norm = normalizeCapabilities(capabilities);
  if (!pid || !norm) return null;
  providerCapabilitiesMap.set(pid, norm);
  return norm;
}

export function setProvidersListCapabilities(providers) {
  if (!Array.isArray(providers)) return;
  for (const p of providers) {
    if (p?.provider_id && p?.capabilities) {
      setProviderCapabilities(p.provider_id, p.capabilities);
    }
  }
}

export function getProviderCapabilities(providerId) {
  const pid = normPid(providerId);
  if (!pid) return null;
  return providerCapabilitiesMap.get(pid) || null;
}

export function resetProviderCapabilities() {
  providerCapabilitiesMap.clear();
  modelContextWindowMap.clear();
}

export function setModelContextWindow(providerId, modelId, contextWindow, windowSource) {
  const pid = normPid(providerId);
  const mid = String(modelId || '').trim();
  const num = Number(contextWindow);
  if (!pid || !mid || !Number.isFinite(num) || num <= 0) return null;
  const entry = {
    contextWindow: Math.round(num),
    windowSource: windowSource === 'default' ? 'default' : 'known',
  };
  modelContextWindowMap.set(`${pid}:${mid}`, entry);
  return entry;
}

export function getModelContextWindow(providerId, modelId) {
  const pid = normPid(providerId);
  const mid = String(modelId || '').trim();
  if (!pid || !mid) return null;
  return modelContextWindowMap.get(`${pid}:${mid}`) || null;
}

export function formatContextWindow(tokens) {
  const num = Number(tokens);
  if (!Number.isFinite(num) || num <= 0) return '';
  if (num < 1000) return String(Math.round(num));
  if (num < 1_000_000) return `${Math.round(num / 1024)}K`;
  const m = num / 1_048_576;
  if (Math.abs(m - Math.round(m)) < 0.05) {
    return `${Math.round(m)}M`;
  }
  return `${m.toFixed(1).replace(/\.0$/, '')}M`;
}

export function formatContextWindowDisplay(tokens, windowSource) {
  const base = formatContextWindow(tokens);
  if (!base) return { label: '', base: '', tooltip: '', isAssumed: false };
  const isAssumed = windowSource === 'default';
  const rounded = Math.round(Number(tokens));
  return {
    label: isAssumed ? `~${base}` : base,
    base,
    isAssumed,
    tooltip: isAssumed
      ? `Context window: ${rounded.toLocaleString()} tokens (assumed — unknown model)`
      : `Context window: ${rounded.toLocaleString()} tokens`,
  };
}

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
 * Return an object containing ONLY explicitly set generation parameters supported by the provider.
 */
export function buildParamFields(params, providerId = null, storage = defaultStorage()) {
  const out = {};
  if (!params || typeof params !== 'object') return out;
  const allowTemp = providerId ? isParamSupported(providerId, 'temperature', storage) : true;
  const allowMaxTok = providerId ? isParamSupported(providerId, 'max_tokens', storage) : true;
  if (allowTemp && typeof params.temperature === 'number' && Number.isFinite(params.temperature)) {
    out.temperature = params.temperature;
  }
  if (allowMaxTok && typeof params.max_tokens === 'number' && Number.isFinite(params.max_tokens)) {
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

export function isParamSupported(provider, param, storage = defaultStorage()) {
  const p = normPid(provider);
  if (!p || !param) return true;
  const caps = getProviderCapabilities(p);
  if (caps) {
    if (param === 'temperature') return caps.supports_temperature;
    if (param === 'max_tokens') return caps.supports_max_tokens;
    return true;
  }
  // legacy fallback for backends without capabilities
  const staticList = UNSUPPORTED_PARAMS[p] || [];
  const learnedMap = loadLearnedMap(storage);
  const learnedList = Array.isArray(learnedMap[p]) ? learnedMap[p] : [];
  return !staticList.includes(param) && !learnedList.includes(param);
}

export function getUnsupportedParams(provider, storage = defaultStorage()) {
  const p = normPid(provider);
  if (!p) return [];
  const caps = getProviderCapabilities(p);
  if (caps) {
    const out = [];
    if (!caps.supports_temperature) out.push('temperature');
    if (!caps.supports_max_tokens) out.push('max_tokens');
    return out;
  }
  // legacy fallback for backends without capabilities
  const staticList = UNSUPPORTED_PARAMS[p] || [];
  const learnedMap = loadLearnedMap(storage);
  const learnedList = Array.isArray(learnedMap[p]) ? learnedMap[p] : [];
  return Array.from(new Set([...staticList, ...learnedList]));
}

export function learnUnsupportedParams(provider, ignoredList, storage = defaultStorage()) {
  const p = normPid(provider);
  if (!p || !Array.isArray(ignoredList) || ignoredList.length === 0) return [];
  // Do not persist learned overrides when the backend already supplies authoritative capabilities
  if (getProviderCapabilities(p)) return [];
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

export function formatParamsNotes(params, providerId = null) {
  if (!params || typeof params !== 'object') {
    return { honoredText: '', clampedText: '', ignoredText: '' };
  }
  const caps = providerId ? getProviderCapabilities(providerId) : null;
  const rawIgnored = Array.isArray(params.params_ignored) ? params.params_ignored : [];
  const ignored = caps
    ? rawIgnored.filter((p) => {
        if (p === 'temperature' && !caps.supports_temperature) return false;
        if (p === 'max_tokens' && !caps.supports_max_tokens) return false;
        return true;
      })
    : rawIgnored;
  const honoredParts = [];
  if (typeof params.temperature === 'number' && !rawIgnored.includes('temperature')) {
    honoredParts.push(`temperature ${params.temperature}`);
  }
  if (typeof params.max_tokens === 'number' && !rawIgnored.includes('max_tokens')) {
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
    const caps = getProviderCapabilities(provider);
    if (caps && caps.reports_usage === false) {
      lines.push("This provider doesn't report token usage.");
    }
  }
  const { honoredText, clampedText, ignoredText } = formatParamsNotes(params, provider);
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

