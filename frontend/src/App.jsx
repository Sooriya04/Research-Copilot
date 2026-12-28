import React, { useEffect, Suspense, lazy } from 'react';
import { Routes, Route, useNavigate, useLocation, Navigate } from 'react-router-dom';
import { useApp } from './context/AppContext';
import Sidebar from './components/layout/Sidebar';
import TopHeader from './components/layout/TopHeader';
import { PRIMARY_SHORTCUT_ROUTES } from './components/layout/navConfig';
import CommandPaletteModal from './components/modals/CommandPaletteModal';
import PaperDetailModal from './components/modals/PaperDetailModal';
import CreateWorkspaceModal from './components/modals/CreateWorkspaceModal';
import ImportPaperModal from './components/modals/ImportPaperModal';

const OverviewView = lazy(() => import('./views/OverviewView'));
const LiteratureSearchView = lazy(() => import('./views/LiteratureSearchView'));
const LiteratureResultsView = lazy(() => import('./views/LiteratureResultsView'));
const KnowledgeGraphView = lazy(() => import('./views/KnowledgeGraphView'));
const LitGraphView = lazy(() => import('./views/LitGraphView'));
const PaperReaderView = lazy(() => import('./views/PaperReaderView'));
const ChatView = lazy(() => import('./views/ChatView'));
const CreateView = lazy(() => import('./views/CreateView'));
const BenchmarksView = lazy(() => import('./views/BenchmarksView'));
const ManuscriptView = lazy(() => import('./views/ManuscriptView'));
const WorkspacesView = lazy(() => import('./views/WorkspacesView'));
const LibraryView = lazy(() => import('./views/LibraryView'));
const SettingsView = lazy(() => import('./views/SettingsView'));
const NoveltyStudioView = lazy(() => import('./views/NoveltyStudioView'));
const PaperComparisonView = lazy(() => import('./views/PaperComparisonView'));
const ResearchAnalysisView = lazy(() => import('./views/ResearchAnalysisView'));
const AnalysisView = lazy(() => import('./views/AnalysisView'));
const ResearchIdeasView = lazy(() => import('./views/ResearchIdeasView'));

class AppErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, errorMessage: '' };
  }
  static getDerivedStateFromError(err) {
    return { hasError: true, errorMessage: err?.message || '' };
  }
  componentDidCatch(err) {
    console.error('[AppErrorBoundary]', err);
  }
  render() {
    if (this.state.hasError) {
      return (
        <div style={{ padding: '48px 24px', textAlign: 'center', color: 'var(--text-primary)' }}>
          <h2 style={{ marginBottom: 8 }}>Something went wrong</h2>
          <p style={{ color: 'var(--text-muted)', marginBottom: 16 }}>
            {this.state.errorMessage || 'This page hit an unexpected error. Reload to continue.'}
          </p>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => window.location.reload()}
          >
            Reload page
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

export default function App() {
  const navigate = useNavigate();
  const location = useLocation();
  const { mobileSidebarOpen, setMobileSidebarOpen, isImportModalOpen, closeImportModal } = useApp();

  const isReaderRoute = location.pathname === '/pdf-inspector';

  // Numeric shortcuts 1-5 aligned with PRIMARY_NAV_ITEMS (Home, Discover, Library, Research Chat, Research Analysis)
  useEffect(() => {
    const handleNumberShortcuts = (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const active = document.activeElement;
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(active?.tagName) || active?.isContentEditable) return;
      const idx = ['1', '2', '3', '4', '5'].indexOf(e.key);
      if (idx !== -1 && PRIMARY_SHORTCUT_ROUTES[idx]) {
        navigate(PRIMARY_SHORTCUT_ROUTES[idx]);
      }
    };
    window.addEventListener('keydown', handleNumberShortcuts);
    return () => window.removeEventListener('keydown', handleNumberShortcuts);
  }, [navigate]);

  return (
    <div className="app-layout">
      {mobileSidebarOpen && (
        <div
          className="sidebar-backdrop"
          onClick={() => setMobileSidebarOpen(false)}
        />
      )}
      <Sidebar />
      <main className="main-content">
        {!isReaderRoute && <TopHeader />}
        <div className={`content-body ${isReaderRoute ? 'reader-body' : ''}`}>
          <AppErrorBoundary key={location.pathname}>
          <Suspense fallback={<div className="view-loader-fallback" style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%', minHeight: '320px', color: '#94a3b8', fontSize: '14px' }}>Loading...</div>}>
            <Routes>
              <Route path="/" element={<OverviewView />} />
              <Route path="/overview" element={<OverviewView />} />
              <Route path="/workspaces" element={<WorkspacesView />} />
              <Route path="/library" element={<LibraryView />} />
              <Route path="/create" element={<CreateView />} />
              <Route path="/chat" element={<ChatView />} />
              <Route path="/search" element={<LiteratureSearchView />} />
              <Route path="/search-results" element={<LiteratureResultsView />} />
              <Route path="/knowledge-graph" element={<KnowledgeGraphView />} />
              <Route path="/compare" element={<PaperComparisonView />} />
              <Route path="/matrix" element={<PaperComparisonView />} />
              <Route path="/paper-comparison" element={<PaperComparisonView />} />
              <Route path="/novelty" element={<ResearchAnalysisView />} />
              <Route path="/analysis" element={<AnalysisView />} />
              <Route path="/ideas" element={<ResearchIdeasView />} />
              <Route path="/novelty-studio" element={<NoveltyStudioView />} />
              <Route path="/litgraph" element={<LitGraphView />} />
              <Route path="/pdf-inspector" element={<PaperReaderView />} />
              <Route path="/experiment-studio" element={<BenchmarksView />} />
              <Route path="/manuscript" element={<ManuscriptView />} />
              <Route path="/research-gaps" element={<Navigate to="/novelty?mechanism=gap_realization" replace />} />
              <Route path="/settings" element={<SettingsView />} />
              <Route path="*" element={<OverviewView />} />
            </Routes>
          </Suspense>
          </AppErrorBoundary>
        </div>
      </main>

      <CommandPaletteModal />
      <PaperDetailModal />
      <CreateWorkspaceModal />
      <ImportPaperModal isOpen={isImportModalOpen} onClose={closeImportModal} />
    </div>
  );
}
