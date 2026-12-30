import React, { useState, useEffect, useMemo, useRef, useCallback, memo } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Play,
  Square,
  RotateCcw,
  Trash2,
  Copy,
  Check,
  Download,
  AlertTriangle,
  ChevronLeft,
  ChevronRight,
  ChevronDown,
  MoreHorizontal,
  X,
  Settings,
  ArrowRight,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { getPaperIdentity } from '../utils/researchState';
import { useIngestStatus } from '../components/chat/ingestStatus';
import MarkdownRenderer from '../components/common/MarkdownRenderer';
import '../styles/analysis.css';
import {
  ANALYSIS_FIELDS,
  ANALYSIS_FIELD_KEYS,
  getStoredChatProviderSelection,
  getAdjacentFieldKey,
  getAdjacentPaperId,
  getCellViewModel,
  shouldShowStaleNudge,
  applyAnalysisSseEvent,
  fetchPapersAnalysis,
  deletePaperAnalysis,
  consumeAnalysisSseStream,
  runConcurrentAnalysis,
  formatAnalysisTimingSummary,
  trapDrawerTabFocus,
  exportAnalysisToMarkdown,
  loadAnalysisViewMode,
  saveAnalysisViewMode,
  resolveEffectiveViewMode,
  getPaperMenuActions,
  buildCompareGrid,
} from '../utils/paperAnalysis';

const CompareCell = memo(function CompareCell({
  paperId,
  fieldKey,
  rowIdx,
  colIdx,
  vm,
  isAbstract,
  isStale,
  analysisAvailable,
  running,
  onOpenDrawer,
  onRetry,
  onArrowNav,
}) {
  return (
    <td className="analysis-td-cell">
      <div
        role="button"
        tabIndex={rowIdx === 0 && colIdx === 0 ? 0 : -1}
        data-grid-row={rowIdx}
        data-grid-col={colIdx}
        onClick={(e) => onOpenDrawer(paperId, fieldKey, e.currentTarget)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onOpenDrawer(paperId, fieldKey, e.currentTarget);
          } else if (e.key === 'ArrowRight' || e.key === 'ArrowLeft' || e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            onArrowNav(rowIdx, colIdx, e.key);
          }
        }}
        className="analysis-cell-btn"
      >
        {(isAbstract || isStale) && (
          <div className="analysis-cell-tags">
            {isAbstract && (
              <span
                className="analysis-cell-abstract-tag"
                title="Based on the abstract only"
              >
                abstract
              </span>
            )}
            {isStale && (
              <span
                className="analysis-cell-stale-dot"
                title="Re-analyze with full text available"
                aria-label="Re-analyze with full text available"
              />
            )}
          </div>
        )}

        {vm.kind === 'pending' && (
          <div className="analysis-skeleton-stack" aria-label="Analyzing…">
            <div className="analysis-skeleton-line" />
            <div className="analysis-skeleton-line" />
            <div className="analysis-skeleton-line short" />
          </div>
        )}

        {vm.kind === 'empty' && (
          <div className="analysis-cell-empty">
            <span>—</span>
            <span className="analysis-cell-hover-hint">Analyze</span>
          </div>
        )}

        {vm.kind === 'failed' && (
          <div className="analysis-cell-failed">
            <div className="analysis-cell-failed-row">
              <AlertTriangle size={12} aria-hidden="true" />
              <span>{vm.text}</span>
            </div>
            <button
              type="button"
              disabled={!analysisAvailable || running}
              onClick={(e) => {
                e.stopPropagation();
                onRetry(paperId, fieldKey);
              }}
              className="analysis-retry-btn"
            >
              Retry
            </button>
          </div>
        )}

        {vm.kind === 'done' && (
          <>
            <div className="analysis-cell-summary">{vm.text}</div>
            <span className="analysis-cell-hover-hint">View details</span>
          </>
        )}
      </div>
    </td>
  );
});

function PaperHeaderMenu({
  paperId,
  title,
  hasRow,
  running,
  analysisAvailable,
  canRemove,
  open,
  onToggle,
  onClose,
  onAction,
}) {
  const menuRef = useRef(null);
  const actions = getPaperMenuActions({ hasRow, running, analysisAvailable, canRemove });

  useEffect(() => {
    if (!open) return;
    const onOutside = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) onClose();
    };
    const onEsc = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('mousedown', onOutside);
    document.addEventListener('keydown', onEsc);
    return () => {
      document.removeEventListener('mousedown', onOutside);
      document.removeEventListener('keydown', onEsc);
    };
  }, [open, onClose]);

  return (
    <div className="analysis-menu-anchor" ref={menuRef}>
      <button
        type="button"
        className="analysis-paper-menu-btn"
        aria-label={`Actions for ${title}`}
        aria-expanded={open}
        aria-haspopup="menu"
        onClick={onToggle}
      >
        <MoreHorizontal size={15} />
      </button>
      {open && (
        <div className="analysis-menu" role="menu">
          {actions.map((act) => (
            <button
              key={act.key}
              type="button"
              role="menuitem"
              disabled={act.disabled}
              className={`analysis-menu-item ${act.key === 'delete' ? 'analysis-menu-item--danger' : ''}`}
              onClick={() => {
                onClose();
                onAction(paperId, act.key);
              }}
            >
              {act.key === 'analyze' && <Play size={12} />}
              {act.key === 'reanalyze' && <RotateCcw size={12} />}
              {act.key === 'delete' && <Trash2 size={12} />}
              {act.key === 'remove' && <X size={12} />}
              <span>{act.label}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export default function AnalysisView() {
  const navigate = useNavigate();
  const { selectedPapers = [], removeSelectedPaper, activeWorkspace, navigateToCitation } = useApp();
  const activeWsId = activeWorkspace?.id || null;

  const [analysisAvailable, setAnalysisAvailable] = useState(true);
  const [resultsMap, setResultsMap] = useState({});
  const [pendingMap, setPendingMap] = useState({}); // { [paperId]: Set<fieldKey> }
  const [paperProgressMap, setPaperProgressMap] = useState({}); // { [paperId]: { done, total } }
  const [rowErrors, setRowErrors] = useState({}); // { [paperId]: { code, message } }
  const [fatalError, setFatalError] = useState(null);
  const [statusLine, setStatusLine] = useState('');
  const [runSummary, setRunSummary] = useState(null); // { text, tooltip } | null
  const [globalProgress, setGlobalProgress] = useState(null); // { current, total }
  const [running, setRunning] = useState(false);
  const [copiedKey, setCopiedKey] = useState('');
  const [drawer, setDrawer] = useState(null); // { paperId, fieldKey }
  const [openMenuPaperId, setOpenMenuPaperId] = useState(null);
  const [exportMenuOpen, setExportMenuOpen] = useState(false);
  const [savedViewMode, setSavedViewMode] = useState(() => loadAnalysisViewMode());
  const [selectedByPaperId, setSelectedByPaperId] = useState('');
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth < 768 : false
  );

  const abortRef = useRef(null);
  const lastTriggerRef = useRef(null);
  const drawerRef = useRef(null);
  const drawerCloseRef = useRef(null);
  const exportMenuRef = useRef(null);
  const tableRef = useRef(null);
  const [providerSel, setProviderSel] = useState(() => getStoredChatProviderSelection());

  const effectiveViewMode = resolveEffectiveViewMode(savedViewMode, isMobile);

  const paperIds = useMemo(
    () =>
      (Array.isArray(selectedPapers) ? selectedPapers.slice(0, 10) : [])
        .map((p) => getPaperIdentity(p))
        .filter(Boolean),
    [selectedPapers]
  );
  const ingestStatusMap = useIngestStatus(paperIds);

  const grid = useMemo(
    () => buildCompareGrid(selectedPapers, resultsMap, pendingMap, ingestStatusMap),
    [selectedPapers, resultsMap, pendingMap, ingestStatusMap]
  );
  const visibleColumns = grid.columns;
  const visiblePaperIds = useMemo(() => visibleColumns.map((c) => c.paperId), [visibleColumns]);
  const visiblePapers = useMemo(() => visibleColumns.map((c) => c.paper), [visibleColumns]);

  useEffect(() => {
    if (!visiblePaperIds.length) {
      setSelectedByPaperId('');
    } else if (!visiblePaperIds.includes(selectedByPaperId)) {
      setSelectedByPaperId(visiblePaperIds[0]);
    }
  }, [visiblePaperIds, selectedByPaperId]);

  useEffect(() => {
    const onResize = () => setIsMobile(window.innerWidth < 768);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    const onStorage = (e) => {
      if (!e || e.key === null || e.key === 'rc_chat_provider' || e.key === 'rc_chat_model') {
        setProviderSel(getStoredChatProviderSelection());
      }
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);

  useEffect(() => {
    if (!exportMenuOpen) return;
    const onOutside = (e) => {
      if (exportMenuRef.current && !exportMenuRef.current.contains(e.target)) setExportMenuOpen(false);
    };
    const onEsc = (e) => {
      if (e.key === 'Escape') setExportMenuOpen(false);
    };
    document.addEventListener('mousedown', onOutside);
    document.addEventListener('keydown', onEsc);
    return () => {
      document.removeEventListener('mousedown', onOutside);
      document.removeEventListener('keydown', onEsc);
    };
  }, [exportMenuOpen]);

  // Load stored analyses without calling LLM
  useEffect(() => {
    let active = true;
    if (visiblePaperIds.length === 0) {
      setResultsMap({});
      return () => { active = false; };
    }
    fetchPapersAnalysis(visiblePaperIds, { workspaceId: activeWsId }).then(({ available, results }) => {
      if (!active) return;
      setAnalysisAvailable(available);
      if (!available) return;
      const next = {};
      for (const r of results) {
        if (r.paperId) next[r.paperId] = r;
      }
      setResultsMap(next);
    });
    return () => { active = false; };
  }, [visiblePaperIds.join(','), activeWsId]);

  // Drawer Esc close + focus trap + field/paper arrows
  useEffect(() => {
    if (!drawer) return;
    drawerCloseRef.current?.focus();
    const onKey = (e) => {
      if (e.key === 'Escape') {
        setDrawer(null);
        lastTriggerRef.current?.focus?.();
      } else if (e.key === 'Tab') {
        trapDrawerTabFocus(drawerRef.current, e);
      } else if (e.key === 'ArrowLeft') {
        const prevPaper = getAdjacentPaperId(visiblePaperIds, drawer.paperId, -1);
        if (prevPaper) setDrawer({ ...drawer, paperId: prevPaper });
      } else if (e.key === 'ArrowRight') {
        const nextPaper = getAdjacentPaperId(visiblePaperIds, drawer.paperId, 1);
        if (nextPaper) setDrawer({ ...drawer, paperId: nextPaper });
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [drawer, visiblePaperIds]);

  const setPendingFields = useCallback((pid, keys) => {
    setPendingMap((prev) => ({
      ...prev,
      [pid]: keys && keys.length > 0 ? new Set(keys) : new Set(),
    }));
  }, []);

  const clearPendingField = useCallback((pid, key) => {
    setPendingMap((prev) => {
      const cur = prev[pid];
      if (!cur || !cur.has(key)) return prev;
      const nextSet = new Set(cur);
      nextSet.delete(key);
      return { ...prev, [pid]: nextSet };
    });
  }, []);

  const runOnePaper = useCallback(
    async (pid, { fields = ANALYSIS_FIELD_KEYS, force = false, signal } = {}) => {
      const latestProvider = getStoredChatProviderSelection();
      setProviderSel(latestProvider);
      const body = { force };
      if (fields && fields.length < ANALYSIS_FIELD_KEYS.length) body.fields = fields;
      if (latestProvider.provider) body.provider = latestProvider.provider;
      if (latestProvider.model) body.model = latestProvider.model;
      if (activeWsId) body.workspace_id = activeWsId;

      setRowErrors((prev) => {
        const copy = { ...prev };
        delete copy[pid];
        return copy;
      });
      setPendingFields(pid, fields);
      let completedFields = 0;
      let doneTimings = null;
      setPaperProgressMap((prev) => ({ ...prev, [pid]: { done: 0, total: fields.length } }));

      const res = await consumeAnalysisSseStream(pid, body, {
        signal,
        onEvent: (eventName, payload) => {
          if (eventName === 'status' && payload?.message) {
            setStatusLine(payload.message);
          } else if (eventName === 'field' && payload?.key) {
            completedFields += 1;
            setPaperProgressMap((prev) => ({
              ...prev,
              [pid]: { done: completedFields, total: fields.length },
            }));
            clearPendingField(pid, payload.key);
            setResultsMap((prev) => ({
              ...prev,
              [pid]: applyAnalysisSseEvent(prev[pid] || { paperId: pid, fields: {} }, eventName, payload),
            }));
          } else if (eventName === 'done') {
            if (payload?.timings && typeof payload.timings === 'object') {
              doneTimings = payload.timings;
            }
            setResultsMap((prev) => ({
              ...prev,
              [pid]: applyAnalysisSseEvent(prev[pid] || { paperId: pid, fields: {} }, eventName, payload),
            }));
          }
        },
      });

      setPendingFields(pid, []);
      setPaperProgressMap((prev) => {
        const copy = { ...prev };
        delete copy[pid];
        return copy;
      });
      if (res?.error) {
        if (res.error.fatal) {
          setFatalError(res.error);
        } else {
          setRowErrors((prev) => ({ ...prev, [pid]: res.error }));
        }
      }
      return { ...res, timings: doneTimings };
    },
    [activeWsId, setPendingFields, clearPendingField]
  );

  const pendingTargets = useMemo(
    () =>
      visiblePaperIds.filter((pid) => {
        const row = resultsMap[pid];
        if (!row) return true;
        const ingestState = ingestStatusMap instanceof Map ? ingestStatusMap.get(pid)?.state : null;
        if (shouldShowStaleNudge(row, ingestState)) return true;
        return ANALYSIS_FIELD_KEYS.some((k) => !row.fields?.[k] || row.fields[k].status !== 'done');
      }),
    [visiblePaperIds, resultsMap, ingestStatusMap]
  );
  const allAlreadyDone = visiblePaperIds.length > 0 && pendingTargets.length === 0;

  const handleAnalyzeAll = async () => {
    if (!analysisAvailable || running) return;
    const isForceReanalyze = pendingTargets.length === 0;
    const targets = isForceReanalyze ? visiblePaperIds : pendingTargets;
    if (targets.length === 0) return;

    setFatalError(null);
    setRunSummary(null);
    setRunning(true);
    setGlobalProgress({ current: 0, total: targets.length });
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const t0 = performance.now();
    let startedCount = 0;
    let finishedCount = 0;
    const timingEntries = [];
    try {
      await runConcurrentAnalysis(targets, {
        concurrency: 3,
        signal: ctrl.signal,
        runOne: (pid, opts) => runOnePaper(pid, { force: isForceReanalyze, ...opts }),
        onPaperStart: (pid) => {
          startedCount += 1;
          const col = visibleColumns.find((c) => c.paperId === pid);
          setStatusLine(`Analyzing ${startedCount} of ${targets.length} papers — ${col?.title || pid}`);
        },
        onPaperEnd: (pid, res) => {
          finishedCount += 1;
          setGlobalProgress({ current: finishedCount, total: targets.length });
          if (!res?.aborted && !res?.error) {
            const col = visibleColumns.find((c) => c.paperId === pid);
            timingEntries.push({
              paperId: pid,
              title: col?.title || pid,
              timings: res?.timings || null,
            });
          }
        },
      });
      if (timingEntries.length > 0 && !ctrl.signal.aborted) {
        setRunSummary(formatAnalysisTimingSummary(timingEntries, performance.now() - t0));
      }
    } finally {
      abortRef.current = null;
      setRunning(false);
      setGlobalProgress(null);
      setStatusLine('');
    }
  };

  const handleRunSingle = useCallback(
    async (pid, { fields = ANALYSIS_FIELD_KEYS, force = false } = {}) => {
      if (!analysisAvailable || running) return;
      setFatalError(null);
      setRunning(true);
      setGlobalProgress({ current: 1, total: 1 });
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      try {
        await runOnePaper(pid, { fields, force, signal: ctrl.signal });
      } finally {
        abortRef.current = null;
        setRunning(false);
        setGlobalProgress(null);
        setStatusLine('');
      }
    },
    [analysisAvailable, running, runOnePaper]
  );

  const handleStop = () => abortRef.current?.abort();

  const handleDeleteRow = async (pid) => {
    const res = await deletePaperAnalysis(pid, { workspaceId: activeWsId });
    if (res.ok) {
      setResultsMap((prev) => {
        const copy = { ...prev };
        delete copy[pid];
        return copy;
      });
      setRowErrors((prev) => {
        const copy = { ...prev };
        delete copy[pid];
        return copy;
      });
      if (drawer?.paperId === pid) setDrawer(null);
    }
  };

  const handlePaperMenuAction = (pid, actionKey) => {
    if (actionKey === 'analyze') handleRunSingle(pid, { force: false });
    else if (actionKey === 'reanalyze') handleRunSingle(pid, { force: true });
    else if (actionKey === 'delete') handleDeleteRow(pid);
    else if (actionKey === 'remove') removeSelectedPaper?.(pid);
  };

  const hasAnyAnalyzed = useMemo(
    () =>
      Object.values(resultsMap).some((r) =>
        ANALYSIS_FIELD_KEYS.some((k) => r?.fields?.[k]?.status === 'done')
      ),
    [resultsMap]
  );

  const copyText = async (text, tag) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(tag);
      setTimeout(() => setCopiedKey(''), 1800);
    } catch {
      // Clipboard unavailable
    }
  };

  const handleCopyMarkdown = () => {
    copyText(exportAnalysisToMarkdown(visiblePapers, resultsMap), 'md');
  };

  const handleDownloadMarkdown = () => {
    const md = exportAnalysisToMarkdown(visiblePapers, resultsMap);
    const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'paper-analysis.md';
    a.click();
    URL.revokeObjectURL(url);
  };

  const openCellDrawer = useCallback((paperId, fieldKey, triggerEl) => {
    lastTriggerRef.current = triggerEl || null;
    setDrawer({ paperId, fieldKey });
  }, []);

  const handleCellRetry = useCallback(
    (paperId, fieldKey) => handleRunSingle(paperId, { fields: [fieldKey], force: true }),
    [handleRunSingle]
  );

  const handleGridArrowNav = useCallback(
    (rowIdx, colIdx, key) => {
      const nextRow = key === 'ArrowDown' ? rowIdx + 1 : key === 'ArrowUp' ? rowIdx - 1 : rowIdx;
      const nextCol = key === 'ArrowRight' ? colIdx + 1 : key === 'ArrowLeft' ? colIdx - 1 : colIdx;
      if (nextRow < 0 || nextRow >= ANALYSIS_FIELDS.length || nextCol < 0 || nextCol >= visibleColumns.length) return;
      const target = tableRef.current?.querySelector(
        `[data-grid-row="${nextRow}"][data-grid-col="${nextCol}"]`
      );
      if (target) target.focus();
    },
    [visibleColumns.length]
  );

  const handleToggleView = (mode) => {
    setSavedViewMode(saveAnalysisViewMode(mode));
  };

  const activeCol = drawer ? visibleColumns.find((c) => c.paperId === drawer.paperId) || null : null;
  const activeFieldMeta = drawer ? ANALYSIS_FIELDS.find((f) => f.key === drawer.fieldKey) || null : null;
  const activeCell = drawer ? resultsMap[drawer.paperId]?.fields?.[drawer.fieldKey] || null : null;

  const byPaperCol =
    visibleColumns.find((c) => c.paperId === selectedByPaperId) || visibleColumns[0] || null;

  if (visibleColumns.length === 0) {
    return (
      <div className="analysis-empty">
        <h2 className="analysis-empty-title">Paper Analysis</h2>
        <p className="analysis-empty-subtitle">
          Select papers in Discover or Workspaces to analyze them.
        </p>
        <button type="button" className="btn btn-primary" onClick={() => navigate('/workspaces')}>
          Go to Workspaces <ArrowRight size={14} className="analysis-icon-trailing" />
        </button>
      </div>
    );
  }

  return (
    <div className={`analysis-page ${drawer ? 'analysis-page--drawer-open' : ''}`}>
      {/* Toolbar */}
      <div className="analysis-toolbar">
        <div className="analysis-heading">
          <h1 className="analysis-title">Paper Analysis</h1>
          <div className="analysis-subtitle-row">
            <span>Compare extracted findings across selected papers.</span>
            <button
              type="button"
              className="analysis-provider-pill"
              onClick={() => navigate('/chat')}
              title="Change provider or model in chat"
            >
              {providerSel.provider
                ? `Using ${providerSel.provider}${providerSel.model ? ` · ${providerSel.model}` : ''}`
                : 'Using default provider'}
            </button>
            {grid.overflowCount > 0 && (
              <span>Showing first 10 of {selectedPapers.length} papers</span>
            )}
            {!running && runSummary && (
              <span className="analysis-timing-summary" title={runSummary.tooltip || undefined}>
                {runSummary.text}
              </span>
            )}
          </div>
        </div>

        <div className="analysis-actions">
          {!isMobile && (
            <div className="analysis-segmented" role="tablist" aria-label="Analysis view mode">
              <button
                type="button"
                role="tab"
                aria-selected={effectiveViewMode === 'compare'}
                className={`analysis-segmented-btn ${effectiveViewMode === 'compare' ? 'is-active' : ''}`}
                onClick={() => handleToggleView('compare')}
              >
                Compare
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={effectiveViewMode === 'by_paper'}
                className={`analysis-segmented-btn ${effectiveViewMode === 'by_paper' ? 'is-active' : ''}`}
                onClick={() => handleToggleView('by_paper')}
              >
                By paper
              </button>
            </div>
          )}

          {running ? (
            <button type="button" className="btn btn-secondary" onClick={handleStop}>
              <Square size={13} className="analysis-icon-leading" /> Stop
            </button>
          ) : (
            <button
              type="button"
              className="btn btn-primary"
              disabled={!analysisAvailable}
              onClick={handleAnalyzeAll}
            >
              {allAlreadyDone ? (
                <>
                  <RotateCcw size={13} className="analysis-icon-leading" /> Re-analyze all
                </>
              ) : (
                <>
                  <Play size={13} className="analysis-icon-leading" /> Analyze all
                </>
              )}
            </button>
          )}

          <div className="analysis-menu-anchor" ref={exportMenuRef}>
            <button
              type="button"
              className="btn btn-secondary"
              disabled={!hasAnyAnalyzed}
              aria-expanded={exportMenuOpen}
              aria-haspopup="menu"
              onClick={() => setExportMenuOpen((v) => !v)}
            >
              <span>Export</span>
              <ChevronDown size={13} className="analysis-icon-trailing" />
            </button>
            {exportMenuOpen && (
              <div className="analysis-menu" role="menu">
                <button
                  type="button"
                  role="menuitem"
                  className="analysis-menu-item"
                  onClick={() => {
                    setExportMenuOpen(false);
                    handleCopyMarkdown();
                  }}
                >
                  {copiedKey === 'md' ? <Check size={13} /> : <Copy size={13} />}
                  <span>{copiedKey === 'md' ? 'Copied' : 'Copy as Markdown'}</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  className="analysis-menu-item"
                  onClick={() => {
                    setExportMenuOpen(false);
                    handleDownloadMarkdown();
                  }}
                >
                  <Download size={13} />
                  <span>Download .md</span>
                </button>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Global progress bar */}
      {running && (
        <div className="analysis-global-progress" aria-live="polite">
          <div className="analysis-progress-track">
            <div
              className="analysis-progress-fill"
              style={{
                width:
                  globalProgress && globalProgress.total > 0
                    ? `${Math.round((globalProgress.current / globalProgress.total) * 100)}%`
                    : '25%',
              }}
            />
          </div>
          {statusLine && <div className="analysis-status-line">{statusLine}</div>}
        </div>
      )}

      {!analysisAvailable && (
        <div role="alert" className="analysis-alert">
          Analysis isn&apos;t available on this backend.
        </div>
      )}

      {fatalError && (
        <div role="alert" className="analysis-alert analysis-alert--fatal">
          <span className="analysis-alert-msg">
            <AlertTriangle size={15} /> {fatalError.message}
          </span>
          <button type="button" className="btn btn-secondary" onClick={() => navigate('/settings')}>
            <Settings size={13} className="analysis-icon-leading" /> Configure providers
          </button>
        </div>
      )}

      {/* Main content: Transposed Compare OR By paper */}
      {effectiveViewMode === 'compare' ? (
        <div className="analysis-table-wrap">
          <table className="analysis-table" ref={tableRef}>
            <thead>
              <tr>
                <th scope="col" className="analysis-th-corner">Field</th>
                {visibleColumns.map((col) => {
                  const prog = paperProgressMap[col.paperId];
                  const rErr = rowErrors[col.paperId];
                  return (
                    <th key={col.paperId} scope="col" className="analysis-th-paper">
                      <div className="analysis-paper-head-row">
                        <div className="analysis-paper-title" title={col.title}>
                          {col.title}
                        </div>
                        <PaperHeaderMenu
                          paperId={col.paperId}
                          title={col.title}
                          hasRow={Boolean(col.row)}
                          running={running}
                          analysisAvailable={analysisAvailable}
                          canRemove={Boolean(removeSelectedPaper)}
                          open={openMenuPaperId === col.paperId}
                          onToggle={() =>
                            setOpenMenuPaperId((cur) => (cur === col.paperId ? null : col.paperId))
                          }
                          onClose={() => setOpenMenuPaperId(null)}
                          onAction={handlePaperMenuAction}
                        />
                      </div>
                      <div className="analysis-paper-meta">
                        <span
                          className={`analysis-status-dot analysis-status-dot--${col.statusDot.tone} ${col.statusDot.pulsing ? 'analysis-status-dot--pulse' : ''}`}
                          title={col.statusDot.label}
                          aria-label={col.statusDot.label}
                        />
                        {col.year && <span>{col.year}</span>}
                        {col.stale && (
                          <span
                            className="analysis-cell-stale-dot"
                            title="Re-analyze with full text available"
                            aria-label="Re-analyze with full text available"
                          />
                        )}
                      </div>
                      {prog && prog.total > 0 && (
                        <div className="analysis-paper-progress" aria-live="polite">
                          <span>{prog.done}/{prog.total}</span>
                          <div className="analysis-progress-track">
                            <div
                              className="analysis-progress-fill"
                              style={{ width: `${Math.round((prog.done / prog.total) * 100)}%` }}
                            />
                          </div>
                        </div>
                      )}
                      {rErr && (
                        <div className="analysis-row-error">
                          {rErr.message}
                          {rErr.code === 'paper_not_found' && (
                            <button
                              type="button"
                              onClick={() => removeSelectedPaper?.(col.paperId)}
                              className="analysis-row-remove-btn"
                            >
                              Remove
                            </button>
                          )}
                        </div>
                      )}
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {grid.rows.map((r, rowIdx) => (
                <tr key={r.field.key}>
                  <th scope="row" className="analysis-th-field">
                    <span className="analysis-field-num">{r.field.number}</span>
                    {r.field.title}
                  </th>
                  {r.cells.map((cellEntry, colIdx) => (
                    <CompareCell
                      key={`${cellEntry.paperId}:${cellEntry.fieldKey}`}
                      paperId={cellEntry.paperId}
                      fieldKey={cellEntry.fieldKey}
                      rowIdx={rowIdx}
                      colIdx={colIdx}
                      vm={cellEntry.vm}
                      isAbstract={cellEntry.isAbstract}
                      isStale={cellEntry.isStale}
                      analysisAvailable={analysisAvailable}
                      running={running}
                      onOpenDrawer={openCellDrawer}
                      onRetry={handleCellRetry}
                      onArrowNav={handleGridArrowNav}
                    />
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="analysis-bypaper">
          {visibleColumns.length <= 4 ? (
            <div className="analysis-bypaper-tabs" role="tablist" aria-label="Select paper">
              {visibleColumns.map((col) => (
                <button
                  key={col.paperId}
                  type="button"
                  role="tab"
                  aria-selected={byPaperCol?.paperId === col.paperId}
                  className={`analysis-bypaper-tab ${byPaperCol?.paperId === col.paperId ? 'is-active' : ''}`}
                  title={col.title}
                  onClick={() => setSelectedByPaperId(col.paperId)}
                >
                  {col.title}
                </button>
              ))}
            </div>
          ) : (
            <select
              className="analysis-bypaper-select"
              aria-label="Select paper"
              value={byPaperCol?.paperId || ''}
              onChange={(e) => setSelectedByPaperId(e.target.value)}
            >
              {visibleColumns.map((col) => (
                <option key={col.paperId} value={col.paperId}>
                  {col.title}
                </option>
              ))}
            </select>
          )}

          {byPaperCol && (
            <>
              <div className="analysis-bypaper-head">
                <h2 className="analysis-bypaper-title">{byPaperCol.title}</h2>
                <PaperHeaderMenu
                  paperId={byPaperCol.paperId}
                  title={byPaperCol.title}
                  hasRow={Boolean(byPaperCol.row)}
                  running={running}
                  analysisAvailable={analysisAvailable}
                  canRemove={Boolean(removeSelectedPaper)}
                  open={openMenuPaperId === byPaperCol.paperId}
                  onToggle={() =>
                    setOpenMenuPaperId((cur) => (cur === byPaperCol.paperId ? null : byPaperCol.paperId))
                  }
                  onClose={() => setOpenMenuPaperId(null)}
                  onAction={handlePaperMenuAction}
                />
              </div>

              <div className="analysis-bypaper-sections">
                {ANALYSIS_FIELDS.map((f) => {
                  const cell = byPaperCol.row?.fields?.[f.key] || null;
                  const vm = getCellViewModel(cell, pendingMap[byPaperCol.paperId]?.has(f.key));
                  const isAbs = cell?.evidenceLevel === 'abstract_only' || cell?.evidenceLevel === 'title_only';
                  return (
                    <details key={f.key} open className="analysis-section-card">
                      <summary className="analysis-section-summary">
                        <span>
                          <span className="analysis-field-num">{f.number}</span>
                          {f.title}
                        </span>
                        {isAbs && (
                          <span className="analysis-cell-abstract-tag" title="Based on the abstract only">
                            abstract
                          </span>
                        )}
                      </summary>
                      <div className="analysis-section-body">
                        {vm.kind === 'pending' && (
                          <div className="analysis-skeleton-stack">
                            <div className="analysis-skeleton-line" />
                            <div className="analysis-skeleton-line short" />
                          </div>
                        )}
                        {vm.kind === 'empty' && <div className="analysis-drawer-muted">— Not analyzed yet.</div>}
                        {vm.kind === 'failed' && (
                          <div className="analysis-cell-failed">
                            <div className="analysis-cell-failed-row">
                              <AlertTriangle size={12} /> {vm.text}
                            </div>
                            <button
                              type="button"
                              disabled={!analysisAvailable || running}
                              onClick={() => handleCellRetry(byPaperCol.paperId, f.key)}
                              className="analysis-retry-btn"
                            >
                              Retry
                            </button>
                          </div>
                        )}
                        {vm.kind === 'done' && (
                          <>
                            <p className="analysis-section-lead">{vm.text}</p>
                            {cell?.detail && (
                              <div className="analysis-section-detail">
                                <MarkdownRenderer
                                  content={cell.detail}
                                  onCitationClick={
                                    navigateToCitation
                                      ? (cit) =>
                                          navigateToCitation({
                                            paperId: byPaperCol.paperId,
                                            page: cit?.page,
                                            excerpt: cit?.excerpt,
                                          })
                                      : undefined
                                  }
                                />
                              </div>
                            )}
                          </>
                        )}
                      </div>
                    </details>
                  );
                })}
              </div>
            </>
          )}
        </div>
      )}

      {/* Right-side Detail Drawer */}
      {drawer && activeFieldMeta && (
        <>
          <div
            onClick={() => {
              setDrawer(null);
              lastTriggerRef.current?.focus?.();
            }}
            className="analysis-drawer-backdrop"
          />
          <aside
            ref={drawerRef}
            role="dialog"
            aria-modal="true"
            aria-label={`${activeFieldMeta.title} detail`}
            className="analysis-drawer"
          >
            <div className="analysis-drawer-header">
              <div>
                <div className="analysis-drawer-paper">{activeCol?.title || drawer.paperId}</div>
                <h2 className="analysis-drawer-title">
                  {activeFieldMeta.number}. {activeFieldMeta.title}
                </h2>
              </div>
              <button
                ref={drawerCloseRef}
                type="button"
                aria-label="Close detail drawer"
                onClick={() => {
                  setDrawer(null);
                  lastTriggerRef.current?.focus?.();
                }}
                className="analysis-drawer-close"
              >
                <X size={18} />
              </button>
            </div>

            {activeCell?.evidenceLevel === 'abstract_only' && (
              <div className="analysis-drawer-note">
                Based on abstract only (full text not indexed yet).
              </div>
            )}

            <div className="analysis-drawer-body">
              {activeCell?.status === 'done' && activeCell.detail ? (
                <MarkdownRenderer
                  content={activeCell.detail}
                  onCitationClick={
                    navigateToCitation
                      ? (cit) =>
                          navigateToCitation({
                            paperId: drawer.paperId,
                            page: cit?.page,
                            excerpt: cit?.excerpt,
                          })
                      : undefined
                  }
                />
              ) : activeCell?.status === 'failed' ? (
                <div className="analysis-drawer-error">
                  Failed: {activeCell.errorMessage || activeCell.errorCode}
                </div>
              ) : (
                <div className="analysis-drawer-muted">Not analyzed yet.</div>
              )}
            </div>

            {activeCell?.provider && (
              <div className="analysis-drawer-meta">
                {activeCell.provider}
                {activeCell.model ? ` · ${activeCell.model}` : ''}
              </div>
            )}

            {/* Same-field prev/next paper arrows */}
            {visiblePaperIds.length > 1 && (
              <div className="analysis-drawer-nav-bar">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={!getAdjacentPaperId(visiblePaperIds, drawer.paperId, -1)}
                  onClick={() => {
                    const prevPaper = getAdjacentPaperId(visiblePaperIds, drawer.paperId, -1);
                    if (prevPaper) setDrawer({ ...drawer, paperId: prevPaper });
                  }}
                >
                  <ChevronLeft size={13} /> Prev paper
                </button>
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={!getAdjacentPaperId(visiblePaperIds, drawer.paperId, 1)}
                  onClick={() => {
                    const nextPaper = getAdjacentPaperId(visiblePaperIds, drawer.paperId, 1);
                    if (nextPaper) setDrawer({ ...drawer, paperId: nextPaper });
                  }}
                >
                  Next paper <ChevronRight size={13} />
                </button>
              </div>
            )}

            <div className="analysis-drawer-footer">
              <div className="analysis-drawer-btn-group">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={!getAdjacentFieldKey(drawer.fieldKey, -1)}
                  onClick={() => {
                    const prev = getAdjacentFieldKey(drawer.fieldKey, -1);
                    if (prev) setDrawer({ ...drawer, fieldKey: prev });
                  }}
                >
                  <ChevronLeft size={14} /> Prev field
                </button>
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={!getAdjacentFieldKey(drawer.fieldKey, 1)}
                  onClick={() => {
                    const next = getAdjacentFieldKey(drawer.fieldKey, 1);
                    if (next) setDrawer({ ...drawer, fieldKey: next });
                  }}
                >
                  Next field <ChevronRight size={14} />
                </button>
              </div>
              <div className="analysis-drawer-btn-group">
                {activeCell?.detail && (
                  <button
                    type="button"
                    className="btn btn-secondary"
                    aria-label="Copy field detail"
                    onClick={() => copyText(activeCell.detail, 'cell')}
                  >
                    {copiedKey === 'cell' ? <Check size={13} /> : <Copy size={13} />}
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={!analysisAvailable || running}
                  onClick={() => handleRunSingle(drawer.paperId, { fields: [drawer.fieldKey], force: true })}
                >
                  <RotateCcw size={13} className="analysis-icon-leading" /> Re-analyze
                </button>
              </div>
            </div>
          </aside>
        </>
      )}
    </div>
  );
}
