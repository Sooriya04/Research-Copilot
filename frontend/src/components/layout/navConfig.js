export const PRIMARY_NAV_ITEMS = [
  {
    key: 'home',
    to: '/',
    label: 'Home',
    end: true,
    matchPaths: ['/', '/overview'],
  },
  {
    key: 'discover',
    to: '/search',
    label: 'Discover',
    matchPaths: ['/search', '/search-results', '/litgraph'],
    children: [
      {
        key: 'search',
        to: '/search',
        label: 'Literature Search',
        matchPaths: ['/search'],
      },
      {
        key: 'search-results',
        to: '/search-results',
        label: 'Discovered Papers',
        matchPaths: ['/search-results'],
      },
      {
        key: 'litgraph',
        to: '/litgraph',
        label: 'LitGraph',
        matchPaths: ['/litgraph'],
      },
    ],
  },
  {
    key: 'analysis',
    to: '/novelty',
    label: 'Research Analysis',
    matchPaths: [
      '/novelty',
      '/novelty-studio',
      '/research-gaps',
      '/compare',
      '/matrix',
      '/paper-comparison',
      '/knowledge-graph',
      '/experiment-studio',
      '/manuscript',
      '/pdf-inspector',
      '/analysis',
      '/ideas',
    ],
    children: [
      {
        key: 'novelty',
        to: '/novelty',
        label: 'Novelty & Research Gaps',
        matchPaths: ['/novelty', '/novelty-studio', '/research-gaps'],
      },
      {
        key: 'paper-analysis',
        to: '/analysis',
        label: 'Paper Analysis',
        matchPaths: ['/analysis'],
      },
      {
        key: 'research-ideas',
        to: '/ideas',
        label: 'Research Ideas',
        matchPaths: ['/ideas'],
      },
      {
        key: 'compare',
        to: '/compare',
        label: 'Paper Comparison',
        matchPaths: ['/compare', '/matrix', '/paper-comparison'],
      },
      {
        key: 'knowledge-graph',
        to: '/knowledge-graph',
        label: 'Knowledge Graph',
        matchPaths: ['/knowledge-graph'],
      },
      {
        key: 'experiment-studio',
        to: '/experiment-studio',
        label: 'Benchmarks & Experiment Studio',
        matchPaths: ['/experiment-studio'],
      },
      {
        key: 'manuscript',
        to: '/manuscript',
        label: 'Manuscript',
        matchPaths: ['/manuscript'],
      },
      {
        key: 'pdf-inspector',
        to: '/pdf-inspector',
        label: 'Paper Reader',
        matchPaths: ['/pdf-inspector'],
      },
    ],
  },
  {
    key: 'chat',
    to: '/chat',
    label: 'Research Chat',
    matchPaths: ['/chat'],
  },
  {
    key: 'library',
    to: '/library',
    label: 'Library',
    matchPaths: ['/library', '/workspaces', '/create'],
    children: [
      {
        key: 'library-home',
        to: '/library',
        label: 'Unified Library',
        matchPaths: ['/library'],
      },
      {
        key: 'workspaces',
        to: '/workspaces',
        label: 'Collections / Workspaces',
        matchPaths: ['/workspaces'],
      },
      {
        key: 'create',
        to: '/create',
        label: 'Import Papers',
        matchPaths: ['/create'],
      },
    ],
  },
];

/**
 * Primary route shortcuts for keys 1-5 aligned with PRIMARY_NAV_ITEMS.
 */
export const PRIMARY_SHORTCUT_ROUTES = PRIMARY_NAV_ITEMS.map((item) => item.to);

export const COMMAND_PALETTE_ITEMS = [
  { key: 'search', to: '/search', label: 'Literature Search', keywords: 'discover papers query' },
  { key: 'search-results', to: '/search-results', label: 'Discovered Papers', keywords: 'results list' },
  { key: 'litgraph', to: '/litgraph', label: 'LitGraph', keywords: 'citation network bibliometric' },
  { key: 'workspaces', to: '/workspaces', label: 'Collections / Workspaces', keywords: 'library folders' },
  { key: 'create', to: '/create', label: 'Import Papers', keywords: 'upload pdf arxiv doi url' },
  { key: 'pdf-inspector', to: '/pdf-inspector', label: 'Paper Reader', keywords: 'pdf inspector read' },
  { key: 'chat', to: '/chat', label: 'Research Chat', keywords: 'ask ai assistant' },
  {
    key: 'novelty',
    to: '/novelty?mechanism=gap_realization',
    label: 'Novelty Studio & Research Gaps',
    keywords: 'gaps hypotheses proposals',
  },
  { key: 'compare', to: '/compare', label: 'Paper Comparison', keywords: 'feature matrix compare' },
  { key: 'knowledge-graph', to: '/knowledge-graph', label: 'Knowledge Graph', keywords: 'graph entities' },
  {
    key: 'experiment-studio',
    to: '/experiment-studio',
    label: 'Benchmarks & Experiment Studio',
    keywords: 'sota leaderboard reproduction code audit',
  },
  { key: 'manuscript', to: '/manuscript', label: 'Manuscript', keywords: 'latex draft paper' },
  { key: 'settings', to: '/settings', label: 'Settings', keywords: 'providers api keys models' },
];

export function matchesPathPrefixes(matchPaths, pathname) {
  if (!Array.isArray(matchPaths) || !pathname) return false;
  return matchPaths.some((prefix) =>
    prefix === '/'
      ? pathname === '/'
      : pathname === prefix || pathname.startsWith(`${prefix}/`)
  );
}

export function isNavItemActive(item, pathname) {
  if (!item || !pathname) return false;
  if (Array.isArray(item.matchPaths)) {
    return matchesPathPrefixes(item.matchPaths, pathname);
  }
  return item.end
    ? pathname === item.to
    : pathname === item.to || pathname.startsWith(`${item.to}/`);
}

export function isChildNavActive(child, pathname) {
  return isNavItemActive(child, pathname);
}

/**
 * Return keys of parent nav items that should be auto-expanded for the given pathname.
 */
export function getExpandedParentKeys(pathname) {
  if (!pathname) return [];
  return PRIMARY_NAV_ITEMS.filter(
    (item) => Array.isArray(item.children) && isNavItemActive(item, pathname)
  ).map((item) => item.key);
}
