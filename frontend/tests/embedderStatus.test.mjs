import test from 'node:test';
import assert from 'node:assert/strict';

import {
  EMBEDDER_POLL_DOWN_MS,
  EMBEDDER_POLL_HEALTHY_MS,
  createEmbedderPoller,
  getEmbedderBannerViewModel,
  getRetrievalModeTag,
  isEmbedderApiAvailable,
  normalizeEmbedderStatus,
  resetEmbedderApiAvailability,
} from '../src/components/chat/embedderStatus.js';
import {
  derivePaperStatesFromCitations,
  formatPaperStatesNotice,
  injectCitationChips,
} from '../src/components/chat/citationHelpers.js';
import { normalizeSseEvent } from '../src/components/chat/streamClient.js';

test('normalizeEmbedderStatus tolerates missing fields', () => {
  const empty = normalizeEmbedderStatus(null);
  assert.equal(empty.available, true);
  assert.equal(empty.stalePapers, 0);
  assert.equal(empty.reembed.running, false);

  const down = normalizeEmbedderStatus({
    embedder: { available: false, model: 'nomic-embed-text', last_error: { reason: 'model_missing', message: 'missing' } },
    papers: { full: 1, lexical_only: 2, partial: 1, none: 0 },
    reembed: { running: false, queued: 0, done: 0, failed: 0 },
  });
  assert.equal(down.available, false);
  assert.equal(down.reason, 'model_missing');
  assert.equal(down.stalePapers, 3);
});

test('createEmbedderPoller uses 60s healthy / 15s down, pauses hidden, debounces, and disables on 404', async () => {
  resetEmbedderApiAvailability();
  let lastDelay = null;
  let nextTimer = null;
  let calls = 0;
  let hidden = false;
  let current = { embedder: { available: true }, papers: { full: 1, lexical_only: 0 } };

  const poller = createEmbedderPoller({
    fetchStatus: async () => {
      calls += 1;
      return current;
    },
    setTimeoutFn: (fn, ms) => {
      lastDelay = ms;
      nextTimer = fn;
      return 1;
    },
    clearTimeoutFn: () => {
      nextTimer = null;
    },
    isHiddenFn: () => hidden,
  });

  poller.start();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(calls, 1);
  assert.equal(lastDelay, EMBEDDER_POLL_HEALTHY_MS);

  current = { embedder: { available: false, last_error: { reason: 'unreachable' } }, papers: { lexical_only: 1 } };
  nextTimer();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(lastDelay, EMBEDDER_POLL_DOWN_MS);

  // Pause when hidden, immediate refresh on visible
  hidden = true;
  poller.onVisibilityChange(true);
  assert.equal(nextTimer, null);
  hidden = false;
  poller.onVisibilityChange(false);
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(calls, 3);

  // Debounced refresh
  poller.triggerDebouncedRefresh();
  assert.equal(calls, 3);
  nextTimer();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(calls, 4);
  poller.stop();

  // 404 disables API for the session
  let disabled = false;
  const p404 = createEmbedderPoller({
    fetchStatus: async () => ({ disabled: true }),
    onDisabled: () => { disabled = true; },
  });
  p404.start();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(disabled, true);
  assert.equal(isEmbedderApiAvailable(), false);
  p404.stop();
  resetEmbedderApiAvailability();
});

test('getEmbedderBannerViewModel covers hidden, reasons, dismissal, reindex, and recovered states', () => {
  assert.equal(getEmbedderBannerViewModel(normalizeEmbedderStatus(null), { apiAvailable: false }).visible, false);
  assert.equal(
    getEmbedderBannerViewModel(
      normalizeEmbedderStatus({ embedder: { available: false, last_error: { reason: 'unreachable' } }, papers: {} }),
      { hasPaperInScope: false }
    ).visible,
    false
  );

  const down = getEmbedderBannerViewModel(
    normalizeEmbedderStatus({ embedder: { available: false, last_error: { reason: 'unreachable' } }, papers: { lexical_only: 1 } }),
    { hasPaperInScope: true }
  );
  assert.equal(down.visible, true);
  assert.match(down.text, /isn't reachable/);

  const dismissed = getEmbedderBannerViewModel(
    normalizeEmbedderStatus({ embedder: { available: false, last_error: { reason: 'unreachable' } }, papers: { lexical_only: 1 } }),
    { hasPaperInScope: true, dismissedReason: 'unreachable' }
  );
  assert.equal(dismissed.visible, false);

  const missingModel = getEmbedderBannerViewModel(
    normalizeEmbedderStatus({ embedder: { available: false, model: 'nomic-embed-text', last_error: { reason: 'model_missing' } }, papers: { lexical_only: 1 } }),
    { hasPaperInScope: true, dismissedReason: 'unreachable' }
  );
  assert.equal(missingModel.visible, true); // re-appears when reason changes
  assert.equal(missingModel.command, 'ollama pull nomic-embed-text');
  assert.equal(missingModel.showCopyCommand, true);

  const badResp = getEmbedderBannerViewModel(
    normalizeEmbedderStatus({ embedder: { available: false, last_error: { reason: 'bad_response' } }, papers: { lexical_only: 1 } }),
    { hasPaperInScope: true }
  );
  assert.match(badResp.text, /unexpected response/);

  const reidx = getEmbedderBannerViewModel(
    normalizeEmbedderStatus({ embedder: { available: true }, papers: { lexical_only: 2 }, reembed: { running: false, queued: 0, done: 0 } }),
    { hasPaperInScope: true, reindexError: 'Embedding server unavailable' }
  );
  assert.equal(reidx.kind, 'reindexing');
  assert.equal(reidx.showReindexButton, true);
  assert.equal(reidx.reindexError, 'Embedding server unavailable');

  const rec = getEmbedderBannerViewModel(
    normalizeEmbedderStatus({ embedder: { available: true }, papers: { full: 2, lexical_only: 0 } }),
    { hasPaperInScope: true, recoveredBanner: true }
  );
  assert.equal(rec.text, 'Semantic search is back');
});

test('getRetrievalModeTag covers all four lexical reasons and hides for hybrid/missing', () => {
  assert.equal(getRetrievalModeTag('hybrid', null), null);
  assert.equal(getRetrievalModeTag(undefined, undefined), null);
  for (const r of ['embedder_unavailable', 'model_missing', 'papers_not_embedded', 'model_mismatch']) {
    const tag = getRetrievalModeTag('lexical', r);
    assert.equal(tag.label, 'Keyword search');
    assert.ok(tag.tooltip.length > 10);
  }
  const ev = normalizeSseEvent('sources', JSON.stringify({ citations: [], retrieval_mode: 'lexical', lexical_reason: 'model_mismatch' }));
  assert.equal(ev.payload.retrieval_mode, 'lexical');
  assert.equal(ev.payload.lexical_reason, 'model_mismatch');
});

test('formatPaperStatesNotice derives abstract-only notice from citations on history reload and preserves chip markers', () => {
  const singleAbs = [{ paper_id: 'p1', paper_title: 'EffQAT', page: 1, evidence_level: 'abstract_only' }];
  assert.equal(derivePaperStatesFromCitations(singleAbs).length, 1);
  assert.equal(
    formatPaperStatesNotice([], singleAbs).text,
    "Answering from the abstract only (full text isn't indexed)"
  );

  const singleTitle = [{ paper_id: 'p1', paper_title: 'T', page: 1, evidence_level: 'title_only' }];
  assert.equal(formatPaperStatesNotice([], singleTitle).text, 'Only the title is available for this paper');

  const multi = [
    { paper_id: 'p1', paper_title: 'A', page: 1, evidence_level: 'abstract_only' },
    { paper_id: 'p2', paper_title: 'B', page: 1, evidence_level: 'abstract_only' },
    { paper_id: 'p3', paper_title: 'C', page: 2, evidence_level: 'full_text' },
  ];
  assert.equal(formatPaperStatesNotice([], multi).text, '2 of 3 papers: abstract only');

  // Live paper_states takes precedence
  const live = formatPaperStatesNotice(
    [{ paper_id: 'p1', state: 'full_text', title: 'A' }],
    singleAbs
  );
  assert.equal(live, null);

  // Chips keep abstract marker on history-loaded messages
  const html = injectCitationChips('See [p.1]', { citations: singleAbs });
  assert.match(html, /abstract-only/);
  assert.match(html, /from abstract/);
});
