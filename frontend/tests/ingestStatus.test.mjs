import test from 'node:test';
import assert from 'node:assert/strict';

import {
  INGEST_BACKOFF_AFTER_MS,
  INGEST_MAX_POLL_MS,
  INGEST_POLL_FAST_MS,
  INGEST_POLL_SLOW_MS,
  createEnsureIngestion,
  createIngestPoller,
  getIngestErrorMessage,
  getIngestStageLabel,
  getPaperBadgeViewModel,
  getScopeChipIngestSummary,
  isIngestApiAvailable,
  normalizeIngestItem,
  resetIngestApiAvailability,
  resolveEffectivePaperState,
} from '../src/components/chat/ingestStatus.js';
import { formatPaperStatesNotice } from '../src/components/chat/citationHelpers.js';

test('normalizeIngestItem tolerates missing fields and maps stage/error tables', () => {
  const empty = normalizeIngestItem(null, 'p1');
  assert.equal(empty.paperId, 'p1');
  assert.equal(empty.state, 'not_ingested');
  assert.equal(empty.progress, 0);

  const running = normalizeIngestItem({ paper_id: 'p2', state: 'running', stage: 'parsing', progress: 42 });
  assert.equal(running.stage, 'parsing');
  assert.equal(running.progress, 42);
  assert.equal(getIngestStageLabel('resolving'), 'Finding paper');
  assert.equal(getIngestStageLabel('fetching_pdf'), 'Downloading PDF');
  assert.equal(getIngestStageLabel('embedding'), 'Indexing');
  assert.equal(getIngestErrorMessage('paywalled'), 'This paper is behind a paywall');
  assert.equal(getIngestErrorMessage('no_text_extracted'), 'This PDF looks scanned (no text). Upload a text-based PDF');
  assert.equal(getIngestErrorMessage('cancelled'), 'Cancelled');
});

test('getPaperBadgeViewModel handles every state and ready overrides abstract fallback', () => {
  assert.equal(getPaperBadgeViewModel(null, { isSelected: false }).visible, false);
  const notRead = getPaperBadgeViewModel(null, { isSelected: true });
  assert.equal(notRead.label, 'Not read yet');
  assert.equal(notRead.showReadButton, true);

  const queued = getPaperBadgeViewModel(normalizeIngestItem({ paper_id: 'p1', state: 'queued' }));
  assert.equal(queued.showCancel, true);

  const running = getPaperBadgeViewModel(normalizeIngestItem({ paper_id: 'p1', state: 'running', stage: 'parsing', progress: 40 }));
  assert.equal(running.label, 'Reading… Parsing');
  assert.equal(running.showProgress, true);
  assert.equal(running.progress, 40);

  const readyLex = getPaperBadgeViewModel(
    normalizeIngestItem({ paper_id: 'p1', state: 'ready', embedding_state: 'lexical_only', graph_state: 'running', chunk_count: 10 }),
    { paperStateFallback: 'abstract_only' }
  );
  assert.equal(readyLex.kind, 'ready');
  assert.equal(readyLex.keywordTag, true);
  assert.match(readyLex.tooltip, /building graph…/);
  assert.equal(resolveEffectivePaperState('p1', { p1: readyLex.kind }, { p1: 'abstract_only' }), 'abstract_only');
  assert.equal(resolveEffectivePaperState('p1', { p1: { state: 'ready' } }, { p1: 'abstract_only' }), 'full_text');

  const abs = getPaperBadgeViewModel(normalizeIngestItem({ paper_id: 'p2', state: 'abstract_only' }));
  assert.equal(abs.label, 'Abstract only');
  assert.equal(abs.showUploadButton, true);

  const failed = getPaperBadgeViewModel(normalizeIngestItem({ paper_id: 'p3', state: 'failed', error_code: 'paywalled' }));
  assert.equal(failed.label, "Couldn't read paper");
  assert.equal(failed.showRetry, true);
  assert.equal(failed.tooltip, 'This paper is behind a paywall');

  const timedOut = getPaperBadgeViewModel({ paperId: 'p4', state: 'running', timedOut: true, progress: 50 });
  assert.equal(timedOut.label, 'Still working… check back');
});

test('createIngestPoller polls, backs off at 60s, pauses hidden, fires live transitions only, times out at 10m', async () => {
  resetIngestApiAvailability();
  let now = 0;
  let hidden = false;
  let nextTimer = null;
  let lastDelay = null;
  const transitions = [];
  let seq = 0;
  const responses = [
    [{ paper_id: 'p1', state: 'queued', progress: 0 }],
    [{ paper_id: 'p1', state: 'running', stage: 'parsing', progress: 40 }],
    [{ paper_id: 'p1', state: 'running', stage: 'embedding', progress: 70 }],
    [{ paper_id: 'p1', state: 'ready', progress: 100, embedding_state: 'full' }],
  ];
  const poller = createIngestPoller({
    fetchStatus: async () => ({ results: responses[Math.min(seq++, responses.length - 1)] }),
    setTimeoutFn: (fn, ms) => {
      nextTimer = fn;
      lastDelay = ms;
      return 1;
    },
    clearTimeoutFn: () => {
      nextTimer = null;
    },
    nowFn: () => now,
    isHiddenFn: () => hidden,
    onTransition: (id, from, to) => transitions.push([id, from, to]),
  });

  poller.setIds(['p1']);
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(transitions.length, 0); // initial restore never fires toast
  assert.equal(lastDelay, INGEST_POLL_FAST_MS);

  // Backoff after 60s
  now = INGEST_BACKOFF_AFTER_MS + 1;
  const fn1 = nextTimer;
  fn1();
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(transitions[0], ['p1', 'queued', 'running']);
  assert.equal(lastDelay, INGEST_POLL_SLOW_MS);

  // Pause when hidden
  hidden = true;
  poller.onVisibilityChange(true);
  assert.equal(nextTimer, null);
  hidden = false;
  poller.onVisibilityChange(false);
  await Promise.resolve();
  await Promise.resolve();

  // Timeout at 10m stops polling cleanly
  now = INGEST_MAX_POLL_MS + 1;
  let updates = [];
  const p2 = createIngestPoller({
    fetchStatus: async () => ({ results: [{ paper_id: 'p9', state: 'running', stage: 'parsing', progress: 40 }] }),
    setTimeoutFn: (fn) => { nextTimer = fn; return 2; },
    clearTimeoutFn: () => { nextTimer = null; },
    nowFn: () => now,
    isHiddenFn: () => false,
    onUpdate: (u) => { updates = u; },
  });
  p2.setIds(['p9']);
  await Promise.resolve();
  await Promise.resolve();
  // First poll sets pollingStartedAt = now; advance past MAX
  now += INGEST_MAX_POLL_MS + 10;
  p2.refresh();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(updates[0].timedOut, true);
  poller.stop();
  p2.stop();
});

test('404 disables ingest API for the session', async () => {
  resetIngestApiAvailability();
  let disabledCalled = false;
  const poller = createIngestPoller({
    fetchStatus: async () => ({ disabled: true, results: [] }),
    onDisabled: () => { disabledCalled = true; },
  });
  poller.setIds(['p1']);
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(disabledCalled, true);
  assert.equal(isIngestApiAvailable(), false);
  poller.stop();
  resetIngestApiAvailability();
});

test('ensureIngestion skips active/terminal states, batches by 10, and debounces', async () => {
  resetIngestApiAvailability();
  const batches = [];
  let flushFn = null;
  const statusMap = new Map([
    ['q1', { state: 'queued' }],
    ['r1', { state: 'ready' }],
    ['a1', { state: 'abstract_only' }],
    ['f1', { state: 'failed' }],
  ]);
  const ensure = createEnsureIngestion({
    enqueueFn: async (papers) => {
      batches.push(papers);
      return { results: papers.map((p) => ({ paper_id: p.paper_id, state: 'queued' })) };
    },
    getStatus: (id) => statusMap.get(id),
    setTimeoutFn: (fn) => { flushFn = fn; return 1; },
    clearTimeoutFn: () => {},
    debounceMs: 300,
  });

  const twelve = Array.from({ length: 12 }, (_, i) => ({ paper_id: `n${i}`, title: `N${i}` }));
  ensure([{ paper_id: 'q1' }, { paper_id: 'r1' }, { paper_id: 'a1' }, { paper_id: 'f1' }, ...twelve]);
  assert.equal(batches.length, 0);
  await flushFn();
  assert.equal(batches.length, 2);
  assert.equal(batches[0].length, 10);
  assert.equal(batches[1].length, 2);
});

test('formatPaperStatesNotice extends abstract-only message with in-flight ingest stage', () => {
  const single = formatPaperStatesNotice([
    { paper_id: 'p1', state: 'abstract_only', title: 'EffQAT', ingest: { state: 'running', stage: 'parsing', progress: 40 } },
  ]);
  assert.equal(single.text, 'Answering from the abstract — reading the full paper (parsing…)');

  const multi = formatPaperStatesNotice([
    { paper_id: 'p1', state: 'abstract_only', title: 'A', ingest: { state: 'queued' } },
    { paper_id: 'p2', state: 'full_text', title: 'B' },
  ]);
  assert.equal(multi.text, '1 of 2 papers: abstract only — reading full papers in background');
});

test('getScopeChipIngestSummary shows dot only when non-timed-out papers are in flight', () => {
  const s = getScopeChipIngestSummary(['a', 'b', 'c'], new Map([
    ['a', { state: 'queued', timedOut: false }],
    ['b', { state: 'running', timedOut: false }],
    ['c', { state: 'running', timedOut: true }],
  ]));
  assert.equal(s.showDot, true);
  assert.equal(s.inFlightCount, 2);
  assert.equal(s.tooltip, 'Reading 2 papers…');
});
