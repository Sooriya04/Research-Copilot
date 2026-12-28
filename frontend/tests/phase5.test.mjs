import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

test('ResearchAnalysisView integrates all 5 analysis modules with shared selectedPapers context', () => {
  const src = fs.readFileSync(path.resolve('src/views/ResearchAnalysisView.jsx'), 'utf8');

  // All 5 modules reused via lazy import (no duplication)
  for (const mod of [
    './PaperComparisonView',
    './ResearchIdeasView',
    './KnowledgeGraphView',
    './BenchmarksView',
    './ManuscriptView',
  ]) {
    assert.ok(src.includes(mod), `Missing reused module: ${mod}`);
  }

  // Labels & placeholder badge for Manuscript
  for (const label of [
    'Research Gaps & Novelty',
    'Paper Comparison',
    'Knowledge Graph',
    'Benchmarks & Experiment Studio',
    'Manuscript',
    'Placeholder',
  ]) {
    assert.ok(src.includes(label), `Missing label: ${label}`);
  }

  // Shared paper context & empty-state links
  assert.ok(src.includes('selectedPapers'));
  assert.ok(src.includes('removeSelectedPaper'));
  assert.ok(src.includes('clearSelectedPapers'));
  assert.ok(src.includes('MAX_SELECTED_PAPERS'));
  assert.ok(src.includes('openPaperModal'));
  assert.ok(src.includes('setActiveReaderPaper'));
  assert.ok(src.includes('/search'));
  assert.ok(src.includes('/library'));
});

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
