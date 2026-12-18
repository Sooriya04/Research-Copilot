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
  },
  {
    key: 'library',
    to: '/workspaces',
    label: 'Library',
    matchPaths: ['/workspaces', '/create', '/library', '/pdf-inspector'],
  },
  {
    key: 'chat',
    to: '/chat',
    label: 'Research Chat',
    matchPaths: ['/chat'],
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
      '/analysis',
    ],
  },
];

export function isNavItemActive(item, pathname) {
  if (!item || !pathname) return false;
  if (Array.isArray(item.matchPaths)) {
    return item.matchPaths.some((prefix) =>
      prefix === '/'
        ? pathname === '/'
        : pathname === prefix || pathname.startsWith(`${prefix}/`)
    );
  }
  return item.end
    ? pathname === item.to
    : pathname === item.to || pathname.startsWith(`${item.to}/`);
}
