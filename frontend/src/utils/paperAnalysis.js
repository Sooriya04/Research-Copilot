/**
 * Pure data layer, SSE reducer, sequential runner, markdown exporter, and mock mode
 * for Paper Analysis (8-field per-paper extraction matrix).
 */

export const MAX_ANALYSIS_PAPERS = 10;

export const ANALYSIS_FIELDS = [
  { key: 'objective', title: 'Research Objective', number: 1 },
  { key: 'methodology', title: 'Proposed Methodology', number: 2 },
  { key: 'algorithms', title: 'Algorithms & Models', number: 3 },
  { key: 'novelty', title: 'Novelty & Contributions', number: 4 },
  { key: 'experiments', title: 'Experimental Design', number: 5 },
  { key: 'metrics', title: 'Performance Metrics', number: 6 },
  { key: 'results', title: 'Results & Findings', number: 7 },
  { key: 'limitations', title: 'Limitations & Future Scope', number: 8 },
];

export const ANALYSIS_FIELD_KEYS = ANALYSIS_FIELDS.map((f) => f.key);

export function isAnalysisMockEnabled() {
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env?.VITE_CHAT_MOCK === '1') {
      return true;
    }
  } catch {
    // Non-Vite runtime
  }
  return typeof globalThis !== 'undefined' && globalThis.__RC_CHAT_MOCK__ === true;
}

export function getStoredChatProviderSelection(storage) {
  try {
    const store = storage || (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!store) return { provider: '', model: '' };
    return {
      provider: (store.getItem('rc_chat_provider') || '').trim(),
      model: (store.getItem('rc_chat_model') || '').trim(),
    };
  } catch {
    return { provider: '', model: '' };
  }
}

export function capAnalysisPapers(papers, max = MAX_ANALYSIS_PAPERS) {
  const list = Array.isArray(papers) ? papers : [];
  return {
    visible: list.slice(0, max),
    overflowCount: Math.max(0, list.length - max),
  };
}

export function getAdjacentFieldKey(currentKey, direction) {
  const idx = ANALYSIS_FIELD_KEYS.indexOf(currentKey);
  if (idx === -1) return null;
  const nextIdx = idx + (direction < 0 ? -1 : 1);
  if (nextIdx < 0 || nextIdx >= ANALYSIS_FIELD_KEYS.length) return null;
  return ANALYSIS_FIELD_KEYS[nextIdx];
}

export function normalizeFieldCell(raw) {
  if (!raw || typeof raw !== 'object') return null;
  return {
    status: raw.status === 'failed' ? 'failed' : raw.status === 'pending' ? 'pending' : 'done',
    summary: typeof raw.summary === 'string' ? raw.summary : '',
    detail: typeof raw.detail === 'string' ? raw.detail : '',
    citations: Array.isArray(raw.citations) ? raw.citations : [],
    errorCode: raw.error_code || raw.errorCode || null,
    errorMessage: raw.error_message || raw.errorMessage || '',
    evidenceLevel: raw.evidence_level || raw.evidenceLevel || 'full_text',
    provider: raw.provider || '',
    model: raw.model || '',
  };
}

export function normalizeAnalysisResult(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const fieldsIn = src.fields && typeof src.fields === 'object' ? src.fields : {};
  const fields = {};
  for (const key of ANALYSIS_FIELD_KEYS) {
    fields[key] = normalizeFieldCell(fieldsIn[key]);
  }
  return {
    paperId: String(src.paper_id || src.paperId || ''),
    canonicalId: String(src.canonical_id || src.canonicalId || src.paper_id || ''),
    title: src.title || null,
    evidenceLevel: src.evidence_level || src.evidenceLevel || null,
    stale: Boolean(src.stale),
    fields,
  };
}

export function getCellViewModel(cell, isPending = false) {
  if (isPending || cell?.status === 'pending') {
    return { kind: 'pending', text: 'Analyzing…' };
  }
  if (!cell) {
    return { kind: 'empty', text: '—' };
  }
  if (cell.status === 'failed') {
    return {
      kind: 'failed',
      text: cell.errorMessage || cell.errorCode || 'Failed',
      errorCode: cell.errorCode || 'provider_error',
    };
  }
  return {
    kind: 'done',
    text: cell.summary || 'Not stated in the paper.',
  };
}

export function mapAnalysisHttpError(status, body) {
  const code = body?.error?.code || body?.code || '';
  const message = body?.error?.message || body?.message || '';
  if (status === 409 || code === 'busy') {
    return { code: 'busy', message: 'Analysis already running for this paper', retryable: false, fatal: false };
  }
  if (status === 404 || code === 'paper_not_found') {
    return {
      code: 'paper_not_found',
      message: message || 'This paper could not be found.',
      retryable: false,
      fatal: false,
    };
  }
  if (code === 'bad_key' || status === 401 || status === 403) {
    return {
      code: 'bad_key',
      message: message || 'Invalid or missing API key for the selected provider.',
      retryable: false,
      fatal: true,
    };
  }
  return {
    code: code || 'provider_error',
    message: message || 'Analysis failed.',
    retryable: true,
    fatal: code === 'provider_unavailable',
  };
}

export function shouldShowStaleNudge(row, ingestState) {
  if (!row) return false;
  if (row.stale) return true;
  if (ingestState === 'ready' && row.evidenceLevel && row.evidenceLevel !== 'full_text') {
    return true;
  }
  return false;
}

export function applyAnalysisSseEvent(rowState, eventName, payload) {
  const base = rowState
    ? { ...rowState, fields: { ...(rowState.fields || {}) } }
    : { paperId: '', canonicalId: '', title: null, evidenceLevel: null, stale: false, fields: {} };

  if (eventName === 'field' && payload?.key && ANALYSIS_FIELD_KEYS.includes(payload.key)) {
    base.fields[payload.key] = normalizeFieldCell(payload);
    if (payload.evidence_level) base.evidenceLevel = payload.evidence_level;
    return base;
  }
  if (eventName === 'done' && payload) {
    if (payload.evidence_level) base.evidenceLevel = payload.evidence_level;
    if (payload.status === 'completed') base.stale = false;
    return base;
  }
  return base;
}

export async function fetchPapersAnalysis(ids, { workspaceId = null, fetchFn = fetch } = {}) {
  const cleanIds = (ids || []).map((x) => String(x || '').trim()).filter(Boolean);
  if (cleanIds.length === 0) return { available: true, results: [] };

  if (isAnalysisMockEnabled()) {
    return { available: true, results: buildMockAnalysisResults(cleanIds) };
  }

  const params = new URLSearchParams({ ids: cleanIds.slice(0, 20).join(',') });
  if (workspaceId) params.set('workspace_id', workspaceId);
  try {
    const res = await fetchFn(`/api/v1/papers/analysis?${params.toString()}`);
    if (res.status === 404 || res.status === 405) {
      return { available: false, results: [] };
    }
    if (!res.ok) {
      return { available: true, results: [] };
    }
    const data = await res.json();
    const results = Array.isArray(data?.results)
      ? data.results.map(normalizeAnalysisResult)
      : [];
    return { available: true, results };
  } catch {
    return { available: false, results: [] };
  }
}

export async function deletePaperAnalysis(paperId, { workspaceId = null, fetchFn = fetch } = {}) {
  if (isAnalysisMockEnabled()) return { ok: true, deleted: 8 };
  const params = workspaceId ? `?workspace_id=${encodeURIComponent(workspaceId)}` : '';
  try {
    const res = await fetchFn(
      `/api/v1/papers/${encodeURIComponent(paperId)}/analysis${params}`,
      { method: 'DELETE' }
    );
    if (!res.ok) return { ok: false, deleted: 0 };
    const data = await res.json();
    return { ok: true, deleted: Number(data?.deleted) || 0 };
  } catch {
    return { ok: false, deleted: 0 };
  }
}

export async function consumeAnalysisSseStream(
  paperId,
  body,
  { signal, onEvent, fetchFn = fetch } = {}
) {
  if (isAnalysisMockEnabled()) {
    return runMockAnalysisStream(paperId, body, { signal, onEvent });
  }

  let res;
  try {
    res = await fetchFn(`/api/v1/papers/${encodeURIComponent(paperId)}/analysis`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      signal,
    });
  } catch (err) {
    if (err?.name === 'AbortError') return { aborted: true, error: null };
    return { aborted: false, error: mapAnalysisHttpError(0, { message: 'Network error' }) };
  }

  if (!res.ok) {
    let errBody = {};
    try {
      errBody = await res.json();
    } catch {
      errBody = {};
    }
    return { aborted: false, error: mapAnalysisHttpError(res.status, errBody) };
  }

  const reader = res.body?.getReader?.();
  if (!reader) return { aborted: false, error: null };

  const decoder = new TextDecoder();
  let buffer = '';
  let curEvent = 'message';
  let curData = [];
  let fatalError = null;

  const flush = () => {
    if (curData.length === 0) return;
    const raw = curData.join('\n').trim();
    curData = [];
    const ev = curEvent;
    curEvent = 'message';
    if (!raw) return;
    try {
      const parsed = JSON.parse(raw);
      if (ev === 'error') {
        fatalError = mapAnalysisHttpError(0, parsed);
      }
      onEvent?.(ev, parsed);
    } catch {
      // Ignore malformed SSE frame
    }
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() || '';
      for (const line of lines) {
        if (line.startsWith('event:')) {
          curEvent = line.slice(6).trim();
        } else if (line.startsWith('data:')) {
          curData.push(line.slice(5).trim());
        } else if (line.trim() === '') {
          flush();
        }
      }
    }
    flush();
  } catch (err) {
    if (err?.name === 'AbortError') return { aborted: true, error: null };
    return { aborted: false, error: mapAnalysisHttpError(0, { message: 'Stream interrupted' }) };
  }

  return { aborted: false, error: fatalError };
}

export async function runSequentialAnalysis(
  paperIds,
  { signal, runOne, onPaperStart, onPaperEnd } = {}
) {
  for (const pid of paperIds || []) {
    if (signal?.aborted) return { stopped: true, fatalError: null };
    onPaperStart?.(pid);
    const res = await runOne(pid, { signal });
    onPaperEnd?.(pid, res);
    if (res?.aborted || signal?.aborted) {
      return { stopped: true, fatalError: null };
    }
    if (res?.error?.fatal) {
      return { stopped: true, fatalError: res.error };
    }
  }
  return { stopped: false, fatalError: null };
}

function escapeMdCell(text) {
  return String(text || '')
    .replace(/\|/g, '\\|')
    .replace(/\r?\n+/g, ' ')
    .trim();
}

export function exportAnalysisToMarkdown(papers, analysisByPaperId) {
  const rows = Array.isArray(papers) ? papers : [];
  const header = ['Research Paper', ...ANALYSIS_FIELDS.map((f) => `${f.number}. ${f.title}`)];
  const sep = header.map(() => '---');
  const lines = [
    `| ${header.join(' | ')} |`,
    `| ${sep.join(' | ')} |`,
  ];

  for (const p of rows) {
    const pid = p.id || p.paperId || p.paper_id;
    const entry = analysisByPaperId?.[pid];
    const cells = [escapeMdCell(p.title || pid)];
    for (const f of ANALYSIS_FIELDS) {
      const cell = entry?.fields?.[f.key];
      cells.push(cell?.status === 'done' ? escapeMdCell(cell.summary) : '—');
    }
    lines.push(`| ${cells.join(' | ')} |`);
  }

  for (const p of rows) {
    const pid = p.id || p.paperId || p.paper_id;
    const entry = analysisByPaperId?.[pid];
    lines.push('', `## ${p.title || pid}`);
    for (const f of ANALYSIS_FIELDS) {
      const cell = entry?.fields?.[f.key];
      lines.push('', `### ${f.number}. ${f.title}`);
      if (cell?.status === 'done' && cell.detail) {
        lines.push(cell.detail);
      } else if (cell?.status === 'failed') {
        lines.push(`_Failed: ${cell.errorMessage || cell.errorCode || 'error'}_`);
      } else {
        lines.push('_Not analyzed yet._');
      }
    }
  }

  return lines.join('\n');
}

// ---------- Mock mode (VITE_CHAT_MOCK=1) ----------

export function buildMockAnalysisResults(ids) {
  return ids.map((id, idx) => {
    const isAbstract = idx === 0;
    const isStale = idx === 1;
    const fields = {};
    for (const f of ANALYSIS_FIELDS) {
      if (idx === 0 && f.key === 'limitations') {
        fields[f.key] = normalizeFieldCell({
          status: 'failed',
          error_code: 'rate_limited',
          error_message: 'Rate limit exceeded (mock)',
          evidence_level: 'abstract_only',
        });
      } else {
        fields[f.key] = normalizeFieldCell({
          status: 'done',
          summary: `Mock ${f.title.toLowerCase()} summary for ${id}.`,
          detail: `- Key point for **${f.title}** [${isAbstract ? 'p.1 · Abstract' : 'p.2 · Method'}].`,
          citations: [{ page: isAbstract ? 1 : 2, section: isAbstract ? 'Abstract' : 'Method', excerpt: 'Mock excerpt.' }],
          evidence_level: isAbstract ? 'abstract_only' : 'full_text',
          provider: 'groq',
          model: 'llama-3.3-70b-versatile',
        });
      }
    }
    return normalizeAnalysisResult({
      paper_id: id,
      canonical_id: id,
      title: `Mock Paper ${idx + 1}`,
      evidence_level: isAbstract ? 'abstract_only' : 'full_text',
      stale: isStale,
      fields,
    });
  });
}

async function runMockAnalysisStream(paperId, body, { signal, onEvent, delayMs = 600 } = {}) {
  const fields = Array.isArray(body?.fields) && body.fields.length > 0 ? body.fields : ANALYSIS_FIELD_KEYS;
  onEvent?.('status', { stage: 'reading', message: 'Reading paper' });
  let doneCount = 0;
  for (const fk of fields) {
    if (signal?.aborted) return { aborted: true, error: null };
    await new Promise((r) => setTimeout(r, delayMs));
    if (signal?.aborted) return { aborted: true, error: null };
    doneCount += 1;
    onEvent?.('status', { stage: 'analyzing', message: `Analyzing ${doneCount}/${fields.length}: ${fk}` });
    onEvent?.('field', {
      key: fk,
      status: 'done',
      summary: `Extracted ${fk} summary for ${paperId}.`,
      detail: `- Mock extracted detail for **${fk}** [p.1 · Abstract].`,
      citations: [{ page: 1, section: 'Abstract', excerpt: 'Mock excerpt.' }],
      evidence_level: 'full_text',
    });
  }
  onEvent?.('done', {
    status: 'completed',
    fields_done: doneCount,
    fields_failed: 0,
    evidence_level: 'full_text',
    provider: body?.provider || 'groq',
    model: body?.model || 'llama-3.3-70b-versatile',
  });
  return { aborted: false, error: null };
}

const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function trapDrawerTabFocus(
  container,
  event,
  activeElement = typeof document !== 'undefined' ? document.activeElement : null
) {
  if (!container || !event || event.key !== 'Tab') return false;
  const nodes = Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    (el) => !el.disabled && el.getAttribute?.('aria-hidden') !== 'true'
  );
  if (nodes.length === 0) {
    event.preventDefault?.();
    return true;
  }
  const first = nodes[0];
  const last = nodes[nodes.length - 1];
  const inside =
    typeof container.contains === 'function'
      ? container.contains(activeElement)
      : nodes.includes(activeElement);

  if (event.shiftKey) {
    if (!inside || activeElement === first) {
      event.preventDefault?.();
      last.focus?.();
      return true;
    }
    return false;
  }

  if (!inside || activeElement === last) {
    event.preventDefault?.();
    first.focus?.();
    return true;
  }
  return false;
}
