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
    payload: { status: 'completed', message_id: null, usage: null, model: '', provider: '' },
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
  assert.match(md, /HTML_CODE_/);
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
