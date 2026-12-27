import test from 'node:test';
import assert from 'node:assert/strict';

import {
  MAX_IDEAS_PAPERS,
  MAX_NOTE_LENGTH,
  STRATEGY_LABELS,
  FIELD_LABELS,
  CLOSEST_LABEL_MAP,
  VERDICT_BADGE_COPY,
  VERDICT_INFO_TOOLTIP,
  FILTER_CHIPS,
  ERROR_COPY,
  UI_COPY,
  capSelectedPapers,
  loadIdeasOptions,
  saveIdeasOptions,
  mapIdeasError,
  createInitialRunState,
  applyRunSseEvent,
  getBadgeViewModel,
  buildIdeaCardViewModel,
  formatCoverageLine,
  formatCoverageTooltip,
  formatStaleReasons,
  sortIdeasByVerdict,
  resolveDisplayedIdeas,
  computeFilterCounts,
  filterIdeasList,
  formatSummaryBarText,
  pollRunUntilTerminal,
  listNoveltyRuns,
  patchIdeaNote,
  softDeleteIdea,
  consumeNoveltySsePost,
  filterUserMeaningfulWarnings,
} from '../src/utils/noveltyRuns.js';

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

function makeSseResponse(chunks) {
  const encoder = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      for (const ch of chunks) controller.enqueue(encoder.encode(ch));
      controller.close();
    },
  });
  return { ok: true, status: 200, body: stream };
}

test('reducer follows event order: pending ideas -> check -> verdict -> result re-rank', () => {
  let st = createInitialRunState();
  st = applyRunSseEvent(st, 'run', { run_id: 'r1', status: 'running' });
  assert.equal(st.runId, 'r1');
  assert.equal(st.status, 'running');

  st = applyRunSseEvent(st, 'analysis', { paper_id: 'p1', paper_title: 'P1', state: 'ready' });
  assert.equal(st.paperStates.p1.state, 'ready');

  st = applyRunSseEvent(st, 'ideas', {
    run_id: 'r1',
    ideas: [
      { id: 'i1', title: 'First', summary: 'S1', strategy: 'gap_filling', refs: [] },
      { id: 'i2', title: 'Second', summary: 'S2', strategy: 'extension', refs: [] },
    ],
  });
  assert.equal(st.ideas.length, 2);
  assert.equal(st.ideas[0].check_status, 'pending');
  assert.equal(st.checkSubStatus.i1, 'Queued…');

  st = applyRunSseEvent(st, 'check', { idea_id: 'i1', stage: 'judging', count: 12 });
  assert.equal(st.ideas[0].check_status, 'running');
  assert.equal(st.checkSubStatus.i1, 'Judging 12 papers…');

  st = applyRunSseEvent(st, 'verdict', {
    idea_id: 'i1',
    verdict: { status: 'close_match', summary: 'Close', closest: [] },
  });
  assert.equal(st.ideas[0].check_status, 'done');
  assert.equal(st.ideas[0].verdict_status, 'close_match');
  assert.equal(st.checkSubStatus.i1, undefined);

  st = applyRunSseEvent(st, 'verdict', {
    idea_id: 'i2',
    verdict: { status: 'no_close_match', summary: 'Clear', closest: [] },
  });
  st = applyRunSseEvent(st, 'result', {
    id: 'r1',
    status: 'completed',
    ideas: st.ideas,
    warnings: ['w1'],
  });
  assert.equal(st.ideas[0].id, 'i2'); // re-ranked ahead of close_match
  assert.equal(st.ideas[1].id, 'i1');
  assert.deepEqual(st.warnings, ['w1']);

  st = applyRunSseEvent(st, 'done', { status: 'completed', run_id: 'r1' });
  assert.equal(st.status, 'completed');
  assert.equal(st.stage, 'done');
});

test('reducer handles error with and without existing ideas', () => {
  let st = createInitialRunState();
  st = applyRunSseEvent(st, 'error', { code: 'bad_key', message: 'bad' });
  assert.equal(st.status, 'failed');
  assert.equal(st.error.code, 'bad_key');

  let st2 = applyRunSseEvent(createInitialRunState(), 'ideas', {
    ideas: [{ id: 'i1', title: 'A', summary: 'B', strategy: 'gap_filling', refs: [] }],
  });
  st2 = applyRunSseEvent(st2, 'error', { code: 'deadline', message: 'late' });
  assert.equal(st2.status, 'partial');
  assert.equal(st2.error.code, 'deadline');
});

test('badge copy matches exact spec for every verdict and check state', () => {
  assert.equal(getBadgeViewModel({ check_status: 'done', verdict_status: 'no_close_match' }).label, 'No close match found');
  assert.equal(getBadgeViewModel({ check_status: 'done', verdict_status: 'insufficient_search' }).label, 'Search incomplete');
  assert.equal(getBadgeViewModel({ check_status: 'done', verdict_status: 'partial_overlap' }).label, 'Partial overlap');
  assert.equal(getBadgeViewModel({ check_status: 'done', verdict_status: 'close_match' }).label, 'Close match exists');
  assert.equal(getBadgeViewModel({ check_status: 'pending' }).label, 'Checking…');
  assert.equal(getBadgeViewModel({ check_status: 'running' }).label, 'Checking…');
  assert.equal(getBadgeViewModel({ check_status: 'failed' }).label, 'Check failed');
  assert.equal(getBadgeViewModel({ check_status: 'skipped' }).label, 'Not checked');
});

test('no user-visible string table contains the word novel or novelty', () => {
  const strings = [
    ...Object.values(STRATEGY_LABELS),
    ...Object.values(FIELD_LABELS),
    ...Object.values(CLOSEST_LABEL_MAP),
    ...Object.values(VERDICT_BADGE_COPY).map((b) => b.label),
    VERDICT_INFO_TOOLTIP,
    ...FILTER_CHIPS.map((c) => c.label),
    ...Object.values(ERROR_COPY).flatMap((e) => [e.message, e.actionLabel]),
    ...Object.values(UI_COPY),
  ];
  for (const s of strings) {
    assert.equal(/\bnovel(?:ty)?\b/i.test(s), false, `Forbidden word in UI string: ${s}`);
  }
});

test('coverage line, tooltip, stale reasons, and unverified quotes', () => {
  const cov = {
    papers_searched: 47,
    sources: [
      { name: 'semantic_scholar', status: 'ok', count: 28 },
      { name: 'openalex', status: 'rate_limited', count: 0 },
      { name: 'searqon', status: 'ok', count: 19 },
    ],
    candidates_judged: 12,
    candidates_without_abstract: 2,
    recent_window_months: 12,
    caveats: ['OpenAlex rate limited'],
  };
  assert.equal(formatCoverageLine(cov), 'Searched 47 papers · Semantic Scholar, Searqon · last 12 months');
  const tip = formatCoverageTooltip(cov);
  assert.match(tip, /OpenAlex: rate_limited \(0\)/);
  assert.match(tip, /OpenAlex rate limited/);

  assert.equal(
    formatStaleReasons([{ field: 'limitations', reason: 'changed' }, { field: 'results', reason: 'paper_removed' }]),
    'Limitations (changed), Results (paper removed)'
  );

  const vm = buildIdeaCardViewModel({
    id: 'i1',
    card: {
      id: 'i1',
      title: 'T',
      summary: 'S',
      strategy: 'gap_filling',
      evidence_level: 'abstract_only',
      warnings: ['contains novelty claim', 'Minor caveat'],
      refs: [
        { paper_id: 'p1', paper_index: 1, field: 'limitations', quote: 'should hide', quote_verified: false },
        { paper_id: 'p2', paper_index: 2, field: 'results', quote: 'verified text', quote_verified: true },
      ],
    },
    check_status: 'done',
    verdict_status: 'close_match',
    verdict: { status: 'close_match', closest: [{ title: 'X', label: 'same_idea', quote: 'bad', quote_verified: false }] },
  });
  assert.equal(vm.refs[0].quote, null);
  assert.equal(vm.refs[1].quote, 'verified text');
  assert.equal(vm.closest[0].verifiedQuote, null);
  assert.equal(vm.defaultExpandClosest, true);
  assert.deepEqual(filterUserMeaningfulWarnings(['contains novelty claim', 'Keep me']), ['Keep me']);
});

test('ranking parity and deferred re-order', () => {
  const unsorted = [
    { id: 'skip', position: 0, verdict_status: null },
    { id: 'close', position: 1, verdict_status: 'close_match' },
    { id: 'part', position: 2, verdict_status: 'partial_overlap' },
    { id: 'inc', position: 3, verdict_status: 'insufficient_search' },
    { id: 'clear2', position: 5, verdict_status: 'no_close_match' },
    { id: 'clear1', position: 4, verdict_status: 'no_close_match' },
  ];
  const sorted = sortIdeasByVerdict(unsorted);
  assert.deepEqual(sorted.map((x) => x.id), ['clear1', 'clear2', 'inc', 'part', 'close', 'skip']);

  const held = resolveDisplayedIdeas(sorted, ['skip', 'close', 'part'], { holdOrder: true });
  assert.deepEqual(held.slice(0, 3).map((x) => x.id), ['skip', 'close', 'part']);
  const released = resolveDisplayedIdeas(sorted, ['skip', 'close', 'part'], { holdOrder: false });
  assert.deepEqual(released.map((x) => x.id), ['clear1', 'clear2', 'inc', 'part', 'close', 'skip']);
});

test('filter counts, search filter, and summary bar', () => {
  const ideas = [
    { id: '1', check_status: 'done', verdict_status: 'no_close_match', card: { title: 'LoRA rank', summary: 'adaptive' } },
    { id: '2', check_status: 'done', verdict_status: 'partial_overlap', card: { title: 'KV cache', summary: 'eviction' } },
    { id: '3', check_status: 'done', verdict_status: 'close_match', card: { title: 'SAE prune', summary: 'fast' } },
    { id: '4', check_status: 'failed', verdict_status: null, card: { title: 'Broken', summary: 'err' } },
  ];
  const counts = computeFilterCounts(ideas);
  assert.equal(counts.all, 4);
  assert.equal(counts.no_close_match, 1);
  assert.equal(counts.unchecked, 1);
  assert.equal(filterIdeasList(ideas, { filter: 'all', query: 'adaptive' }).length, 1);
  assert.equal(filterIdeasList(ideas, { filter: 'unchecked', query: '' }).length, 1);
  assert.match(formatSummaryBarText(ideas), /4 ideas · 1 with no close match · 1 partial overlap · 1 close match · 1 unchecked\/failed/);
});

test('error mapper covers all backend codes', () => {
  assert.equal(mapIdeasError('', '', 409).code, 'busy');
  assert.equal(mapIdeasError('', '', 404).code, 'paper_not_found');
  assert.equal(mapIdeasError('bad_key').action, 'configure');
  assert.equal(mapIdeasError('provider_unavailable').action, 'configure');
  assert.equal(mapIdeasError('rate_limited').retryable, true);
  assert.equal(mapIdeasError('no_usable_analysis').action, 'analysis');
  assert.equal(mapIdeasError('deadline').code, 'deadline');
});

test('options persistence and 8-paper cap', () => {
  const store = makeMemoryStorage();
  saveIdeasOptions({ count: 99, focus: 'x'.repeat(400), strategies: ['extension'], recent_months: 24, check_prior_art: false }, store);
  const loaded = loadIdeasOptions(store);
  assert.equal(loaded.count, 12);
  assert.equal(loaded.focus.length, 300);
  assert.deepEqual(loaded.strategies, ['extension']);
  assert.equal(loaded.recent_months, 24);
  assert.equal(loaded.check_prior_art, false);

  const many = Array.from({ length: 11 }, (_, i) => ({ id: `p${i}` }));
  const capped = capSelectedPapers(many, MAX_IDEAS_PAPERS);
  assert.equal(capped.visible.length, 8);
  assert.equal(capped.overflowCount, 3);
});

test('polling stops on terminal and tolerates 404', async () => {
  let calls = 0;
  const res1 = await pollRunUntilTerminal('r1', {
    intervalMs: 1,
    sleepFn: async () => {},
    fetchRun: async () => {
      calls += 1;
      return { notFound: false, run: { id: 'r1', status: calls >= 2 ? 'completed' : 'running' } };
    },
  });
  assert.equal(res1.stoppedReason, 'terminal');
  assert.equal(calls, 2);

  const res2 = await pollRunUntilTerminal('missing', {
    intervalMs: 1,
    sleepFn: async () => {},
    fetchRun: async () => ({ notFound: true, run: null }),
  });
  assert.equal(res2.stoppedReason, 'not_found');
});

test('feature-detect, note truncation, delete, and SSE framing reuse', async () => {
  const off = await listNoveltyRuns({ fetchFn: async () => ({ status: 404, ok: false }) });
  assert.equal(off.available, false);

  const netErr = await listNoveltyRuns({ fetchFn: async () => { throw new Error('offline'); } });
  assert.equal(netErr.available, false);

  let sentNote = '';
  const patchRes = await patchIdeaNote('r1', 'i1', 'a'.repeat(2500), {
    fetchFn: async (_url, init) => {
      sentNote = JSON.parse(init.body).user_note;
      return { ok: true };
    },
  });
  assert.equal(patchRes.ok, true);
  assert.equal(sentNote.length, MAX_NOTE_LENGTH);

  const delRes = await softDeleteIdea('r1', 'i1', { fetchFn: async () => ({ ok: true }) });
  assert.equal(delRes.ok, true);

  const seen = [];
  const sseRes = await consumeNoveltySsePost(
    '/api/v1/novelty/runs',
    { paper_ids: ['p1'] },
    {
      fetchFn: async () =>
        makeSseResponse([
          'event: run\ndata: {"run_id":"r9","status":"running"}\n\n',
          'event: done\ndata: {"status":"completed","run_id":"r9"}\n\n',
        ]),
      onEvent: (t, p) => seen.push([t, p]),
    }
  );
  assert.equal(sseRes.aborted, false);
  assert.equal(sseRes.error, null);
  assert.equal(seen.length, 2);
  assert.equal(seen[0][0], 'run');
  assert.equal(seen[1][0], 'done');
});
