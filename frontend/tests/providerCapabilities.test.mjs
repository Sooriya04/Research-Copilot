import { describe, it, beforeEach } from 'node:test';
import assert from 'node:assert/strict';

import {
  setProviderCapabilities,
  setProvidersListCapabilities,
  getProviderCapabilities,
  resetProviderCapabilities,
  getModelContextWindow,
  isParamSupported,
  learnUnsupportedParams,
  buildParamFields,
  formatContextWindow,
  formatContextWindowDisplay,
  formatParamsNotes,
  formatUsageTooltip,
  LEARNED_UNSUPPORTED_KEY,
} from '../src/components/chat/genParams.js';
import {
  fetchProviderModelsMap,
  getMockProvidersList,
  getMockProviderModelsResponse,
} from '../src/components/chat/streamClient.js';

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
    _map: map,
  };
}

describe('Task 9b — backend capabilities & context windows', () => {
  beforeEach(() => {
    resetProviderCapabilities();
    delete globalThis.__RC_CHAT_MOCK__;
  });

  it('stores capabilities from list rows and lets models response override them', async () => {
    const providers = [
      {
        provider_id: 'custom-override',
        model: 'm1',
        has_key: true,
        capabilities: {
          supports_temperature: true,
          supports_max_tokens: true,
          supports_streaming: true,
          reports_usage: true,
        },
      },
    ];
    await fetchProviderModelsMap(providers, async () => ({
      ok: true,
      json: async () => ({
        provider: 'custom-override',
        models: [
          { id: 'm1', name: 'm1', context_window: 131072, window_source: 'known' },
          { id: 'm2', name: 'm2', context_window: 8192, window_source: 'default' },
        ],
        source: 'live',
        error: null,
        capabilities: {
          supports_temperature: false,
          supports_max_tokens: true,
          supports_streaming: true,
          reports_usage: false,
        },
      }),
    }));

    const caps = getProviderCapabilities('custom-override');
    assert.deepEqual(caps, {
      supports_temperature: false,
      supports_max_tokens: true,
      supports_streaming: true,
      reports_usage: false,
    });
    assert.deepEqual(getModelContextWindow('custom-override', 'm1'), {
      contextWindow: 131072,
      windowSource: 'known',
    });
    assert.deepEqual(getModelContextWindow('custom-override', 'm2'), {
      contextWindow: 8192,
      windowSource: 'default',
    });
  });

  it('isParamSupported uses backend capabilities when known and legacy fallback when unknown', () => {
    const store = makeMemoryStorage();
    // Unknown -> legacy fallback
    assert.equal(isParamSupported('agy', 'temperature', store), false);
    assert.equal(isParamSupported('agy', 'max_tokens', store), false);
    assert.equal(isParamSupported('groq', 'temperature', store), true);
    assert.equal(isParamSupported('groq', 'max_tokens', store), true);

    // Known overrides legacy
    setProviderCapabilities('groq', {
      supports_temperature: false,
      supports_max_tokens: true,
      supports_streaming: true,
      reports_usage: true,
    });
    assert.equal(isParamSupported('groq', 'temperature', store), false);
    assert.equal(isParamSupported('groq', 'max_tokens', store), true);
  });

  it('does not write learned_unsupported when capabilities are known; still writes when unknown', () => {
    const store = makeMemoryStorage();
    setProviderCapabilities('known-prov', {
      supports_temperature: true,
      supports_max_tokens: true,
      supports_streaming: true,
      reports_usage: true,
    });

    assert.deepEqual(learnUnsupportedParams('known-prov', ['temperature'], store), []);
    assert.equal(store.getItem(LEARNED_UNSUPPORTED_KEY), null);

    learnUnsupportedParams('old-backend-prov', ['max_tokens'], store);
    assert.deepEqual(JSON.parse(store.getItem(LEARNED_UNSUPPORTED_KEY)), {
      'old-backend-prov': ['max_tokens'],
    });
  });

  it('buildParamFields never emits unsupported params under both capability sources', () => {
    const store = makeMemoryStorage();
    // Legacy fallback (unknown capabilities)
    assert.deepEqual(
      buildParamFields({ temperature: 0.4, max_tokens: 512 }, 'agy', store),
      {}
    );
    assert.deepEqual(
      buildParamFields({ temperature: 0.4, max_tokens: 512 }, 'groq', store),
      { temperature: 0.4, max_tokens: 512 }
    );

    // Backend capabilities
    setProviderCapabilities('my-prov', {
      supports_temperature: true,
      supports_max_tokens: false,
      supports_streaming: true,
      reports_usage: true,
    });
    assert.deepEqual(
      buildParamFields({ temperature: 0.3, max_tokens: 256 }, 'my-prov', store),
      { temperature: 0.3 }
    );
  });

  it('formatContextWindow and formatContextWindowDisplay follow 1024 convention and ~ prefix', () => {
    assert.equal(formatContextWindow(8192), '8K');
    assert.equal(formatContextWindow(32768), '32K');
    assert.equal(formatContextWindow(131072), '128K');
    assert.equal(formatContextWindow(1048576), '1M');
    assert.equal(formatContextWindow(1572864), '1.5M');
    assert.equal(formatContextWindow(4096), '4K');
    assert.equal(formatContextWindow(500), '500');
    assert.equal(formatContextWindow(null), '');

    const known = formatContextWindowDisplay(131072, 'known');
    assert.equal(known.label, '128K');
    assert.equal(known.isAssumed, false);
    assert.equal(known.tooltip, 'Context window: 131,072 tokens');

    const assumed = formatContextWindowDisplay(8192, 'default');
    assert.equal(assumed.label, '~8K');
    assert.equal(assumed.isAssumed, true);
    assert.equal(assumed.tooltip, 'Context window: 8,192 tokens (assumed — unknown model)');
  });

  it('suppresses duplicate ignored note when capabilities already mark param unsupported', () => {
    setProviderCapabilities('agy', {
      supports_temperature: false,
      supports_max_tokens: false,
      supports_streaming: true,
      reports_usage: false,
    });
    const notes = formatParamsNotes(
      { temperature: 0.4, max_tokens: 256, params_ignored: ['temperature', 'max_tokens'] },
      'agy'
    );
    assert.equal(notes.ignoredText, '');
  });

  it('adds usage hint only when reports_usage is false and usage exists', () => {
    setProviderCapabilities('gemini', {
      supports_temperature: true,
      supports_max_tokens: true,
      supports_streaming: true,
      reports_usage: false,
    });
    const tipWithUsage = formatUsageTooltip({
      provider: 'gemini',
      usage: { latency_ms: 820, prompt_tokens: 100, completion_tokens: 50, estimated: true },
    });
    assert.ok(tipWithUsage.includes("This provider doesn't report token usage."));

    const tipNoUsage = formatUsageTooltip({ provider: 'gemini', usage: null });
    assert.ok(!tipNoUsage.includes("doesn't report token usage"));

    setProviderCapabilities('groq', {
      supports_temperature: true,
      supports_max_tokens: true,
      supports_streaming: true,
      reports_usage: true,
    });
    const groqTip = formatUsageTooltip({
      provider: 'groq',
      usage: { latency_ms: 400, prompt_tokens: 100, completion_tokens: 50, estimated: false },
    });
    assert.ok(!groqTip.includes("doesn't report token usage"));
  });

  it('mock providers and models include capabilities and default window_source', () => {
    const list = getMockProvidersList();
    setProvidersListCapabilities(list);
    assert.equal(getProviderCapabilities('agy').supports_temperature, false);
    assert.equal(getProviderCapabilities('groq').supports_temperature, true);

    const agyModels = getMockProviderModelsResponse('agy');
    assert.equal(agyModels.models[0].context_window, 32768);
    assert.equal(agyModels.capabilities.supports_max_tokens, false);

    const groqModels = getMockProviderModelsResponse('groq');
    assert.equal(groqModels.models[0].context_window, 131072);
    assert.ok(groqModels.models.some((m) => m.window_source === 'default'));
  });
});
