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

import {
  buildParamFields,
  setProviderCapabilities,
  setProvidersListCapabilities,
  setModelContextWindow,
} from './genParams.js';
import {
  normalizePapersList,
  getPaperTintIndex,
  groupCitationsByPaper,
  resolveCitationTarget,
  togglePaperSelection,
  injectCitationChips,
} from './citationHelpers.js';

export {
  normalizePapersList,
  getPaperTintIndex,
  groupCitationsByPaper,
  resolveCitationTarget,
  togglePaperSelection,
  injectCitationChips,
};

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
export function normalizeChatUsage(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const lat = raw.latency_ms ?? raw.duration_ms;
  return {
    ...raw,
    ...(typeof lat === 'number' ? { latency_ms: lat } : {}),
  };
}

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
    const rawCits = Array.isArray(parsed.citations) ? parsed.citations : [];
    const normCits = rawCits.map((c) =>
      c && typeof c === 'object'
        ? { ...c, evidence_level: c.evidence_level || 'full_text' }
        : c
    );
    return {
      type: 'sources',
      payload: {
        citations: normCits,
        web_sources: Array.isArray(parsed.web_sources) ? parsed.web_sources : [],
        mode_used: typeof parsed.mode_used === 'string' ? parsed.mode_used : '',
        router_reason: typeof parsed.router_reason === 'string' ? parsed.router_reason : '',
        paper_ids: Array.isArray(parsed.paper_ids) ? parsed.paper_ids : [],
        papers: normalizePapersList(parsed.papers),
        skipped_papers: Array.isArray(parsed.skipped_papers) ? parsed.skipped_papers : [],
        paper_states: Array.isArray(parsed.paper_states) ? parsed.paper_states : [],
        ...(typeof parsed.retrieval_mode === 'string'
          ? { retrieval_mode: parsed.retrieval_mode }
          : {}),
        ...(typeof parsed.lexical_reason === 'string'
          ? { lexical_reason: parsed.lexical_reason }
          : {}),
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
        usage: normalizeChatUsage(parsed.usage),
        model: typeof parsed.model === 'string' ? parsed.model : '',
        provider: typeof parsed.provider === 'string' ? parsed.provider : '',
        context: parsed.context && typeof parsed.context === 'object' ? parsed.context : null,
        params: parsed.params && typeof parsed.params === 'object' ? parsed.params : null,
      },
    };
  }

  return null;
}

/**
 * Parse an SSE byte stream and yield normalized events.
 *
 * @param {ReadableStream<Uint8Array>} body
 * @param {AbortSignal} [signal]
 * @returns {AsyncGenerator<{ type: StreamEventType, payload: Object }, void, void>}
 */
export async function* iterateSseStream(body, signal, parseEvent = normalizeSseEvent) {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const parseBlock = (block) => {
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
    if (dataLines.length === 0) return null;
    return parseEvent(evName, dataLines.join('\n'));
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
      if (!part.trim()) continue;
      const normalized = parseBlock(part);
      if (normalized) yield normalized;
    }
  }

  if (buffer.trim()) {
    const normalized = parseBlock(buffer);
    if (normalized) yield normalized;
  }
}

/**
 * Parse an SSE byte stream and invoke onEvent for each normalized event.
 *
 * @param {ReadableStream<Uint8Array>} body
 * @param {(ev: { type: StreamEventType, payload: Object }) => void} onEvent
 * @param {AbortSignal} [signal]
 */
export async function consumeSseStream(body, onEvent, signal) {
  for await (const normalized of iterateSseStream(body, signal)) {
    onEvent(normalized);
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

let mockMsgSeq = 1000;

export class ChatApiError extends Error {
  constructor(code, message, status) {
    super(message);
    this.name = 'ChatApiError';
    this.code = code;
    this.status = status;
  }
}

export async function parsePreStreamError(res) {
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  const errObj = payload?.error || payload || {};
  const rawCode = typeof errObj.code === 'string' ? errObj.code : '';
  const rawMsg = typeof errObj.message === 'string' ? errObj.message : '';

  if (res.status === 413 || rawCode === 'context_too_large') {
    return new ChatApiError(
      'context_too_large',
      rawMsg || 'This conversation is too long for the selected model. Start a new chat or pick a model with a larger context.',
      res.status || 413
    );
  }
  if (res.status === 409 && rawCode === 'busy') {
    return new ChatApiError('busy', 'Another response is still generating in this chat', 409);
  }
  if (res.status === 409 && rawCode === 'invalid_request') {
    return new ChatApiError('nothing_to_regenerate', rawMsg || 'Nothing to regenerate', 409);
  }
  if (res.status === 404 && rawCode === 'paper_not_found') {
    return new ChatApiError(
      'paper_not_found',
      rawMsg || "This paper isn't in your library or workspace anymore. Add it again or pick another paper.",
      404
    );
  }
  if (res.status === 404) {
    return new ChatApiError('not_found', rawMsg || 'Not found', 404);
  }
  return new ChatApiError(
    rawCode || (res.status === 400 ? 'invalid_request' : 'provider_error'),
    rawMsg || `Request failed (${res.status})`,
    res.status
  );
}

/**
 * Mock SSE stream emitter when VITE_CHAT_MOCK=1.
 * Emits status -> sources -> delta* -> done, or error if prompt triggers it.
 */
export async function runMockStream({ query = '', mode = 'auto', provider = 'agy', model = 'gemini-4-hydrogen-medium', signal, onEvent }) {
  const qLower = String(query).toLowerCase();

  if (qLower.includes('mock lexical')) {
    onEvent({
      type: 'status',
      payload: { stage: 'retrieving_paper', message: 'Embeddings unavailable — using keyword search' },
    });
    await waitMs(80, signal);
    onEvent({
      type: 'sources',
      payload: {
        mode_used: 'paper',
        router_reason: 'mode: paper',
        retrieval_mode: 'lexical',
        lexical_reason: 'embedder_unavailable',
        paper_ids: ['mock-p1'],
        papers: [{ paper_id: 'mock-p1', paper_title: 'Indexed Paper One', paper_index: 1, chunks_used: 1 }],
        citations: [
          {
            chunk_id: 'mock-lex-1',
            paper_id: 'mock-p1',
            paper_title: 'Indexed Paper One',
            paper_index: 1,
            page: 2,
            section: 'Intro',
            score: 0.72,
            excerpt: 'Keyword-matched chunk.',
            evidence_level: 'full_text',
          },
        ],
        web_sources: [],
      },
    });
    await waitMs(80, signal);
    onEvent({
      type: 'delta',
      payload: { content: 'Based on keyword matching in the paper [p.2].' },
    });
    onEvent({
      type: 'done',
      payload: { status: 'completed', message_id: `mock-${Date.now()}`, provider, model },
    });
    return;
  }

  if (qLower.includes('mock notfound')) {
    onEvent({
      type: 'error',
      payload: {
        code: 'paper_not_found',
        message: "This paper isn't in your library or workspace anymore. Add it again or pick another paper.",
        provider,
        retryable: false,
      },
    });
    onEvent({ type: 'done', payload: { status: 'error' } });
    return;
  }

  if (qLower.includes('mock multi abstract')) {
    onEvent({ type: 'status', payload: { stage: 'retrieving_paper', message: '1 of 2 papers are abstract-only' } });
    await waitMs(120, signal);
    onEvent({
      type: 'sources',
      payload: {
        mode_used: 'paper',
        router_reason: 'mode: paper',
        paper_ids: ['mock-p1', 'mock-p2'],
        papers: [
          { paper_id: 'mock-p1', paper_title: 'Indexed Paper One', paper_index: 1, chunks_used: 1 },
          { paper_id: 'mock-p2', paper_title: 'EfficientQAT Abstract Only', paper_index: 2, chunks_used: 1 },
        ],
        skipped_papers: [{ paper_id: 'mock-p3', reason: 'Paper not found in library or workspace' }],
        paper_states: [
          { paper_id: 'mock-p1', state: 'full_text', title: 'Indexed Paper One' },
          { paper_id: 'mock-p2', state: 'abstract_only', title: 'EfficientQAT Abstract Only' },
          { paper_id: 'mock-p3', state: 'missing', title: '' },
        ],
        citations: [
          {
            chunk_id: 'mock-ft-1',
            paper_id: 'mock-p1',
            paper_title: 'Indexed Paper One',
            paper_index: 1,
            page: 3,
            section: 'Method',
            score: 0.92,
            excerpt: 'Full-text chunk from indexed paper one.',
            evidence_level: 'full_text',
          },
          {
            chunk_id: 'mock-abs-2',
            paper_id: 'mock-p2',
            paper_title: 'EfficientQAT Abstract Only',
            paper_index: 2,
            page: 1,
            section: 'Abstract',
            score: 1.0,
            excerpt: 'Abstract-only summary of EfficientQAT.',
            evidence_level: 'abstract_only',
          },
        ],
        web_sources: [],
      },
    });
    await waitMs(80, signal);
    onEvent({
      type: 'delta',
      payload: {
        content: 'Paper one details [P1 p.3 · Method]. EfficientQAT abstract summary [P2 p.1 · Abstract].',
      },
    });
    mockMsgSeq += 1;
    onEvent({
      type: 'done',
      payload: {
        status: 'completed',
        message_id: mockMsgSeq,
        model,
        provider,
        usage: { prompt_tokens: 180, completion_tokens: 24, total_tokens: 204, latency_ms: 710, first_token_ms: 120, estimated: true },
      },
    });
    return;
  }

  if (qLower.includes('mock abstract')) {
    onEvent({
      type: 'status',
      payload: { stage: 'retrieving_paper', message: "Full text isn't indexed yet — answering from the abstract" },
    });
    await waitMs(120, signal);
    onEvent({
      type: 'sources',
      payload: {
        mode_used: 'paper',
        router_reason: 'mode: paper',
        paper_ids: ['mock-abs-p1'],
        papers: [
          { paper_id: 'mock-abs-p1', paper_title: 'EfficientQAT', paper_index: 1, chunks_used: 1 },
        ],
        skipped_papers: [],
        paper_states: [
          { paper_id: 'mock-abs-p1', state: 'abstract_only', title: 'EfficientQAT' },
        ],
        citations: [
          {
            chunk_id: 'mock-abs-p1_abstract',
            paper_id: 'mock-abs-p1',
            paper_title: 'EfficientQAT',
            paper_index: 1,
            page: 1,
            section: 'Abstract',
            score: 1.0,
            excerpt: 'EfficientQAT introduces Block-AP and E2E-QP for low-bit quantization-aware training.',
            evidence_level: 'abstract_only',
          },
        ],
        web_sources: [],
      },
    });
    await waitMs(80, signal);
    onEvent({
      type: 'delta',
      payload: {
        content: 'From the abstract, EfficientQAT introduces Block-AP and E2E-QP [p.1 · Abstract].',
      },
    });
    mockMsgSeq += 1;
    onEvent({
      type: 'done',
      payload: {
        status: 'completed',
        message_id: mockMsgSeq,
        model,
        provider,
        usage: { prompt_tokens: 120, completion_tokens: 18, total_tokens: 138, latency_ms: 540, first_token_ms: 110, estimated: true },
      },
    });
    return;
  }

  if (qLower.includes('mock toolong')) {
    onEvent({
      type: 'error',
      payload: {
        code: 'context_too_large',
        message: 'This conversation is too long for the selected model. Start a new chat or pick a model with a larger context.',
        provider,
        retryable: false,
      },
    });
    onEvent({ type: 'done', payload: { status: 'error' } });
    return;
  }

  if (qLower.includes('mock trim')) {
    onEvent({
      type: 'status',
      payload: {
        stage: 'trimming',
        message: 'Trimmed 6 older messages and 1 source to fit the model\'s context',
      },
    });
    await waitMs(140, signal);
    onEvent({
      type: 'sources',
      payload: {
        mode_used: 'paper',
        router_reason: 'mode: paper',
        citations: [
          {
            id: 'mock-trim-1',
            chunk_id: 'mock-trim-1',
            page: 2,
            section: 'Results',
            excerpt: 'Trimmed mock citation.',
            paper_title: 'Mock Grounded Paper',
          },
        ],
        web_sources: [],
      },
    });
    await waitMs(100, signal);
    onEvent({ type: 'delta', payload: { content: 'Answer after trimming older context [p.2 · Results].' } });
    mockMsgSeq += 1;
    onEvent({
      type: 'done',
      payload: {
        status: 'completed',
        message_id: mockMsgSeq,
        model,
        provider,
        usage: { prompt_tokens: 410, completion_tokens: 18, total_tokens: 428, latency_ms: 840, first_token_ms: 140, estimated: true },
        context: { history_dropped: 6, sources_dropped: 1, window: 4096 },
        params: { temperature: 0.3, max_tokens: 512, params_ignored: [] },
      },
    });
    return;
  }

  if (qLower.includes('mock ignored')) {
    onEvent({ type: 'delta', payload: { content: 'Mock response where provider ignored custom params.' } });
    mockMsgSeq += 1;
    onEvent({
      type: 'done',
      payload: {
        status: 'completed',
        message_id: mockMsgSeq,
        model,
        provider,
        usage: { prompt_tokens: 40, completion_tokens: 10, total_tokens: 50, latency_ms: 620, first_token_ms: 110, estimated: true },
        params: { temperature: 0.4, max_tokens: 256, params_ignored: ['temperature', 'max_tokens'] },
      },
    });
    return;
  }

  if (qLower.includes('mock busy')) {
    throw new ChatApiError('busy', 'Another response is still generating in this chat', 409);
  }

  onEvent({ type: 'status', payload: { stage: 'retrieving', message: 'Searching paper chunks…' } });
  await waitMs(220, signal);

  if (qLower.includes('mock multi')) {
    onEvent({ type: 'status', payload: { stage: 'retrieving_paper', message: 'Searching 3 papers...' } });
    await waitMs(180, signal);
    onEvent({ type: 'status', payload: { stage: 'retrieving_paper', message: 'Skipped 1 paper (could not be read)' } });
    await waitMs(160, signal);

    onEvent({
      type: 'sources',
      payload: {
        mode_used: mode === 'paper' ? 'paper' : 'research',
        router_reason: mode === 'auto' ? 'Auto selected multi-paper + web' : '',
        paper_ids: ['mock-p1', 'mock-p2', 'mock-p3'],
        papers: [
          { index: 1, paper_id: 'mock-p1', title: 'Sparse Attention for Long Contexts' },
          { index: 2, paper_id: 'mock-p2', title: 'FlashAttention-3: Fast and Accurate' },
          { index: 3, paper_id: 'mock-p3', title: 'Ring Attention with Blockwise Transformers' },
        ],
        skipped_papers: [
          { paper_id: 'mock-p4', reason: 'Could not index or read paper' },
        ],
        citations: [
          {
            chunk_id: 'mock-m1',
            paper_id: 'mock-p1',
            paper_title: 'Sparse Attention for Long Contexts',
            paper_index: 1,
            page: 3,
            section: 'Architecture',
            score: 0.94,
            excerpt: 'Block-sparse attention lowers KV-cache memory by 4.2x on 64k sequences.',
          },
          {
            chunk_id: 'mock-m2',
            paper_id: 'mock-p2',
            paper_title: 'FlashAttention-3: Fast and Accurate',
            paper_index: 2,
            page: 5,
            section: 'Experiments',
            score: 0.91,
            excerpt: 'Asynchronous warp specialization achieves 740 TFLOPS on H100 GPUs.',
          },
          {
            chunk_id: 'mock-m3',
            paper_id: 'mock-p3',
            paper_title: 'Ring Attention with Blockwise Transformers',
            paper_index: 3,
            page: 2,
            section: 'Method',
            score: 0.87,
            excerpt: 'Ring communication overlaps key-value block transfers with attention computation.',
          },
        ],
        web_sources:
          mode === 'paper'
            ? []
            : [
                {
                  title: 'Long-Context Attention Survey (2025)',
                  url: 'https://arxiv.org/abs/2501.00002',
                  domain: 'arxiv.org',
                },
              ],
      },
    });

    const multiTokens = [
      'Across the three papers, **Sparse Attention** reduces KV memory [P1 p.3] ',
      'while **FlashAttention-3** maximizes GPU tensor-core throughput [P2 p.5 · Experiments].\n\n',
      'For distributed training across devices, **Ring Attention** overlaps communication with blockwise compute [P3 p.2]. ',
      mode === 'paper'
        ? 'All claims are grounded in the selected papers.\n'
        : 'Recent benchmarks also confirm these scaling trends [Web: arxiv.org].\n',
    ];
    for (const chunk of multiTokens) {
      await waitMs(80, signal);
      onEvent({ type: 'delta', payload: { content: chunk } });
    }
    mockMsgSeq += 1;
    onEvent({
      type: 'done',
      payload: {
        status: 'completed',
        message_id: mockMsgSeq,
        model,
        provider,
        usage: { prompt_tokens: 320, completion_tokens: 48, total_tokens: 368, latency_ms: 1120, first_token_ms: 180, estimated: true },
      },
    });
    return;
  }

  if (qLower.includes('mock noinfo')) {
    onEvent({
      type: 'sources',
      payload: {
        mode_used: mode === 'paper' ? 'paper' : 'paper',
        router_reason: 'paper-structure query',
        citations: [],
        web_sources: [],
      },
    });
    const guard = "I couldn't find enough information about this in the paper.";
    await waitMs(80, signal);
    onEvent({ type: 'delta', payload: { content: guard } });
    mockMsgSeq += 1;
    onEvent({
      type: 'done',
      payload: { status: 'completed', message_id: mockMsgSeq, model, provider },
    });
    return;
  }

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

  mockMsgSeq += 1;
  onEvent({
    type: 'done',
    payload: {
      status: 'completed',
      message_id: mockMsgSeq,
      model,
      provider,
      usage: { prompt_tokens: 210, completion_tokens: 42, total_tokens: 252, latency_ms: 920, first_token_ms: 160, estimated: true },
    },
  });
}

async function* _mockGenerator({ query = '', mode = 'auto', provider = 'agy', model = 'gemini-4-hydrogen-medium', signal }) {
  const queue = [];
  await runMockStream({
    query,
    mode,
    provider,
    model,
    signal,
    onEvent: (ev) => queue.push(ev),
  });
  for (const ev of queue) {
    yield ev;
  }
}

export function buildStreamRequestBody({
  threadId,
  messages,
  provider,
  model,
  mode = 'auto',
  primaryPaperId = null,
  paperIds = [],
  paperTitle = null,
  temperature = null,
  max_tokens = null,
} = {}) {
  const body = {
    thread_id: threadId || undefined,
    messages: messages || [],
    mode: mode || 'auto',
  };
  if (provider) body.provider = provider;
  if (model) body.model = model;
  if (paperTitle) body.paper_referenced = paperTitle;
  if (primaryPaperId) body.paper_id = primaryPaperId;
  if (Array.isArray(paperIds) && paperIds.length > 0) {
    body.paper_ids = paperIds;
  }
  Object.assign(body, buildParamFields({ temperature, max_tokens }));
  return body;
}

export async function* streamChatSend(body = {}, { signal, fetchFn = fetch } = {}) {
  const res = await fetchFn('/api/v1/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal,
    body: JSON.stringify(body || {}),
  });
  if (!res.ok) {
    throw await parsePreStreamError(res);
  }
  if (!res.body) {
    throw new ChatApiError('provider_error', 'Empty stream response body', res.status);
  }
  yield* iterateSseStream(res.body, signal);
}

export async function sendChatWithStreamFallback({
  streamBody,
  fallbackPayload,
  signal,
  fetchFn = fetch,
  onEvent,
}) {
  try {
    for await (const ev of streamChatSend(streamBody, { signal, fetchFn })) {
      if (onEvent) onEvent(ev);
    }
    return { transport: 'stream' };
  } catch (err) {
    if (err?.status !== 404 && err?.status !== 405) {
      throw err;
    }
    const res = await fetchFn('/api/v1/chat/message', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal,
      body: JSON.stringify(fallbackPayload),
    });
    if (!res.ok) {
      throw await parsePreStreamError(res);
    }
    return { transport: 'legacy', data: await res.json() };
  }
}

export function formatAutoModeTag(modeUsed, routerReason) {
  if (!modeUsed) return '';
  const scopeLabel = modeUsed === 'research' ? 'searched paper + web' : 'searched paper only';
  return routerReason ? `Auto → ${scopeLabel}: ${routerReason}` : `Auto → ${scopeLabel}`;
}

export async function* streamRegenerate(threadId, body = {}, { signal, fetchFn = fetch } = {}) {
  if (isChatMockEnabled()) {
    yield* _mockGenerator({
      query: body?.query || 'Regenerate mock response',
      mode: body?.mode || 'auto',
      provider: body?.provider || 'agy',
      model: body?.model || 'gemini-4-hydrogen-medium',
      signal,
    });
    return;
  }

  const res = await fetchFn(`/api/v1/chat/threads/${encodeURIComponent(threadId)}/regenerate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal,
    body: JSON.stringify(body || {}),
  });
  if (!res.ok) {
    throw await parsePreStreamError(res);
  }
  if (!res.body) {
    throw new ChatApiError('provider_error', 'Empty stream response body', res.status);
  }
  yield* iterateSseStream(res.body, signal);
}

export async function* streamEdit(messageId, body = {}, { signal, fetchFn = fetch } = {}) {
  if (isChatMockEnabled()) {
    yield* _mockGenerator({
      query: body?.content || 'Edited mock response',
      mode: body?.mode || 'auto',
      provider: body?.provider || 'agy',
      model: body?.model || 'gemini-4-hydrogen-medium',
      signal,
    });
    return;
  }

  const res = await fetchFn(`/api/v1/chat/messages/${encodeURIComponent(messageId)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    signal,
    body: JSON.stringify(body || {}),
  });
  if (!res.ok) {
    throw await parsePreStreamError(res);
  }
  if (!res.body) {
    throw new ChatApiError('provider_error', 'Empty stream response body', res.status);
  }
  yield* iterateSseStream(res.body, signal);
}

export function uiFeedbackToValue(uiVal) {
  if (uiVal === 'up' || uiVal === 1) return 1;
  if (uiVal === 'down' || uiVal === -1) return -1;
  return 0;
}

export function apiFeedbackToUi(val) {
  if (val === 1) return 'up';
  if (val === -1) return 'down';
  return null;
}

export async function sendFeedback(messageId, uiOrNumericValue, comment = null, fetchFn = fetch) {
  const value = uiFeedbackToValue(uiOrNumericValue);
  if (isChatMockEnabled()) {
    const fb = value === 0 ? null : value;
    return { id: messageId, feedback: apiFeedbackToUi(fb), rawFeedback: fb, comment: comment || null };
  }

  const res = await fetchFn(`/api/v1/chat/messages/${encodeURIComponent(messageId)}/feedback`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ value, comment: comment || undefined }),
  });
  if (!res.ok) {
    throw await parsePreStreamError(res);
  }
  const data = await res.json();
  return {
    id: data.id,
    feedback: apiFeedbackToUi(data.feedback),
    rawFeedback: data.feedback ?? null,
    comment: data.comment ?? null,
  };
}

export function getMockProvidersList() {
  return [
    {
      provider_id: 'agy',
      model: 'gemini-4-hydrogen-medium',
      has_key: true,
      capabilities: {
        supports_temperature: false,
        supports_max_tokens: false,
        supports_streaming: true,
        reports_usage: false,
      },
    },
    {
      provider_id: 'groq',
      model: 'llama-3.3-70b-versatile',
      has_key: true,
      capabilities: {
        supports_temperature: true,
        supports_max_tokens: true,
        supports_streaming: true,
        reports_usage: true,
      },
    },
  ];
}

export function getMockProviderModelsResponse(providerId) {
  const pid = String(providerId || '').toLowerCase();
  if (pid === 'agy') {
    return {
      provider: 'agy',
      models: [
        {
          id: 'gemini-4-hydrogen-medium',
          name: 'gemini-4-hydrogen-medium',
          is_default: true,
          context_window: 32768,
          window_source: 'known',
        },
      ],
      source: 'live',
      error: null,
      capabilities: {
        supports_temperature: false,
        supports_max_tokens: false,
        supports_streaming: true,
        reports_usage: false,
      },
    };
  }
  return {
    provider: pid || 'groq',
    models: [
      {
        id: 'llama-3.3-70b-versatile',
        name: 'llama-3.3-70b-versatile',
        is_default: true,
        context_window: 131072,
        window_source: 'known',
      },
      {
        id: 'experimental-custom-model',
        name: 'experimental-custom-model',
        is_default: false,
        context_window: 8192,
        window_source: 'default',
      },
    ],
    source: 'live',
    error: null,
    capabilities: {
      supports_temperature: true,
      supports_max_tokens: true,
      supports_streaming: true,
      reports_usage: true,
    },
  };
}

/**
 * Fetch available models for a provider with 5-minute in-memory cache.
 * Falls back to the single configured model from /api/v1/settings/providers on 404/error.
 * Stores backend capabilities (models response overrides list row) and per-model context windows.
 *
 * @param {Array<{provider_id: string, model?: string, has_key?: boolean, capabilities?: object}>} providers
 * @param {typeof fetch} [fetchFn]
 * @returns {Promise<Record<string, string[]>>}
 */
export async function fetchProviderModelsMap(providers, fetchFn = fetch) {
  const result = {};
  const now = Date.now();
  setProvidersListCapabilities(providers);

  await Promise.all(
    (providers || []).map(async (p) => {
      const pid = p.provider_id;
      const fallback = p.model ? [p.model] : [];
      if (!p.has_key) {
        result[pid] = fallback;
        return;
      }

      if (isChatMockEnabled()) {
        const mockData = getMockProviderModelsResponse(pid);
        if (mockData.capabilities) setProviderCapabilities(pid, mockData.capabilities);
        const list = mockData.models
          .map((m) => {
            setModelContextWindow(pid, m.id, m.context_window, m.window_source);
            return m.id;
          })
          .filter(Boolean);
        result[pid] = list.length > 0 ? list : fallback;
        return;
      }

      const cached = modelCache.get(pid);
      if (cached && now - cached.ts < MODEL_CACHE_TTL_MS) {
        if (cached.capabilities) setProviderCapabilities(pid, cached.capabilities);
        if (Array.isArray(cached.meta)) {
          for (const m of cached.meta) {
            setModelContextWindow(pid, m.id, m.context_window, m.window_source);
          }
        }
        result[pid] = cached.models;
        return;
      }

      try {
        const res = await fetchFn(`/api/v1/settings/providers/${encodeURIComponent(pid)}/models`);
        if (res.ok) {
          const data = await res.json();
          if (data?.capabilities) {
            setProviderCapabilities(pid, data.capabilities);
          }
          const rawModels = Array.isArray(data?.models) ? data.models : [];
          const meta = [];
          const list = rawModels
            .map((m) => {
              const id = typeof m === 'string' ? m : m?.id || m?.name;
              if (id && typeof m === 'object' && m.context_window != null) {
                setModelContextWindow(pid, id, m.context_window, m.window_source);
                meta.push({ id, context_window: m.context_window, window_source: m.window_source });
              }
              return id;
            })
            .filter(Boolean);
          const finalModels = list.length > 0 ? list : fallback;
          modelCache.set(pid, {
            ts: now,
            models: finalModels,
            capabilities: data?.capabilities || null,
            meta,
          });
          result[pid] = finalModels;
          return;
        }
      } catch {
        // Endpoint optional — fall back to single configured model
      }

      modelCache.set(pid, { ts: now, models: fallback, capabilities: null, meta: [] });
      result[pid] = fallback;
    })
  );

  return result;
}

const resolvePaperCache = new Map();

/**
 * Feature-detected call to GET /api/v1/papers/resolve with in-memory session cache.
 * Returns null on 404 or network failure.
 */
export async function resolvePaper(id, workspaceId = null, fetchFn = fetch) {
  const cleanId = String(id || '').trim();
  if (!cleanId) return null;
  const ws = String(workspaceId || '').trim();
  const key = `${cleanId}|${ws}`;
  if (resolvePaperCache.has(key)) {
    return resolvePaperCache.get(key);
  }
  const params = new URLSearchParams({ id: cleanId });
  if (ws && ws !== 'default') params.set('workspace_id', ws);
  try {
    const res = await fetchFn(`/api/v1/papers/resolve?${params.toString()}`);
    if (!res.ok) return null;
    const data = await res.json();
    resolvePaperCache.set(key, data);
    return data;
  } catch {
    return null;
  }
}

export function clearResolvePaperCache() {
  resolvePaperCache.clear();
}
