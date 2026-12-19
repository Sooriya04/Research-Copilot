import React, { Suspense, lazy } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  FlaskConical,
  Columns3,
  Lightbulb,
  Network,
  BarChart3,
  FileEdit,
  X,
  Search,
  Library,
  FileText,
  ExternalLink,
  Layers,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { MAX_SELECTED_PAPERS, getPaperIdentity } from '../utils/researchState';

const PaperComparisonView = lazy(() => import('./PaperComparisonView'));
const NoveltyStudioView = lazy(() => import('./NoveltyStudioView'));
const KnowledgeGraphView = lazy(() => import('./KnowledgeGraphView'));
const BenchmarksView = lazy(() => import('./BenchmarksView'));
const ManuscriptView = lazy(() => import('./ManuscriptView'));

export const ANALYSIS_TABS = [
  {
    key: 'novelty',
    label: 'Research Gaps & Novelty',
    legacyPath: '/novelty-studio',
    icon: Lightbulb,
  },
  {
    key: 'compare',
    label: 'Paper Comparison',
    legacyPath: '/compare',
    icon: Columns3,
  },
  {
    key: 'graph',
    label: 'Knowledge Graph',
    legacyPath: '/knowledge-graph',
    icon: Network,
  },
  {
    key: 'benchmarks',
    label: 'Benchmarks & Experiment Studio',
    legacyPath: '/experiment-studio',
    icon: BarChart3,
  },
  {
    key: 'manuscript',
    label: 'Manuscript',
    legacyPath: '/manuscript',
    icon: FileEdit,
    badge: 'Placeholder',
  },
];

export default function ResearchAnalysisView() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const {
    selectedPapers,
    removeSelectedPaper,
    clearSelectedPapers,
    openPaperModal,
    setActiveReaderPaper,
    activeWorkspace,
  } = useApp();

  const rawTab = searchParams.get('tab') || 'novelty';
  const activeTab = ANALYSIS_TABS.some((t) => t.key === rawTab) ? rawTab : 'novelty';
  const currentTabMeta = ANALYSIS_TABS.find((t) => t.key === activeTab) || ANALYSIS_TABS[0];

  const handleSelectTab = (tabKey) => {
    const next = new URLSearchParams(searchParams);
    next.set('tab', tabKey);
    setSearchParams(next, { replace: true });
  };

  const renderActiveModule = () => {
    switch (activeTab) {
      case 'compare':
        return <PaperComparisonView />;
      case 'graph':
        return <KnowledgeGraphView />;
      case 'benchmarks':
        return <BenchmarksView />;
      case 'manuscript':
        return <ManuscriptView />;
      case 'novelty':
      default:
        return <NoveltyStudioView />;
    }
  };

  return (
    <div id="view-research-analysis" className="view-container" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      {/* ── Compact Hub Header & Secondary Module Tabs ── */}
      <div
        style={{
          padding: '12px 16px',
          background: 'var(--bg-card)',
          border: '1px solid var(--border-subtle)',
          borderRadius: 'var(--radius-md)',
          display: 'flex',
          flexDirection: 'column',
          gap: 10,
        }}
      >
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <FlaskConical size={16} style={{ color: 'var(--accent-blue, #2563eb)' }} />
            <h1 style={{ fontSize: 16, fontWeight: 700, margin: 0, color: 'var(--text-primary)' }}>
              Research Analysis
            </h1>
            {activeWorkspace?.title && (
              <span className="badge badge-neutral" style={{ fontSize: 10.5 }}>
                {activeWorkspace.title}
              </span>
            )}
          </div>

          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => navigate(currentTabMeta.legacyPath)}
            style={{ fontSize: 11, display: 'inline-flex', alignItems: 'center', gap: 4 }}
            title={`Open ${currentTabMeta.label} at ${currentTabMeta.legacyPath}`}
          >
            <ExternalLink size={12} />
            <span>Open Standalone</span>
          </button>
        </div>

        {/* Shared Selected Paper Context Bar */}
        <div
          style={{
            padding: '8px 10px',
            background: 'var(--bg-subtle)',
            border: '1px solid var(--border-subtle)',
            borderRadius: 'var(--radius-sm, 6px)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 8,
            fontSize: 12,
          }}
        >
          {selectedPapers && selectedPapers.length > 0 ? (
            <>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', flex: 1 }}>
                <Layers size={13} style={{ color: 'var(--accent-blue, #2563eb)' }} />
                <span style={{ fontSize: 11.5, fontWeight: 600, color: 'var(--text-secondary)' }}>
                  Selected ({selectedPapers.length}/{MAX_SELECTED_PAPERS}):
                </span>
                {selectedPapers.map((paper) => {
                  const pId = getPaperIdentity(paper);
                  return (
                    <span
                      key={pId}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 4,
                        padding: '2px 8px',
                        borderRadius: 'var(--radius-pill)',
                        background: 'var(--bg-card)',
                        border: '1px solid var(--border-subtle)',
                        fontSize: 11,
                        color: 'var(--text-primary)',
                      }}
                    >
                      <button
                        type="button"
                        onClick={() => openPaperModal(paper)}
                        title="View paper details"
                        style={{
                          background: 'none',
                          border: 'none',
                          color: 'inherit',
                          cursor: 'pointer',
                          padding: 0,
                          fontSize: 11,
                          maxWidth: 180,
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {paper.title}
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setActiveReaderPaper(paper);
                          navigate(`/pdf-inspector?paper=${encodeURIComponent(pId)}`);
                        }}
                        title="Open in Paper Reader"
                        aria-label={`Open ${paper.title} in Paper Reader`}
                        style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 0, display: 'inline-flex' }}
                      >
                        <FileText size={11} />
                      </button>
                      <button
                        type="button"
                        onClick={() => removeSelectedPaper(pId)}
                        title="Remove from selection"
                        aria-label={`Remove ${paper.title}`}
                        style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 0, display: 'inline-flex' }}
                      >
                        <X size={11} />
                      </button>
                    </span>
                  );
                })}
              </div>

              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={clearSelectedPapers}
                style={{ fontSize: 11, padding: '2px 8px', color: 'var(--text-muted)' }}
              >
                Clear
              </button>
            </>
          ) : (
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, width: '100%' }}>
              <span style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                No papers selected (0/{MAX_SELECTED_PAPERS}). Select papers from Discover or Library to carry them across analysis modules.
              </span>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => navigate('/search')}
                  style={{ fontSize: 11, padding: '3px 9px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
                >
                  <Search size={11} />
                  <span>Discover Papers</span>
                </button>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => navigate('/library')}
                  style={{ fontSize: 11, padding: '3px 9px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
                >
                  <Library size={11} />
                  <span>Library</span>
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Module Sub-Navigation Tabs */}
        <div role="tablist" aria-label="Research analysis modules" style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {ANALYSIS_TABS.map((tab) => {
            const Icon = tab.icon;
            const active = activeTab === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={active}
                className={`btn btn-sm ${active ? 'btn-primary' : 'btn-secondary'}`}
                onClick={() => handleSelectTab(tab.key)}
                style={{ fontSize: 11.5, display: 'inline-flex', alignItems: 'center', gap: 5 }}
              >
                <Icon size={13} />
                <span>{tab.label}</span>
                {tab.badge && (
                  <span style={{ fontSize: 9.5, opacity: 0.75 }}>({tab.badge})</span>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* ── Active Analysis Module (Lazy-loaded, zero duplication) ── */}
      <Suspense
        fallback={
          <div style={{ padding: 32, textAlign: 'center', color: 'var(--text-muted)', fontSize: 13 }}>
            Loading {currentTabMeta.label}...
          </div>
        }
      >
        {renderActiveModule()}
      </Suspense>
    </div>
  );
}
