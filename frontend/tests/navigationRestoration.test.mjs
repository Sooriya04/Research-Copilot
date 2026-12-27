import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  PRIMARY_NAV_ITEMS,
  PRIMARY_SHORTCUT_ROUTES,
  COMMAND_PALETTE_ITEMS,
  isNavItemActive,
  isChildNavActive,
  getExpandedParentKeys,
} from '../src/components/layout/navConfig.js';

test('Primary navigation preserves 5 destinations and required secondary children', () => {
  assert.deepEqual(
    PRIMARY_NAV_ITEMS.map((i) => i.label),
    ['Home', 'Discover', 'Research Analysis', 'Research Chat', 'Library']
  );

  const byKey = Object.fromEntries(PRIMARY_NAV_ITEMS.map((i) => [i.key, i]));

  assert.deepEqual(
    byKey.discover.children.map((c) => c.to),
    ['/search', '/search-results', '/litgraph']
  );
  assert.deepEqual(
    byKey.library.children.map((c) => c.to),
    ['/library', '/workspaces', '/create']
  );
  assert.deepEqual(
    byKey.analysis.children.map((c) => c.to),
    ['/novelty', '/analysis', '/ideas', '/compare', '/knowledge-graph', '/experiment-studio', '/manuscript', '/pdf-inspector']
  );
});

test('Auto-expansion and active highlighting work for nested and legacy routes', () => {
  const byKey = Object.fromEntries(PRIMARY_NAV_ITEMS.map((i) => [i.key, i]));

  // Discover -> LitGraph
  assert.deepEqual(getExpandedParentKeys('/litgraph'), ['discover']);
  assert.equal(isNavItemActive(byKey.discover, '/litgraph'), true);
  assert.equal(isChildNavActive(byKey.discover.children[2], '/litgraph'), true);
  assert.equal(isChildNavActive(byKey.discover.children[0], '/litgraph'), false);

  // Research Analysis -> Paper Reader (including /pdf-inspector/:id)
  assert.deepEqual(getExpandedParentKeys('/pdf-inspector/arxiv-123'), ['analysis']);
  assert.equal(isNavItemActive(byKey.analysis, '/pdf-inspector/arxiv-123'), true);
  assert.equal(isChildNavActive(byKey.analysis.children[7], '/pdf-inspector/arxiv-123'), true);

  // Research Analysis -> legacy aliases (/matrix, /novelty-studio, /research-gaps, /experiment-studio, /manuscript)
  for (const legacyPath of ['/matrix', '/paper-comparison', '/novelty-studio', '/research-gaps', '/knowledge-graph', '/experiment-studio', '/manuscript']) {
    assert.deepEqual(getExpandedParentKeys(legacyPath), ['analysis']);
    assert.equal(isNavItemActive(byKey.analysis, legacyPath), true);
  }
  assert.equal(isChildNavActive(byKey.analysis.children[3], '/matrix'), true);
  assert.equal(isChildNavActive(byKey.analysis.children[0], '/research-gaps'), true);
});

test('Keyboard shortcuts 1-5 align with the 5 primary destinations', () => {
  assert.deepEqual(PRIMARY_SHORTCUT_ROUTES, ['/', '/search', '/novelty', '/chat', '/library']);
  const appSrc = fs.readFileSync(path.resolve('src/App.jsx'), 'utf8');
  assert.ok(appSrc.includes('PRIMARY_SHORTCUT_ROUTES'));
  assert.ok(appSrc.includes("['1', '2', '3', '4', '5']"));
});

test('CommandPaletteModal exposes all major features without duplicates', () => {
  const keys = COMMAND_PALETTE_ITEMS.map((i) => i.key);
  assert.equal(new Set(keys).size, keys.length, 'Command palette keys must be unique');

  const labelsAndKeywords = COMMAND_PALETTE_ITEMS.map((i) => `${i.label} ${i.keywords}`.toLowerCase()).join('\n');
  for (const expected of [
    'import papers',
    'paper comparison',
    'manuscript',
    'litgraph',
    'knowledge graph',
    'benchmarks',
    'experiment studio',
    'research gaps',
  ]) {
    assert.ok(labelsAndKeywords.includes(expected), `Command palette must include "${expected}"`);
  }

  const modalSrc = fs.readFileSync(path.resolve('src/components/modals/CommandPaletteModal.jsx'), 'utf8');
  assert.ok(modalSrc.includes('COMMAND_PALETTE_ITEMS'));
  assert.ok(modalSrc.includes('filteredItems'));
});

test('Sidebar supports collapsible secondary navigation and mini-rail collapsed mode', () => {
  const sidebarSrc = fs.readFileSync(path.resolve('src/components/layout/Sidebar.jsx'), 'utf8');
  assert.ok(sidebarSrc.includes('getExpandedParentKeys'));
  assert.ok(sidebarSrc.includes('aria-expanded={isExpanded}'));
  assert.ok(sidebarSrc.includes('!sidebarCollapsed'));
});
