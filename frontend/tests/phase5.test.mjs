import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

test('App.jsx registers /ideas, /analysis, and novelty redirects while preserving legacy routes', () => {
  const appSrc = fs.readFileSync(path.resolve('src/App.jsx'), 'utf8');
  assert.ok(appSrc.includes('path="/novelty" element={<Navigate to="/ideas" replace />}'));
  assert.ok(appSrc.includes('path="/analysis" element={<AnalysisView />}'));
  assert.ok(appSrc.includes('path="/ideas" element={<ResearchIdeasView />}'));

  for (const legacy of [
    'path="/novelty-studio" element={<Navigate to="/ideas" replace />}',
    'path="/compare" element={<PaperComparisonView />}',
    'path="/matrix" element={<PaperComparisonView />}',
    'path="/paper-comparison" element={<PaperComparisonView />}',
    'path="/knowledge-graph" element={<KnowledgeGraphView />}',
    'path="/experiment-studio" element={<BenchmarksView />}',
    'path="/manuscript" element={<ManuscriptView />}',
  ]) {
    assert.ok(appSrc.includes(legacy), `Missing legacy route: ${legacy}`);
  }
});

test('ManuscriptView clearly communicates Coming Soon placeholder status', () => {
  const msSrc = fs.readFileSync(path.resolve('src/views/ManuscriptView.jsx'), 'utf8');
  assert.ok(msSrc.includes('Coming Soon'));
});
