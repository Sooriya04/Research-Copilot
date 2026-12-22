import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  normalizeSseEvent,
  consumeSseStream,
  runMockStream,
  fetchProviderModelsMap,
  streamRegenerate,
  streamEdit,
  sendFeedback,
  uiFeedbackToValue,
  apiFeedbackToUi,
  parsePreStreamError,
  buildStreamRequestBody,
  sendChatWithStreamFallback,
  formatAutoModeTag,
} from '../src/components/chat/streamClient.js';

const chatDir = path.resolve(process.cwd(), 'src/components/chat');
const chatViewPath = path.resolve(process.cwd(), 'src/views/ChatView.jsx');
const mdPath = path.resolve(process.cwd(), 'src/components/common/MarkdownRenderer.jsx');

test('normalizeSseEvent handles current backend (delta, done), extended events, and ignores unknown', () => {
  assert.deepEqual(normalizeSseEvent('delta', JSON.stringify({ content: 'Hi' })), {
    type: 'delta',
    payload: { content: 'Hi' },
  });
  assert.deepEqual(normalizeSseEvent('done', JSON.stringify({ status: 'completed' })), {
    type: 'done',
    payload: { status: 'completed', message_id: null, usage: null, model: '', provider: '', context: null, params: null },
  });
  assert.deepEqual(
    normalizeSseEvent('status', JSON.stringify({ stage: 'retrieving', message: 'Searching paper...' })),
    { type: 'status', payload: { stage: 'retrieving', message: 'Searching paper...' } }
  );
  assert.equal(normalizeSseEvent('unknown_event', '{"foo":1}'), null);
});

test('consumeSseStream parses chunked SSE stream cleanly', async () => {
  const encoder = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode('event: status\ndata: {"stage":"web","message":"Searching"}\n\n'));
      controller.enqueue(encoder.encode('event: delta\ndata: {"content":"Hello "}\n\nevent: delta\ndata: {"content":"world"}\n\n'));
      controller.enqueue(encoder.encode('event: done\ndata: {"status":"completed"}\n\n'));
      controller.close();
    },
  });

  const events = [];
  await consumeSseStream(stream, (ev) => events.push(ev));
  assert.deepEqual(
    events.map((e) => e.type),
    ['status', 'delta', 'delta', 'done']
  );
  assert.equal(events[1].payload.content + events[2].payload.content, 'Hello world');
});

test('runMockStream emits status -> sources -> delta* -> done and error cases', async () => {
  const events = [];
  await runMockStream({
    query: 'Summarize',
    mode: 'auto',
    onEvent: (ev) => events.push(ev),
  });
  assert.equal(events[0].type, 'status');
  assert.ok(events.some((e) => e.type === 'sources'));
  assert.ok(events.some((e) => e.type === 'delta'));
  assert.equal(events[events.length - 1].type, 'done');

  const errEvents = [];
  await runMockStream({
    query: 'mock error bad_key',
    provider: 'openai',
    onEvent: (ev) => errEvents.push(ev),
  });
  const errEv = errEvents.find((e) => e.type === 'error');
  assert.equal(errEv?.payload?.code, 'bad_key');
  assert.equal(errEv?.payload?.provider, 'openai');
});

test('fetchProviderModelsMap falls back to configured model on 404 and caches results', async () => {
  let calls = 0;
  const mockFetch = async () => {
    calls += 1;
    return { ok: false, status: 404 };
  };
  const providers = [
    { provider_id: 'test-prov-cache', model: 'm-1', has_key: true },
    { provider_id: 'test-prov-unconf', model: 'm-2', has_key: false },
  ];
  const first = await fetchProviderModelsMap(providers, mockFetch);
  assert.deepEqual(first['test-prov-cache'], ['m-1']);
  assert.deepEqual(first['test-prov-unconf'], ['m-2']);
  assert.equal(calls, 1);

  const second = await fetchProviderModelsMap(providers, mockFetch);
  assert.deepEqual(second['test-prov-cache'], ['m-1']);
  assert.equal(calls, 1);
});

test('Claude-style Chat UI components and citation shielding are wired', () => {
  const chatView = fs.readFileSync(chatViewPath, 'utf8');
  const composer = fs.readFileSync(path.join(chatDir, 'ChatComposer.jsx'), 'utf8');
  const header = fs.readFileSync(path.join(chatDir, 'ChatHeader.jsx'), 'utf8');
  const md = fs.readFileSync(mdPath, 'utf8');

  assert.equal(fs.existsSync(path.join(chatDir, 'SettingsPopover.jsx')), false);
  assert.match(chatView, /paper_ids:\s*paperIds/);
  assert.match(composer, /ModelPickerPopover/);
  assert.match(composer, /isComposing/);
  assert.doesNotMatch(header, /SettingsPopover/);
  const citHelpers = fs.readFileSync(path.join(chatDir, 'citationHelpers.js'), 'utf8');
  assert.match(md, /injectCitationChips/);
  assert.match(citHelpers, /HTML_CODE_/);
});

test('parsePreStreamError maps 404, 409 busy, and 409 invalid_request cleanly', async () => {
  const mkRes = (status, body) => ({
    status,
    ok: false,
    async json() {
      return body;
    },
  });

  const eBusy = await parsePreStreamError(mkRes(409, { error: { code: 'busy', message: 'Busy' } }));
  assert.equal(eBusy.code, 'busy');
  assert.equal(eBusy.status, 409);
  assert.match(eBusy.message, /Another response is still generating/);

  const eEmpty = await parsePreStreamError(mkRes(409, { error: { code: 'invalid_request', message: 'Nothing to regenerate' } }));
  assert.equal(eEmpty.code, 'nothing_to_regenerate');
  assert.equal(eEmpty.status, 409);

  const e404 = await parsePreStreamError(mkRes(404, { error: { code: 'not_found', message: 'Missing' } }));
  assert.equal(e404.code, 'not_found');
  assert.equal(e404.status, 404);
});

test('streamRegenerate and streamEdit yield normalized SSE events via mocked fetch', async () => {
  const encoder = new TextEncoder();
  const mkSseFetch = (expectedMethod, expectedUrlPart) => async (url, init) => {
    assert.equal(init.method, expectedMethod);
    assert.ok(url.includes(expectedUrlPart));
    return {
      ok: true,
      status: 200,
      body: new ReadableStream({
        start(c) {
          c.enqueue(encoder.encode('event: status\ndata: {"stage":"generating","message":"Working"}\n\n'));
          c.enqueue(encoder.encode('event: delta\ndata: {"content":"Updated"}\n\n'));
          c.enqueue(encoder.encode('event: done\ndata: {"status":"completed","message_id":77}\n\n'));
          c.close();
        },
      }),
    };
  };

  const regenEvents = [];
  for await (const ev of streamRegenerate('t-1', { mode: 'paper' }, { fetchFn: mkSseFetch('POST', '/threads/t-1/regenerate') })) {
    regenEvents.push(ev);
  }
  assert.deepEqual(regenEvents.map((e) => e.type), ['status', 'delta', 'done']);
  assert.equal(regenEvents[2].payload.message_id, 77);

  const editEvents = [];
  for await (const ev of streamEdit(42, { content: 'Edited' }, { fetchFn: mkSseFetch('PUT', '/messages/42') })) {
    editEvents.push(ev);
  }
  assert.deepEqual(editEvents.map((e) => e.type), ['status', 'delta', 'done']);
  assert.equal(editEvents[1].payload.content, 'Updated');
});

test('feedback mapping converts both directions and sendFeedback posts {value}', async () => {
  assert.equal(uiFeedbackToValue('up'), 1);
  assert.equal(uiFeedbackToValue('down'), -1);
  assert.equal(uiFeedbackToValue(null), 0);
  assert.equal(apiFeedbackToUi(1), 'up');
  assert.equal(apiFeedbackToUi(-1), 'down');
  assert.equal(apiFeedbackToUi(null), null);

  let sentBody = null;
  const res = await sendFeedback(12, 'up', 'Nice', async (url, init) => {
    assert.ok(url.endsWith('/api/v1/chat/messages/12/feedback'));
    assert.equal(init.method, 'POST');
    sentBody = JSON.parse(init.body);
    return {
      ok: true,
      status: 200,
      async json() {
        return { id: 12, feedback: 1, comment: 'Nice' };
      },
    };
  });
  assert.deepEqual(sentBody, { value: 1, comment: 'Nice' });
  assert.equal(res.feedback, 'up');
});

test('ChatView wires SSE regenerate, PUT edit, and server feedback without localStorage source of truth', () => {
  const chatView = fs.readFileSync(chatViewPath, 'utf8');
  assert.doesNotMatch(chatView, /regenRes\.json/);
  assert.doesNotMatch(chatView, /loadFeedbackMap/);
  assert.match(chatView, /streamRegenerate/);
  assert.match(chatView, /streamEdit/);
  assert.match(chatView, /sendFeedback/);
  assert.match(chatView, /reconcileThreadMessageIds/);
});

test('paper-scoped send hits /chat/stream with paper_id, paper_ids, mode and never /chat/message', async () => {
  const calls = [];
  const encoder = new TextEncoder();
  const streamBody = buildStreamRequestBody({
    threadId: 't-1',
    messages: [{ role: 'user', content: 'Summarize' }],
    provider: 'agy',
    model: 'gemini-4-hydrogen-medium',
    mode: 'paper',
    primaryPaperId: 'p-1',
    paperIds: ['p-1', 'p-2'],
    paperTitle: 'Paper One',
  });
  assert.equal(streamBody.paper_id, 'p-1');
  assert.deepEqual(streamBody.paper_ids, ['p-1', 'p-2']);
  assert.equal(streamBody.mode, 'paper');

  const events = [];
  const res = await sendChatWithStreamFallback({
    streamBody,
    fallbackPayload: {},
    onEvent: (ev) => events.push(ev),
    fetchFn: async (url, init) => {
      calls.push({ url, body: JSON.parse(init.body) });
      return {
        ok: true,
        status: 200,
        body: new ReadableStream({
          start(c) {
            c.enqueue(encoder.encode('event: status\ndata: {"stage":"routing","message":"Routing"}\n\n'));
            c.enqueue(encoder.encode('event: sources\ndata: {"citations":[{"chunk_id":"c1","page":2}],"web_sources":[],"mode_used":"paper","router_reason":"mode: paper"}\n\n'));
            c.enqueue(encoder.encode('event: delta\ndata: {"content":"Answer"}\n\n'));
            c.enqueue(encoder.encode('event: done\ndata: {"status":"completed","message_id":99}\n\n'));
            c.close();
          },
        }),
      };
    },
  });

  assert.equal(res.transport, 'stream');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/v1/chat/stream');
  assert.equal(calls[0].body.paper_id, 'p-1');
  const types = events.map((e) => e.type);
  assert.ok(types.indexOf('sources') < types.indexOf('delta'));
});

test('404/405 from /chat/stream triggers /chat/message fallback exactly once', async () => {
  for (const status of [404, 405]) {
    const urls = [];
    const out = await sendChatWithStreamFallback({
      streamBody: { messages: [{ role: 'user', content: 'Hi' }], mode: 'auto' },
      fallbackPayload: { messages: [{ role: 'user', content: 'Hi' }], paper_id: 'p-1', mode: 'auto' },
      fetchFn: async (url) => {
        urls.push(url);
        if (url === '/api/v1/chat/stream') {
          return { ok: false, status, async json() { return {}; } };
        }
        return { ok: true, status: 200, async json() { return { response: 'Legacy reply', citations: [] }; } };
      },
    });
    assert.deepEqual(urls, ['/api/v1/chat/stream', '/api/v1/chat/message']);
    assert.equal(out.transport, 'legacy');
    assert.equal(out.data.response, 'Legacy reply');
  }
});

test('formatAutoModeTag formats mode_used + router_reason and general body omits paper_id/paper_ids', () => {
  assert.equal(
    formatAutoModeTag('research', "matched external pattern 'latest'"),
    "Auto → searched paper + web: matched external pattern 'latest'"
  );
  assert.equal(
    formatAutoModeTag('paper', 'paper-structure query'),
    'Auto → searched paper only: paper-structure query'
  );

  const generalBody = buildStreamRequestBody({
    threadId: 't-2',
    messages: [{ role: 'user', content: 'General question' }],
    mode: 'auto',
    primaryPaperId: null,
    paperIds: [],
  });
  assert.equal('paper_id' in generalBody, false);
  assert.equal('paper_ids' in generalBody, false);
});

test('runMockStream handles mock noinfo case cleanly', async () => {
  const events = [];
  await runMockStream({
    query: 'mock noinfo',
    mode: 'paper',
    onEvent: (ev) => events.push(ev),
  });
  const srcEv = events.find((e) => e.type === 'sources');
  assert.deepEqual(srcEv?.payload?.citations, []);
  const deltaEv = events.find((e) => e.type === 'delta');
  assert.match(deltaEv?.payload?.content || '', /couldn't find enough information/i);
});

import {
  normalizePapersList,
  getPaperTintIndex,
  groupCitationsByPaper,
  resolveCitationTarget,
  togglePaperSelection,
  injectCitationChips,
} from '../src/components/chat/citationHelpers.js';

test('injectCitationChips parses multi-paper, single-paper, adjacent, shielded, and unknown chips', () => {
  const papers = [
    { index: 1, paper_id: 'p1', title: 'Alpha Attention' },
    { index: 2, paper_id: 'p2', title: 'Beta Transformers' },
  ];

  const html1 = injectCitationChips('<p>See [P2 p.4]</p>', { papers });
  assert.match(html1, /class="rc-inline-cite paper rc-cite-tint-2"/);
  assert.match(html1, />P2 · p\.4<\/button>/);

  const html2 = injectCitationChips('<p>See [P2 p.4 · Methods]</p>', { papers });
  assert.match(html2, /data-cite-section="Methods"/);
  assert.match(html2, /title="Beta Transformers · p\.4 · Methods"/);
  assert.match(html2, />P2 · p\.4<\/button>/);

  const htmlSingle = injectCitationChips('<p>Single [p.4]</p>', { papers });
  assert.match(htmlSingle, /class="rc-inline-cite paper" data-cite-type="paper" data-cite-page="4" data-cite-evidence="full_text">p\.4<\/button>/);

  const htmlAdj = injectCitationChips('<p>Compare [P1 p.3][P2 p.5]</p>', { papers });
  assert.match(htmlAdj, /data-cite-paper-idx="1"[^>]*data-cite-page="3"/);
  assert.match(htmlAdj, /data-cite-paper-idx="2"[^>]*data-cite-page="5"/);

  const htmlCode = injectCitationChips('<p><code>[P1 p.3]</code></p><pre><code>[P2 p.4]</code></pre>', { papers });
  assert.doesNotMatch(htmlCode, /rc-inline-cite/);

  const htmlUnknown = injectCitationChips('<p>Unknown [P9 p.2]</p>', { papers });
  assert.match(htmlUnknown, /<span class="rc-inline-cite paper untinted"/);
  assert.doesNotMatch(htmlUnknown, /<button/);

  const htmlLegacy = injectCitationChips('<p>Legacy [P2 p.4]</p>', { papers: [] });
  assert.match(htmlLegacy, /<span class="rc-inline-cite paper untinted"/);
});

test('normalizePapersList and normalizeSseEvent handle both naming variants, missing arrays, and legacy messages', () => {
  assert.deepEqual(
    normalizePapersList([{ index: 1, paper_id: 'p1', title: 'Paper One' }]),
    [{ paperId: 'p1', index: 1, title: 'Paper One' }]
  );
  assert.deepEqual(
    normalizePapersList([{ paper_index: 2, paperId: 'p2', paper_title: 'Paper Two' }]),
    [{ paperId: 'p2', index: 2, title: 'Paper Two' }]
  );
  assert.deepEqual(normalizePapersList(undefined), []);

  const ev = normalizeSseEvent('sources', JSON.stringify({
    citations: [{ chunk_id: 'c1', paper_id: 'p1', paper_index: 1, page: 3 }],
    paper_ids: ['p1', 'p2'],
    papers: [{ index: 1, paper_id: 'p1', title: 'One' }],
    skipped_papers: [{ paper_id: 'p2', reason: 'Unreadable' }],
  }));
  assert.equal(ev.payload.papers[0].paperId, 'p1');
  assert.equal(ev.payload.skipped_papers.length, 1);

  const legacyEv = normalizeSseEvent('sources', JSON.stringify({ citations: [{ page: 2 }] }));
  assert.deepEqual(legacyEv.payload.papers, []);
  assert.deepEqual(legacyEv.payload.paper_ids, []);
  assert.deepEqual(legacyEv.payload.skipped_papers, []);
});

test('getPaperTintIndex is stable and cycles safely beyond 5', () => {
  assert.equal(getPaperTintIndex(1), 1);
  assert.equal(getPaperTintIndex(5), 5);
  assert.equal(getPaperTintIndex(6), 1);
  assert.equal(getPaperTintIndex(7), 2);
  assert.equal(getPaperTintIndex(0), null);
});

test('groupCitationsByPaper groups citations by paper in paper order', () => {
  const papers = [
    { index: 1, paper_id: 'p1', title: 'First' },
    { index: 2, paper_id: 'p2', title: 'Second' },
  ];
  const cits = [
    { chunk_id: 'c2', paper_id: 'p2', paper_index: 2, page: 5 },
    { chunk_id: 'c1', paper_id: 'p1', paper_index: 1, page: 2 },
    { chunk_id: 'c3', paper_id: 'p1', paper_index: 1, page: 4 },
  ];
  const groups = groupCitationsByPaper(cits, papers);
  assert.equal(groups.length, 2);
  assert.equal(groups[0].paperId, 'p1');
  assert.equal(groups[0].items.length, 2);
  assert.equal(groups[1].paperId, 'p2');
  assert.equal(groups[1].items.length, 1);
});

test('togglePaperSelection enforces max 5 limit and ChatMessage hides Retry for invalid_request', () => {
  let sel = ['p1', 'p2', 'p3', 'p4', 'p5'];
  assert.deepEqual(togglePaperSelection(sel, 'p6', 5), sel);
  sel = togglePaperSelection(sel, 'p3', 5);
  assert.equal(sel.length, 4);
  sel = togglePaperSelection(sel, 'p6', 5);
  assert.equal(sel.length, 5);

  const chatMsgSrc = fs.readFileSync(path.join(chatDir, 'ChatMessage.jsx'), 'utf8');
  assert.match(chatMsgSrc, /errorInfo\.code !== 'invalid_request'/);
});

test('resolveCitationTarget maps clicked chip to paperId, page, and section', () => {
  const papers = [
    { index: 1, paper_id: 'p1', title: 'Alpha' },
    { index: 2, paper_id: 'p2', title: 'Beta' },
  ];
  const citations = [
    { chunk_id: 'c2', paper_id: 'p2', paper_index: 2, paper_title: 'Beta', page: 5, section: 'Experiments', excerpt: 'Result' },
  ];
  const target = resolveCitationTarget({ paperIndex: 2, paperId: 'p2', page: 5, section: 'Experiments' }, citations, papers);
  assert.equal(target.paperId, 'p2');
  assert.equal(target.page, 5);
  assert.equal(target.section, 'Experiments');
});

test('runMockStream handles mock multi case with 3 papers, 1 skipped, and P1..P3 citations', async () => {
  const events = [];
  await runMockStream({
    query: 'mock multi',
    mode: 'auto',
    onEvent: (ev) => events.push(ev),
  });
  const srcEv = events.find((e) => e.type === 'sources');
  assert.equal(srcEv.payload.papers.length, 3);
  assert.equal(srcEv.payload.skipped_papers.length, 1);
  const fullText = events.filter((e) => e.type === 'delta').map((e) => e.payload.content).join('');
  assert.match(fullText, /\[P1 p\.3\]/);
  assert.match(fullText, /\[P2 p\.5 · Experiments\]/);
  assert.match(fullText, /\[Web: arxiv\.org\]/);
});

import {
  buildParamFields,
  clampTemperature,
  clampMaxTokens,
  loadGenParams,
  saveGenParams,
  resetGenParams,
  getUnsupportedParams,
  learnUnsupportedParams,
} from '../src/components/chat/genParams.js';
import { updateRemoteChatThread } from '../src/utils/researchState.js';

function makeMemStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

test('genParams load/save/reset, buildParamFields, clamping, and learned unsupported params', () => {
  const storage = makeMemStorage();
  assert.deepEqual(loadGenParams('groq', 'llama-3.3-70b', storage), {
    temperature: null,
    max_tokens: null,
  });

  saveGenParams('groq', 'llama-3.3-70b', { temperature: 0.4, max_tokens: 1024 }, storage);
  assert.deepEqual(loadGenParams('groq', 'llama-3.3-70b', storage), {
    temperature: 0.4,
    max_tokens: 1024,
  });

  assert.deepEqual(buildParamFields({ temperature: null, max_tokens: 512 }), { max_tokens: 512 });
  assert.deepEqual(buildParamFields({ temperature: null, max_tokens: null }), {});

  assert.equal(clampTemperature(2.7), 2.0);
  assert.equal(clampTemperature(-1), 0.0);
  assert.deepEqual(clampMaxTokens(4), { value: 16, clamped: true });
  assert.deepEqual(clampMaxTokens(99999), { value: 32768, clamped: true });
  assert.deepEqual(clampMaxTokens(''), { value: null, clamped: false });

  resetGenParams('groq', 'llama-3.3-70b', storage);
  assert.deepEqual(loadGenParams('groq', 'llama-3.3-70b', storage), {
    temperature: null,
    max_tokens: null,
  });

  assert.deepEqual(getUnsupportedParams('agy', storage), ['temperature', 'max_tokens']);
  assert.deepEqual(getUnsupportedParams('antigravity', storage), ['temperature', 'max_tokens']);
  learnUnsupportedParams('custom-prov', ['temperature'], storage);
  assert.deepEqual(getUnsupportedParams('custom-prov', storage), ['temperature']);
});

test('streamClient handles gen params, done.context/params, 413 context_too_large, and thread system_prompt PATCH', async () => {
  const bodyDefault = buildStreamRequestBody({ threadId: 't1', messages: [{ role: 'user', content: 'hi' }] });
  assert.equal('temperature' in bodyDefault, false);
  assert.equal('max_tokens' in bodyDefault, false);

  const bodySet = buildStreamRequestBody({
    threadId: 't1',
    messages: [{ role: 'user', content: 'hi' }],
    temperature: 0.3,
    max_tokens: 500,
  });
  assert.equal(bodySet.temperature, 0.3);
  assert.equal(bodySet.max_tokens, 500);

  const doneEv = normalizeSseEvent('done', JSON.stringify({
    status: 'completed',
    context: { history_dropped: 4, sources_dropped: 1, window: 4096 },
    params: { temperature: 0.3, max_tokens: 500, params_ignored: ['temperature'] },
  }));
  assert.equal(doneEv.payload.context.history_dropped, 4);
  assert.deepEqual(doneEv.payload.params.params_ignored, ['temperature']);

  const err413 = await parsePreStreamError({
    status: 413,
    json: async () => ({ error: { code: 'context_too_large', message: 'Too long' } }),
  });
  assert.equal(err413.code, 'context_too_large');

  let patched = null;
  await updateRemoteChatThread(
    't-1',
    { system_prompt: 'Be concise.' },
    {
      fetchFn: async (url, init) => {
        patched = { url, body: JSON.parse(init.body) };
        return { ok: true, json: async () => ({ id: 't-1', system_prompt: 'Be concise.' }) };
      },
    }
  );
  assert.equal(patched.url, '/api/v1/chat/threads/t-1');
  assert.deepEqual(patched.body, { system_prompt: 'Be concise.' });

  const pickerSrc = fs.readFileSync(path.join(chatDir, 'ModelPickerPopover.jsx'), 'utf8');
  const msgSrc = fs.readFileSync(path.join(chatDir, 'ChatMessage.jsx'), 'utf8');
  const headerSrc = fs.readFileSync(path.join(chatDir, 'ChatHeader.jsx'), 'utf8');
  assert.match(pickerSrc, /Not supported by this provider/);
  assert.match(msgSrc, /context_too_large/);
  assert.match(msgSrc, /trimmingMessage/);
  assert.match(headerSrc, /Custom instructions/);
});

import {
  formatUsageLatency,
  formatUsageTooltip,
  formatCustomParamsTooltip,
  formatParamsNotes,
  getLengthGuardState,
  buildCreateThreadBody,
} from '../src/components/chat/genParams.js';

test('Task 8c: usage latency formatting, tooltip, params notes, length guard, and draft thread body', () => {
  assert.equal(formatUsageLatency(840), '840ms');
  assert.equal(formatUsageLatency(1420), '1.4s');
  assert.equal(formatUsageLatency(12400), '12s');
  assert.equal(formatUsageLatency(null), '');

  const tip = formatUsageTooltip({
    provider: 'groq',
    usage: {
      latency_ms: 1420,
      first_token_ms: 210,
      prompt_tokens: 100,
      completion_tokens: 25,
      estimated: true,
    },
    params: {
      temperature: 0.3,
      max_tokens: 512,
      max_tokens_clamped: true,
      params_ignored: ['temperature'],
    },
  });
  assert.match(tip, /Provider: groq/);
  assert.match(tip, /Total latency: 1\.4s/);
  assert.match(tip, /First token: 210ms/);
  assert.match(tip, /~100 in \/ ~25 out \(estimated\)/);
  assert.match(tip, /max tokens limited to 512 to fit context/);
  assert.match(tip, /provider ignored: temperature/);

  assert.equal(
    formatCustomParamsTooltip({ temperature: 0.3, max_tokens: 1024 }),
    'Custom settings: temperature 0.3, max tokens 1024'
  );
  assert.equal(formatCustomParamsTooltip({ temperature: null, max_tokens: null }), '');

  const notes = formatParamsNotes({
    temperature: 0.3,
    max_tokens: 1024,
    params_ignored: [],
  });
  assert.equal(notes.honoredText, 'temperature 0.3, max tokens 1024');

  const g1 = getLengthGuardState('a'.repeat(40000), 40000, 50000);
  assert.equal(g1.showCounter, false);
  const g2 = getLengthGuardState('a'.repeat(48200), 40000, 50000);
  assert.equal(g2.showCounter, true);
  assert.equal(g2.atLimit, false);
  assert.equal(g2.label, '48,200 / 50,000');
  const g3 = getLengthGuardState('a'.repeat(50001), 40000, 50000);
  assert.equal(g3.atLimit, true);
  assert.equal(g3.overLimit, true);

  const bEmpty = buildCreateThreadBody({ workspaceId: 'ws-1', draftSystemPrompt: '   ' });
  assert.equal('system_prompt' in bEmpty, false);
  const bDraft = buildCreateThreadBody({ workspaceId: 'ws-1', draftSystemPrompt: 'Focus on proofs' });
  assert.equal(bDraft.system_prompt, 'Focus on proofs');
});

test('Task 8c: mock modes (mock trim, mock toolong, mock ignored, mock PATCH) and UI wiring', async () => {
  const trimEvs = [];
  await runMockStream({ query: 'mock trim', onEvent: (ev) => trimEvs.push(ev) });
  assert.equal(trimEvs[0].type, 'status');
  assert.equal(trimEvs[0].payload.stage, 'trimming');
  assert.equal(trimEvs.at(-1).payload.usage.latency_ms, 840);

  const tooLongEvs = [];
  await runMockStream({ query: 'mock toolong', onEvent: (ev) => tooLongEvs.push(ev) });
  assert.equal(tooLongEvs[0].type, 'error');
  assert.equal(tooLongEvs[0].payload.code, 'context_too_large');

  const ignEvs = [];
  await runMockStream({ query: 'mock ignored', onEvent: (ev) => ignEvs.push(ev) });
  assert.deepEqual(ignEvs.at(-1).payload.params.params_ignored, ['temperature', 'max_tokens']);

  globalThis.__RC_CHAT_MOCK__ = true;
  try {
    const patched = await updateRemoteChatThread('t-mock', { system_prompt: 'Mock inst' });
    assert.equal(patched.system_prompt, 'Mock inst');
  } finally {
    delete globalThis.__RC_CHAT_MOCK__;
  }

  const msgSrc = fs.readFileSync(path.join(chatDir, 'ChatMessage.jsx'), 'utf8');
  const viewSrc = fs.readFileSync(chatViewPath, 'utf8');
  const sidebarSrc = fs.readFileSync(path.join(chatDir, 'ChatSidebar.jsx'), 'utf8');
  const headerSrc = fs.readFileSync(path.join(chatDir, 'ChatHeader.jsx'), 'utf8');
  assert.doesNotMatch(msgSrc, /duration_ms/);
  assert.doesNotMatch(viewSrc, /duration_ms/);
  assert.match(msgSrc, /Start new chat/);
  assert.match(msgSrc, /Change model/);
  assert.match(sidebarSrc, /Custom instructions/);
  assert.match(headerSrc, /Custom instructions on/);
});

import {
  formatPaperStatesNotice,
  removePaperFromScope,
  isDiscoveryPaperId,
} from '../src/components/chat/citationHelpers.js';
import { resolvePaper, clearResolvePaperCache } from '../src/components/chat/streamClient.js';

test('Task I1b: normalizePapersList handles all three variants and sources normalizer preserves paper_states/evidence_level', () => {
  assert.deepEqual(
    normalizePapersList([
      { index: 1, paper_id: 'p1', title: 'Alpha' },
      { paper_index: 2, paper_id: 'p2', paper_title: 'Beta', chunks_used: 3 },
      { paperIndex: 3, paperId: 'p3', paperTitle: 'Gamma' },
    ]),
    [
      { paperId: 'p1', index: 1, title: 'Alpha' },
      { paperId: 'p2', index: 2, title: 'Beta', chunksUsed: 3 },
      { paperId: 'p3', index: 3, title: 'Gamma' },
    ]
  );

  const srcEv = normalizeSseEvent('sources', JSON.stringify({
    citations: [
      { chunk_id: 'c1', page: 1, evidence_level: 'abstract_only' },
      { chunk_id: 'c2', page: 4 },
    ],
    paper_states: [{ paper_id: 'p1', state: 'abstract_only', title: 'Alpha' }],
  }));
  assert.equal(srcEv.payload.citations[0].evidence_level, 'abstract_only');
  assert.equal(srcEv.payload.citations[1].evidence_level, 'full_text');
  assert.equal(srcEv.payload.paper_states[0].state, 'abstract_only');

  const legacyEv = normalizeSseEvent('sources', JSON.stringify({ citations: [{ page: 2 }] }));
  assert.deepEqual(legacyEv.payload.paper_states, []);
  assert.equal(legacyEv.payload.citations[0].evidence_level, 'full_text');
});

test('Task I1b: notice text, abstract chip click routing, scope removal, paper_not_found, and resolvePaper', async () => {
  assert.equal(formatPaperStatesNotice([{ paper_id: 'p1', state: 'full_text', title: 'A' }]), null);
  assert.equal(
    formatPaperStatesNotice([{ paper_id: 'p1', state: 'abstract_only', title: 'Alpha' }]).text,
    "Answering from the abstract only (full text isn't indexed)"
  );
  assert.equal(
    formatPaperStatesNotice([{ paper_id: 'p1', state: 'title_only', title: 'Alpha' }]).text,
    'Only the title is available for this paper'
  );
  assert.equal(
    formatPaperStatesNotice([
      { paper_id: 'p1', state: 'full_text', title: 'A' },
      { paper_id: 'p2', state: 'abstract_only', title: 'B' },
      { paper_id: 'p3', state: 'abstract_only', title: 'C' },
      { paper_id: 'p4', state: 'missing', title: '' },
    ]).text,
    '2 of 3 papers: abstract only'
  );

  // Chip HTML marks abstract-only citations and routes click to drawer
  const htmlAbs = injectCitationChips('<p>See [P1 p.1 · Abstract]</p>', {
    papers: [{ index: 1, paper_id: 'p1', title: 'Alpha' }],
    citations: [{ paper_id: 'p1', paper_index: 1, page: 1, section: 'Abstract', evidence_level: 'abstract_only' }],
  });
  assert.match(htmlAbs, /abstract-only/);
  assert.match(htmlAbs, /\(from abstract\)/);
  assert.match(htmlAbs, /rc-cite-abs-tag/);

  const targetAbs = resolveCitationTarget(
    { paperIndex: 1, paperId: 'p1', page: 1, section: 'Abstract', evidenceLevel: 'abstract_only' },
    [{ paper_id: 'p1', paper_index: 1, page: 1, section: 'Abstract', excerpt: 'Abs', evidence_level: 'abstract_only' }],
    [{ index: 1, paper_id: 'p1', title: 'Alpha' }]
  );
  assert.equal(targetAbs.openIn, 'drawer');

  // Remove paper from scope (single and multi)
  assert.deepEqual(removePaperFromScope(['p1'], 'p1'), { nextPaperIds: [], nextScopeMode: 'single' });
  assert.deepEqual(removePaperFromScope(['p1', 'p2', 'p3'], 'p2'), { nextPaperIds: ['p1', 'p3'], nextScopeMode: 'selected' });
  assert.deepEqual(removePaperFromScope(['p1', 'p2'], 'p2'), { nextPaperIds: ['p1'], nextScopeMode: 'single' });

  // HTTP 404 paper_not_found mapping
  const err404 = await parsePreStreamError({
    status: 404,
    json: async () => ({ error: { code: 'paper_not_found', message: 'Missing paper' } }),
  });
  assert.equal(err404.code, 'paper_not_found');

  // resolvePaper returns null on 404 and network errors
  clearResolvePaperCache();
  assert.equal(await resolvePaper('https://openalex.org/W1', null, async () => ({ ok: false, status: 404 })), null);
  assert.equal(await resolvePaper('https://openalex.org/W2', null, async () => { throw new Error('offline'); }), null);
  assert.equal(isDiscoveryPaperId('https://openalex.org/W4412945475'), true);
  assert.equal(isDiscoveryPaperId('upload-abc'), false);

  // Mock modes
  const absEvs = [];
  await runMockStream({ query: 'mock abstract', onEvent: (ev) => absEvs.push(ev) });
  const absSrc = absEvs.find((e) => e.type === 'sources');
  assert.equal(absSrc.payload.paper_states[0].state, 'abstract_only');
  assert.equal(absSrc.payload.citations[0].evidence_level, 'abstract_only');

  const nfEvs = [];
  await runMockStream({ query: 'mock notfound', onEvent: (ev) => nfEvs.push(ev) });
  assert.equal(nfEvs[0].payload.code, 'paper_not_found');

  const maEvs = [];
  await runMockStream({ query: 'mock multi abstract', onEvent: (ev) => maEvs.push(ev) });
  const maSrc = maEvs.find((e) => e.type === 'sources');
  assert.equal(maSrc.payload.paper_states.length, 3);
  assert.equal(maSrc.payload.skipped_papers.length, 1);

  const msgSrc = fs.readFileSync(path.join(chatDir, 'ChatMessage.jsx'), 'utf8');
  assert.match(msgSrc, /Remove paper from scope/);
  assert.match(msgSrc, /Choose another paper/);
});
