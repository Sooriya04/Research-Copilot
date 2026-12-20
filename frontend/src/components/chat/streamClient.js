/**
 * Normalized SSE stream adapter + provider model cache for Research Chat.
 * Handles both the current backend contract (delta, done) and the extended
 * contract (status, sources, delta, error, done), plus VITE_CHAT_MOCK=1.
 *
 * @typedef {'status' | 'sources' | 'delta' | 'error' | 'done'} StreamEventType
 * @typedef {{ stage?: string, message?: string }} StatusPayload
 * @typedef {{ citations?: Array<Object>, web_sources?: Array<Object>, mode_used?: string, router_reason?: string }} SourcesPayload
 * @typedef {{ content?: string }} DeltaPayload
 * @typedef {{ code?: string, message?: string, provider?: string, retryable?: boolean }} ErrorPayload
 * @typedef {{ status?: string, message_id?: string | number, usage?: Object, model?: string, provider?: string }} DonePayload
 */

const MODEL_CACHE_TTL_MS = 5 * 60 * 1000;
const modelCache = new Map();

export function isChatMockEnabled() {
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env?.VITE_CHAT_MOCK === '1') {
      return true;
    }
  } catch {
    // Ignore non-Vite environments (e.g. node --test)
  }
  if (typeof globalThis !== 'undefined' && globalThis.__RC_CHAT_MOCK__ === true) {
    return true;
  }
  return false;
}

/**
 * Normalize a single parsed SSE event + JSON payload into the canonical contract.
 * Unknown events are ignored (returns null); missing fields are tolerated.
 *
 * @param {string} rawEvent
 * @param {string} rawData
 * @returns {{ type: StreamEventType, payload: Object } | null}
 */
export function normalizeSseEvent(rawEvent, rawData) {
  const eventType = String(rawEvent || 'message').trim().toLowerCase();
  if (!rawData || rawData === '[DONE]') {
    if (eventType === 'done') {
      return { type: 'done', payload: { status: 'completed' } };
    }
    return null;
  }

  let parsed;
  try {
    parsed = JSON.parse(rawData);
  } catch {
    // Fallback if server ever emits raw text delta
    if (eventType === 'delta' || eventType === 'message') {
      return { type: 'delta', payload: { content: String(rawData) } };
    }
    return null;
  }

  if (!parsed || typeof parsed !== 'object') return null;

  if (eventType === 'status') {
    return {
      type: 'status',
      payload: {
        stage: typeof parsed.stage === 'string' ? parsed.stage : 'working',
        message: typeof parsed.message === 'string' ? parsed.message : '',
      },
    };
  }

  if (eventType === 'sources') {
    return {
      type: 'sources',
      payload: {
        citations: Array.isArray(parsed.citations) ? parsed.citations : [],
        web_sources: Array.isArray(parsed.web_sources) ? parsed.web_sources : [],
        mode_used: typeof parsed.mode_used === 'string' ? parsed.mode_used : '',
        router_reason: typeof parsed.router_reason === 'string' ? parsed.router_reason : '',
      },
    };
  }

  if (eventType === 'delta' || eventType === 'token' || eventType === 'message') {
    const content =
      typeof parsed.content === 'string'
        ? parsed.content
        : typeof parsed.delta === 'string'
        ? parsed.delta
        : typeof parsed.token === 'string'
        ? parsed.token
        : '';
    return { type: 'delta', payload: { content } };
  }

  if (eventType === 'error') {
    return {
      type: 'error',
      payload: {
        code: typeof parsed.code === 'string' ? parsed.code : 'provider_error',
        message: typeof parsed.message === 'string' ? parsed.message : 'Request failed.',
        provider: typeof parsed.provider === 'string' ? parsed.provider : '',
        retryable: parsed.retryable !== false,
      },
    };
  }

  if (eventType === 'done') {
    return {
      type: 'done',
      payload: {
        status: typeof parsed.status === 'string' ? parsed.status : 'completed',
        message_id: parsed.message_id ?? null,
        usage: parsed.usage && typeof parsed.usage === 'object' ? parsed.usage : null,
        model: typeof parsed.model === 'string' ? parsed.model : '',
        provider: typeof parsed.provider === 'string' ? parsed.provider : '',
      },
    };
  }

  return null;
}

/**
 * Parse an SSE byte stream and invoke onEvent for each normalized event.
 *
 * @param {ReadableStream<Uint8Array>} body
 * @param {(ev: { type: StreamEventType, payload: Object }) => void} onEvent
 * @param {AbortSignal} [signal]
 */
export async function consumeSseStream(body, onEvent, signal) {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const flushBlock = (block) => {
    const lines = block.split(/\r?\n/);
    let evName = 'message';
    const dataLines = [];
    for (const line of lines) {
      if (line.startsWith('event:')) {
        evName = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (dataLines.length === 0) return;
    const normalized = normalizeSseEvent(evName, dataLines.join('\n'));
    if (normalized) onEvent(normalized);
  };

  while (true) {
    if (signal?.aborted) {
      try {
        await reader.cancel();
      } catch {
        // ignore cancel errors
      }
      const err = new Error('Aborted');
      err.name = 'AbortError';
      throw err;
    }
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split(/\r?\n\r?\n/);
    buffer = parts.pop() || '';
    for (const part of parts) {
      if (part.trim()) flushBlock(part);
    }
  }

  if (buffer.trim()) {
    flushBlock(buffer);
  }
}

function waitMs(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      const err = new Error('Aborted');
      err.name = 'AbortError';
      reject(err);
      return;
    }
    const id = setTimeout(resolve, ms);
    if (signal) {
      signal.addEventListener(
        'abort',
        () => {
          clearTimeout(id);
          const err = new Error('Aborted');
          err.name = 'AbortError';
          reject(err);
        },
        { once: true }
      );
    }
  });
}

/**
 * Mock SSE stream emitter when VITE_CHAT_MOCK=1.
 * Emits status -> sources -> delta* -> done, or error if prompt triggers it.
 */
export async function runMockStream({ query = '', mode = 'auto', provider = 'agy', model = 'gemini-4-hydrogen-medium', signal, onEvent }) {
  const qLower = String(query).toLowerCase();

  onEvent({ type: 'status', payload: { stage: 'retrieving', message: 'Searching paper chunks…' } });
  await waitMs(220, signal);

  if (qLower.includes('mock error bad_key')) {
    onEvent({
      type: 'error',
      payload: { code: 'bad_key', message: `Invalid API key for ${provider}`, provider, retryable: false },
    });
    return;
  }

  if (qLower.includes('mock error rate_limited')) {
    onEvent({
      type: 'error',
      payload: { code: 'rate_limited', message: 'Provider rate limit reached', provider, retryable: true },
    });
    return;
  }

  if (mode !== 'paper') {
    onEvent({ type: 'status', payload: { stage: 'web', message: 'Searching recent literature…' } });
    await waitMs(220, signal);
  }

  onEvent({
    type: 'sources',
    payload: {
      mode_used: mode === 'auto' ? 'paper + web' : mode,
      router_reason: mode === 'auto' ? 'Auto selected paper + web' : '',
      citations: [
        {
          id: 'mock-c1',
          chunk_id: 'mock-c1',
          page: 4,
          section: 'Methods',
          excerpt: 'The proposed sparse attention block reduces memory complexity from quadratic to near-linear on long contexts.',
          paper_title: 'Mock Grounded Paper',
        },
      ],
      web_sources:
        mode === 'paper'
          ? []
          : [
              {
                title: 'Recent Follow-up Benchmarks (2025)',
                url: 'https://arxiv.org/abs/2501.00001',
                domain: 'arxiv.org',
              },
            ],
    },
  });

  const tokens = [
    'The paper introduces a **sparse attention mechanism** [p.4 · Methods] ',
    'that lowers memory overhead while preserving benchmark accuracy.\n\n',
    '### Key Formulation\n\n',
    '$$\\mathcal{L}_{total} = \\mathcal{L}_{CE} + \\lambda \\|\\mathbf{W}\\|_2^2$$\n\n',
    mode === 'paper'
      ? '- Grounded strictly in the selected paper [p.4].\n'
      : '- Follow-up benchmarks confirm these gains on longer sequences [Web: arxiv.org].\n',
  ];

  for (const chunk of tokens) {
    await waitMs(90, signal);
    onEvent({ type: 'delta', payload: { content: chunk } });
  }

  onEvent({
    type: 'done',
    payload: {
      status: 'completed',
      model,
      provider,
      usage: { duration_ms: 920 },
    },
  });
}

/**
 * Fetch available models for a provider with 5-minute in-memory cache.
 * Falls back to the single configured model from /api/v1/settings/providers on 404/error.
 *
 * @param {Array<{provider_id: string, model?: string, has_key?: boolean}>} providers
 * @param {typeof fetch} [fetchFn]
 * @returns {Promise<Record<string, string[]>>}
 */
export async function fetchProviderModelsMap(providers, fetchFn = fetch) {
  const result = {};
  const now = Date.now();

  await Promise.all(
    (providers || []).map(async (p) => {
      const pid = p.provider_id;
      const fallback = p.model ? [p.model] : [];
      if (!p.has_key) {
        result[pid] = fallback;
        return;
      }

      const cached = modelCache.get(pid);
      if (cached && now - cached.ts < MODEL_CACHE_TTL_MS) {
        result[pid] = cached.models;
        return;
      }

      try {
        const res = await fetchFn(`/api/v1/settings/providers/${encodeURIComponent(pid)}/models`);
        if (res.ok) {
          const data = await res.json();
          const list = Array.isArray(data?.models)
            ? data.models.map((m) => (typeof m === 'string' ? m : m?.id || m?.name)).filter(Boolean)
            : [];
          const finalModels = list.length > 0 ? list : fallback;
          modelCache.set(pid, { ts: now, models: finalModels });
          result[pid] = finalModels;
          return;
        }
      } catch {
        // Endpoint optional — fall back to single configured model
      }

      modelCache.set(pid, { ts: now, models: fallback });
      result[pid] = fallback;
    })
  );

  return result;
}
