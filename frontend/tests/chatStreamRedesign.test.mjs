import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  normalizeSseEvent,
  consumeSseStream,
  runMockStream,
  fetchProviderModelsMap,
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
