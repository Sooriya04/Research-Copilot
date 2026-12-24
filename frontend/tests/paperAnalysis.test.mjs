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
  shouldShowStaleNudge,
  mapAnalysisHttpError,
  exportAnalysisToMarkdown,
  fetchPapersAnalysis,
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
});
