import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

import {
  ANALYSIS_FIELDS,
  capAnalysisPapers,
  getAdjacentFieldKey,
  normalizeAnalysisResult,
  getCellViewModel,
  applyAnalysisSseEvent,
  runSequentialAnalysis,
  runConcurrentAnalysis,
  formatAnalysisTimingSummary,
  shouldShowStaleNudge,
  mapAnalysisHttpError,
  exportAnalysisToMarkdown,
  fetchPapersAnalysis,
  trapDrawerTabFocus,
  ANALYSIS_VIEW_STORAGE_KEY,
  loadAnalysisViewMode,
  saveAnalysisViewMode,
  resolveEffectiveViewMode,
  getAdjacentPaperId,
  getPaperStatusDot,
  getPaperMenuActions,
  buildCompareGrid,
} from '../src/utils/paperAnalysis.js';

describe('paperAnalysis data layer', () => {
  it('defines 8 ordered fields and prev/next drawer ordering', () => {
    assert.equal(ANALYSIS_FIELDS.length, 8);
    assert.equal(ANALYSIS_FIELDS[0].key, 'objective');
    assert.equal(ANALYSIS_FIELDS[7].key, 'limitations');
    assert.equal(getAdjacentFieldKey('objective', -1), null);
    assert.equal(getAdjacentFieldKey('objective', 1), 'methodology');
    assert.equal(getAdjacentFieldKey('limitations', 1), null);
    assert.equal(getAdjacentFieldKey('limitations', -1), 'results');
  });

  it('caps visible papers at 10', () => {
    const many = Array.from({ length: 13 }, (_, i) => ({ id: `p${i}` }));
    const { visible, overflowCount } = capAnalysisPapers(many);
    assert.equal(visible.length, 10);
    assert.equal(overflowCount, 3);
  });

  it('normalizer tolerates missing fields and builds cell view-models', () => {
    const norm = normalizeAnalysisResult({
      paper_id: 'p1',
      stale: true,
      fields: {
        objective: { status: 'done', summary: 'Goal here.', detail: 'Details [p.1].' },
        results: { status: 'failed', error_code: 'rate_limited', error_message: '429' },
      },
    });
    assert.equal(norm.stale, true);
    assert.equal(getCellViewModel(norm.fields.objective).kind, 'done');
    assert.equal(getCellViewModel(norm.fields.methodology).kind, 'empty');
    assert.equal(getCellViewModel(norm.fields.methodology, true).kind, 'pending');
    assert.equal(getCellViewModel(norm.fields.results).kind, 'failed');
  });

  it('SSE reducer keeps finished fields when aborted', () => {
    let row = normalizeAnalysisResult({ paper_id: 'p1', stale: true, fields: {} });
    row = applyAnalysisSseEvent(row, 'field', {
      key: 'objective',
      status: 'done',
      summary: 'Objective summary.',
      detail: 'Objective detail.',
      evidence_level: 'full_text',
    });
    row = applyAnalysisSseEvent(row, 'field', {
      key: 'methodology',
      status: 'done',
      summary: 'Method summary.',
      detail: 'Method detail.',
      evidence_level: 'full_text',
    });
    assert.equal(row.fields.objective.summary, 'Objective summary.');
    assert.equal(row.fields.methodology.summary, 'Method summary.');
    assert.equal(row.fields.results, null);
  });

  it('sequential runner processes one paper at a time and respects abort/fatal', async () => {
    const order = [];
    const ctrl = new AbortController();
    const res = await runSequentialAnalysis(['p1', 'p2', 'p3'], {
      signal: ctrl.signal,
      runOne: async (pid) => {
        order.push(pid);
        if (pid === 'p2') ctrl.abort();
        return { aborted: false, error: null };
      },
    });
    assert.deepEqual(order, ['p1', 'p2']);
    assert.equal(res.stopped, true);
  });

  it('stale/abstract nudge, error mapping, and 404 feature-detect', async () => {
    assert.equal(shouldShowStaleNudge({ stale: true, evidenceLevel: 'full_text' }, 'ready'), true);
    assert.equal(shouldShowStaleNudge({ stale: false, evidenceLevel: 'abstract_only' }, 'ready'), true);
    assert.equal(shouldShowStaleNudge({ stale: false, evidenceLevel: 'abstract_only' }, 'queued'), false);

    assert.equal(mapAnalysisHttpError(409, {}).code, 'busy');
    assert.equal(mapAnalysisHttpError(404, {}).code, 'paper_not_found');
    assert.equal(mapAnalysisHttpError(0, { code: 'bad_key', message: 'Bad key' }).fatal, true);

    const feat = await fetchPapersAnalysis(['p1'], {
      fetchFn: async () => ({ ok: false, status: 404 }),
    });
    assert.equal(feat.available, false);
  });

  it('markdown export escapes pipes, collapses newlines, and fills empty cells', () => {
    const md = exportAnalysisToMarkdown(
      [{ id: 'p1', title: 'Paper | One' }],
      {
        p1: normalizeAnalysisResult({
          paper_id: 'p1',
          fields: {
            objective: { status: 'done', summary: 'Line 1\nLine | 2', detail: 'Full [p.1].' },
          },
        }),
      }
    );
    assert.ok(md.includes('Paper \\| One'));
    assert.ok(md.includes('Line 1 Line \\| 2'));
    assert.ok(md.includes('| — |'));
    assert.ok(md.includes('Full [p.1].'));
  });

  it('traps Tab and Shift+Tab inside the detail drawer', () => {
    const focused = [];
    const makeBtn = (name, disabled = false) => ({
      name,
      disabled,
      getAttribute: () => null,
      focus: () => focused.push(name),
    });
    const first = makeBtn('close');
    const middle = makeBtn('copy');
    const last = makeBtn('next');
    const nodes = [first, middle, last];
    const container = {
      querySelectorAll: () => nodes,
      contains: (el) => nodes.includes(el),
    };

    let prevented = false;
    const mkEvt = (shiftKey) => {
      prevented = false;
      return { key: 'Tab', shiftKey, preventDefault: () => { prevented = true; } };
    };

    // Tab on last wraps to first
    assert.equal(trapDrawerTabFocus(container, mkEvt(false), last), true);
    assert.equal(prevented, true);
    assert.deepEqual(focused, ['close']);

    // Shift+Tab on first wraps to last
    assert.equal(trapDrawerTabFocus(container, mkEvt(true), first), true);
    assert.equal(prevented, true);
    assert.deepEqual(focused, ['close', 'next']);

    // Tab on middle lets browser move naturally
    assert.equal(trapDrawerTabFocus(container, mkEvt(false), middle), false);
    assert.equal(prevented, false);

    // Tab when focus escaped outside container pulls back to first
    const outside = makeBtn('outside');
    assert.equal(trapDrawerTabFocus(container, mkEvt(false), outside), true);
    assert.deepEqual(focused, ['close', 'next', 'close']);
  });

  it('builds transposed compare grid (fields x papers) for 1, 3, and 11 papers without clamping summaries', () => {
    const longSummary = 'Exact word sequence '.repeat(40).trim();
    for (const count of [1, 3, 11]) {
      const papers = Array.from({ length: count }, (_, i) => ({ id: `p${i}`, title: `Paper ${i}` }));
      const resultsMap = {
        p0: normalizeAnalysisResult({
          paper_id: 'p0',
          evidence_level: 'abstract_only',
          stale: true,
          fields: {
            objective: { status: 'done', summary: longSummary, detail: 'Detail.', evidence_level: 'abstract_only' },
          },
        }),
      };
      const grid = buildCompareGrid(papers, resultsMap, { p0: new Set(['results']) }, new Map([['p0', { state: 'ready' }]]));
      assert.equal(grid.columns.length, Math.min(count, 10));
      assert.equal(grid.overflowCount, Math.max(0, count - 10));
      assert.equal(grid.rows.length, 8);
      assert.equal(grid.rows[0].field.key, 'objective');
      assert.equal(grid.rows[7].field.key, 'limitations');
      assert.equal(grid.rows[0].cells[0].vm.text, longSummary);
      assert.equal(grid.rows[0].cells[0].isAbstract, true);
      assert.equal(grid.rows[0].cells[0].isStale, true);
      assert.equal(grid.rows[6].cells[0].vm.kind, 'pending');
    }
  });

  it('persists view toggle and forces By paper below 768px', () => {
    const store = new Map();
    const fakeStorage = {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
    };
    assert.equal(loadAnalysisViewMode(fakeStorage), 'compare');
    saveAnalysisViewMode('by_paper', fakeStorage);
    assert.equal(fakeStorage.getItem(ANALYSIS_VIEW_STORAGE_KEY), 'by_paper');
    assert.equal(loadAnalysisViewMode(fakeStorage), 'by_paper');
    assert.equal(resolveEffectiveViewMode('compare', true), 'by_paper');
    assert.equal(resolveEffectiveViewMode('by_paper', false), 'by_paper');
    assert.equal(resolveEffectiveViewMode('compare', false), 'compare');
  });

  it('maps paper status dots, menu actions, and same-field prev/next paper navigation', () => {
    assert.equal(getPaperStatusDot({ state: 'ready' }, 'abstract_only').tone, 'green');
    assert.equal(getPaperStatusDot({ state: 'running' }, 'full_text').pulsing, true);
    assert.equal(getPaperStatusDot({ state: 'failed', errorMessage: 'boom' }, null).tone, 'red');
    assert.equal(getPaperStatusDot(null, 'abstract_only').tone, 'grey');

    const idleActions = getPaperMenuActions({ hasRow: true, running: false, analysisAvailable: true, canRemove: true });
    assert.equal(idleActions.every((a) => !a.disabled), true);
    const busyActions = getPaperMenuActions({ hasRow: true, running: true, analysisAvailable: true, canRemove: true });
    assert.equal(busyActions.every((a) => a.disabled), true);

    assert.equal(getAdjacentPaperId(['p1', 'p2', 'p3'], 'p1', -1), null);
    assert.equal(getAdjacentPaperId(['p1', 'p2', 'p3'], 'p1', 1), 'p2');
    assert.equal(getAdjacentPaperId(['p1', 'p2', 'p3'], 'p3', 1), null);
  });

  it('runs up to 3 papers concurrently in FIFO order, tolerates failures, and aborts all on stop', async () => {
    const order = [];
    let inFlight = 0;
    let peak = 0;
    const res = await runConcurrentAnalysis(['p1', 'p2', 'p3', 'p4', 'p5'], {
      concurrency: 3,
      onPaperStart: (pid) => order.push(pid),
      runOne: async (pid) => {
        inFlight += 1;
        peak = Math.max(peak, inFlight);
        await new Promise((r) => setTimeout(r, pid === 'p1' ? 15 : 25));
        inFlight -= 1;
        if (pid === 'p2') {
          return { aborted: false, error: { code: 'timeout', message: 'Timed out', fatal: false } };
        }
        return { aborted: false, error: null, timings: { mode: 'single', llm_calls: 1, total_ms: 25 } };
      },
    });
    assert.equal(res.stopped, false);
    assert.equal(res.fatalError, null);
    assert.deepEqual(order, ['p1', 'p2', 'p3', 'p4', 'p5']);
    assert.equal(peak, 3);
    assert.equal(res.results.length, 5);

    const ctrl = new AbortController();
    const abortedStarted = [];
    let abortedCount = 0;
    const abortRes = await runConcurrentAnalysis(['a1', 'a2', 'a3', 'a4', 'a5'], {
      concurrency: 3,
      signal: ctrl.signal,
      onPaperStart: (pid) => {
        abortedStarted.push(pid);
        if (abortedStarted.length === 2) ctrl.abort();
      },
      runOne: async (pid, { signal }) => {
        if (signal.aborted) {
          abortedCount += 1;
          return { aborted: true, error: null };
        }
        return new Promise((resolve) => {
          signal.addEventListener('abort', () => {
            abortedCount += 1;
            resolve({ aborted: true, error: null });
          }, { once: true });
        });
      },
    });
    assert.equal(abortRes.stopped, true);
    assert.ok(abortedStarted.length <= 3);
    assert.ok(!abortedStarted.includes('a4'));
    assert.ok(!abortedStarted.includes('a5'));
    assert.ok(abortedCount >= 1);
  });

  it('formats timing summary with calls/mode tooltip and tolerates missing timings', () => {
    const s = formatAnalysisTimingSummary(
      [
        { paperId: 'p1', title: 'Alpha', timings: { mode: 'single', llm_calls: 1, total_ms: 4000 } },
        { paperId: 'p2', title: 'Beta', timings: { mode: 'grouped', llm_calls: 3, total_ms: 9000 } },
        { paperId: 'p3', title: 'Gamma', timings: { mode: 'per_field', llm_calls: 8, total_ms: 14000 } },
      ],
      14200
    );
    assert.equal(s.text, 'Analyzed 3 papers in 14s');
    assert.match(s.tooltip, /Alpha: 1 call, single/);
    assert.match(s.tooltip, /Beta: 3 calls, grouped/);
    assert.match(s.tooltip, /Gamma: 8 calls, per_field/);

    const missing = formatAnalysisTimingSummary(
      [{ paperId: 'p1', title: 'Alpha', timings: null }],
      3000
    );
    assert.equal(missing.text, 'Analyzed 1 paper in 3s');
    assert.equal(missing.tooltip, '');

    assert.equal(formatAnalysisTimingSummary([], 0), null);
  });
});
