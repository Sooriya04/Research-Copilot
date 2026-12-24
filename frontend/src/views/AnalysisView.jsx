import React, { useState, useEffect, useMemo, useRef, useCallback } from 'react';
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
  X,
  Settings,
  ArrowRight,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { getPaperIdentity } from '../utils/researchState';
import { useIngestStatus } from '../components/chat/ingestStatus';
import PaperStatusBadge from '../components/chat/PaperStatusBadge';
import MarkdownRenderer from '../components/common/MarkdownRenderer';
import '../styles/analysis.css';
import {
  ANALYSIS_FIELDS,
  ANALYSIS_FIELD_KEYS,
  capAnalysisPapers,
  getStoredChatProviderSelection,
  getAdjacentFieldKey,
  getCellViewModel,
  shouldShowStaleNudge,
  applyAnalysisSseEvent,
  fetchPapersAnalysis,
  deletePaperAnalysis,
  consumeAnalysisSseStream,
  runSequentialAnalysis,
  trapDrawerTabFocus,
  exportAnalysisToMarkdown,
} from '../utils/paperAnalysis';

export default function AnalysisView() {
  const navigate = useNavigate();
  const { selectedPapers = [], removeSelectedPaper, activeWorkspace, navigateToCitation } = useApp();
  const activeWsId = activeWorkspace?.id || null;

  const { visible: visiblePapers, overflowCount } = useMemo(
    () => capAnalysisPapers(selectedPapers),
    [selectedPapers]
  );
  const paperIds = useMemo(
    () => visiblePapers.map((p) => getPaperIdentity(p)).filter(Boolean),
    [visiblePapers]
  );
  const ingestStatusMap = useIngestStatus(paperIds);

  const [analysisAvailable, setAnalysisAvailable] = useState(true);
  const [resultsMap, setResultsMap] = useState({});
  const [pendingMap, setPendingMap] = useState({}); // { [paperId]: Set<fieldKey> }
  const [rowErrors, setRowErrors] = useState({}); // { [paperId]: { code, message } }
  const [fatalError, setFatalError] = useState(null);
  const [statusLine, setStatusLine] = useState('');
  const [running, setRunning] = useState(false);
  const [copiedKey, setCopiedKey] = useState('');
  const [drawer, setDrawer] = useState(null); // { paperId, fieldKey }
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth < 768 : false
  );

  const abortRef = useRef(null);
  const lastTriggerRef = useRef(null);
  const drawerRef = useRef(null);
  const drawerCloseRef = useRef(null);
  const [providerSel, setProviderSel] = useState(() => getStoredChatProviderSelection());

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

  // Load stored analyses without calling LLM
  useEffect(() => {
    let active = true;
    if (paperIds.length === 0) {
      setResultsMap({});
      return () => { active = false; };
    }
    fetchPapersAnalysis(paperIds, { workspaceId: activeWsId }).then(({ available, results }) => {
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
  }, [paperIds.join(','), activeWsId]);

  // Drawer Esc close + focus restore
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
        const prev = getAdjacentFieldKey(drawer.fieldKey, -1);
        if (prev) setDrawer({ ...drawer, fieldKey: prev });
      } else if (e.key === 'ArrowRight') {
        const next = getAdjacentFieldKey(drawer.fieldKey, 1);
        if (next) setDrawer({ ...drawer, fieldKey: next });
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [drawer]);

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

      const res = await consumeAnalysisSseStream(pid, body, {
        signal,
        onEvent: (eventName, payload) => {
          if (eventName === 'status' && payload?.message) {
            setStatusLine(payload.message);
          } else if (eventName === 'field' && payload?.key) {
            clearPendingField(pid, payload.key);
            setResultsMap((prev) => ({
              ...prev,
              [pid]: applyAnalysisSseEvent(prev[pid] || { paperId: pid, fields: {} }, eventName, payload),
            }));
          } else if (eventName === 'done') {
            setResultsMap((prev) => ({
              ...prev,
              [pid]: applyAnalysisSseEvent(prev[pid] || { paperId: pid, fields: {} }, eventName, payload),
            }));
          }
        },
      });

      setPendingFields(pid, []);
      if (res?.error) {
        if (res.error.fatal) {
          setFatalError(res.error);
        } else {
          setRowErrors((prev) => ({ ...prev, [pid]: res.error }));
        }
      }
      return res;
    },
    [providerSel.provider, providerSel.model, activeWsId, setPendingFields, clearPendingField]
  );

  const handleAnalyzeAll = async () => {
    if (!analysisAvailable || running) return;
    const targets = paperIds.filter((pid) => {
      const row = resultsMap[pid];
      if (!row) return true;
      const ingestState = ingestStatusMap instanceof Map ? ingestStatusMap.get(pid)?.state : null;
      if (shouldShowStaleNudge(row, ingestState)) return true;
      return ANALYSIS_FIELD_KEYS.some((k) => !row.fields?.[k] || row.fields[k].status !== 'done');
    });
    if (targets.length === 0) return;

    setFatalError(null);
    setRunning(true);
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      await runSequentialAnalysis(targets, {
        signal: ctrl.signal,
        runOne: (pid, opts) => runOnePaper(pid, { force: false, ...opts }),
        onPaperStart: (pid) => {
          const p = visiblePapers.find((x) => getPaperIdentity(x) === pid);
          setStatusLine(`Analyzing ${p?.title || pid}…`);
        },
      });
    } finally {
      abortRef.current = null;
      setRunning(false);
      setStatusLine('');
    }
  };

  const handleRunSingle = async (pid, { fields = ANALYSIS_FIELD_KEYS, force = false } = {}) => {
    if (!analysisAvailable || running) return;
    setFatalError(null);
    setRunning(true);
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      await runOnePaper(pid, { fields, force, signal: ctrl.signal });
    } finally {
      abortRef.current = null;
      setRunning(false);
      setStatusLine('');
    }
  };

  const handleStop = () => {
    abortRef.current?.abort();
  };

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
    const md = exportAnalysisToMarkdown(visiblePapers, resultsMap);
    copyText(md, 'md');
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

  const openCellDrawer = (paperId, fieldKey, triggerEl) => {
    lastTriggerRef.current = triggerEl || null;
    setDrawer({ paperId, fieldKey });
  };

  const activePaper = drawer
    ? visiblePapers.find((p) => getPaperIdentity(p) === drawer.paperId) || null
    : null;
  const activeFieldMeta = drawer
    ? ANALYSIS_FIELDS.find((f) => f.key === drawer.fieldKey) || null
    : null;
  const activeCell = drawer ? resultsMap[drawer.paperId]?.fields?.[drawer.fieldKey] || null : null;

  if (visiblePapers.length === 0) {
    return (
      <div className="analysis-empty">
        <h2 className="analysis-empty-title">Paper Analysis</h2>
        <p className="analysis-empty-subtitle">
          Select papers in Discover or Library to analyze them.
        </p>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => navigate('/library')}
        >
          Go to Library <ArrowRight size={14} className="analysis-icon-trailing" />
        </button>
      </div>
    );
  }

  return (
    <div className="analysis-page">
      {/* Toolbar */}
      <div className="analysis-toolbar">
        <div>
          <h1 className="analysis-title">Paper Analysis</h1>
          <div className="analysis-subtitle">
            {providerSel.provider
              ? `Using ${providerSel.provider}${providerSel.model ? ` · ${providerSel.model}` : ''}`
              : 'Using default provider'}
            {' · '}
            <button
              type="button"
              onClick={() => navigate('/chat')}
              className="analysis-link-btn"
            >
              Change in chat
            </button>
            {overflowCount > 0 && ` · Showing first 10 of ${selectedPapers.length} selected papers`}
          </div>
        </div>

        <div className="analysis-actions">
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
              <Play size={13} className="analysis-icon-leading" /> Analyze all
            </button>
          )}
          <button
            type="button"
            className="btn btn-secondary"
            disabled={!hasAnyAnalyzed}
            onClick={handleCopyMarkdown}
          >
            {copiedKey === 'md' ? <Check size={13} className="analysis-icon-leading" /> : <Copy size={13} className="analysis-icon-leading" />}
            {copiedKey === 'md' ? 'Copied' : 'Copy as Markdown'}
          </button>
          <button
            type="button"
            className="btn btn-secondary"
            disabled={!hasAnyAnalyzed}
            onClick={handleDownloadMarkdown}
          >
            <Download size={13} className="analysis-icon-leading" /> Download .md
          </button>
        </div>
      </div>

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

      {statusLine && (
        <div className="analysis-status-line" aria-live="polite">
          {statusLine}
        </div>
      )}

      {/* Desktop horizontal table / Mobile accordion */}
      {isMobile ? (
        <div className="analysis-mobile-list">
          {visiblePapers.map((p) => {
            const pid = getPaperIdentity(p);
            const row = resultsMap[pid];
            const ingestState = ingestStatusMap instanceof Map ? ingestStatusMap.get(pid)?.state : null;
            const stale = shouldShowStaleNudge(row, ingestState);
            return (
              <details key={pid} open className="analysis-mobile-card">
                <summary className="analysis-mobile-summary">
                  {p.title || pid}
                </summary>
                {stale && (
                  <div className="analysis-stale-nudge analysis-stale-nudge--mobile">
                    Re-analyze with full text
                  </div>
                )}
                <div className="analysis-mobile-fields">
                  {ANALYSIS_FIELDS.map((f) => {
                    const cell = row?.fields?.[f.key] || null;
                    const vm = getCellViewModel(cell, pendingMap[pid]?.has(f.key));
                    return (
                      <button
                        key={f.key}
                        type="button"
                        onClick={(e) => openCellDrawer(pid, f.key, e.currentTarget)}
                        className="analysis-mobile-field-btn"
                      >
                        <div className="analysis-mobile-field-label">
                          {f.number}. {f.title}
                        </div>
                        <div className="analysis-mobile-field-text">{vm.text}</div>
                      </button>
                    );
                  })}
                </div>
              </details>
            );
          })}
        </div>
      ) : (
        <div className="analysis-table-wrap">
          <table className="analysis-table">
            <thead>
              <tr className="analysis-thead-row">
                <th className="analysis-th-paper">Research Paper</th>
                {ANALYSIS_FIELDS.map((f) => (
                  <th key={f.key} className="analysis-th-field">
                    {f.number}. {f.title}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {visiblePapers.map((p) => {
                const pid = getPaperIdentity(p);
                const row = resultsMap[pid];
                const ingestItem = ingestStatusMap instanceof Map ? ingestStatusMap.get(pid) : null;
                const stale = shouldShowStaleNudge(row, ingestItem?.state);
                const rErr = rowErrors[pid];
                return (
                  <tr key={pid} className="analysis-tr">
                    <td className="analysis-td-paper">
                      <div className="analysis-paper-title">
                        {p.title || pid}
                      </div>
                      <div className="analysis-paper-meta">
                        {p.year && <span>{p.year}</span>}
                        <PaperStatusBadge statusItem={ingestItem} isSelected />
                        {row?.evidenceLevel === 'abstract_only' && (
                          <span className="analysis-badge-abstract">Abstract only</span>
                        )}
                      </div>
                      {stale && (
                        <div className="analysis-stale-nudge">
                          Re-analyze with full text
                        </div>
                      )}
                      {rErr && (
                        <div className="analysis-row-error">
                          {rErr.message}
                          {rErr.code === 'paper_not_found' && (
                            <button
                              type="button"
                              onClick={() => removeSelectedPaper?.(pid)}
                              className="analysis-row-remove-btn"
                            >
                              Remove from selection
                            </button>
                          )}
                        </div>
                      )}
                      <div className="analysis-row-actions">
                        <button
                          type="button"
                          disabled={!analysisAvailable || running}
                          onClick={() => handleRunSingle(pid, { force: false })}
                          className="analysis-mini-btn analysis-mini-btn--wide"
                        >
                          Analyze
                        </button>
                        <button
                          type="button"
                          disabled={!analysisAvailable || running}
                          onClick={() => handleRunSingle(pid, { force: true })}
                          title="Re-analyze all fields"
                          className="analysis-mini-btn"
                        >
                          <RotateCcw size={11} />
                        </button>
                        <button
                          type="button"
                          disabled={!row || running}
                          onClick={() => handleDeleteRow(pid)}
                          title="Delete analysis"
                          className="analysis-mini-btn"
                        >
                          <Trash2 size={11} />
                        </button>
                      </div>
                    </td>

                    {ANALYSIS_FIELDS.map((f) => {
                      const cell = row?.fields?.[f.key] || null;
                      const vm = getCellViewModel(cell, pendingMap[pid]?.has(f.key));
                      return (
                        <td key={f.key} className="analysis-td-cell">
                          <div
                            role="button"
                            tabIndex={0}
                            onClick={(e) => openCellDrawer(pid, f.key, e.currentTarget)}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault();
                                openCellDrawer(pid, f.key, e.currentTarget);
                              }
                            }}
                            className="analysis-cell-btn"
                          >
                            {vm.kind === 'pending' && (
                              <span className="analysis-cell-pending">
                                Analyzing…
                              </span>
                            )}
                            {vm.kind === 'empty' && (
                              <div className="analysis-cell-empty">
                                —
                              </div>
                            )}
                            {vm.kind === 'failed' && (
                              <div className="analysis-cell-failed">
                                <div className="analysis-cell-failed-row">
                                  <AlertTriangle size={12} /> {vm.text}
                                </div>
                                <button
                                  type="button"
                                  disabled={!analysisAvailable || running}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleRunSingle(pid, { fields: [f.key], force: true });
                                  }}
                                  className="analysis-retry-btn"
                                >
                                  Retry
                                </button>
                              </div>
                            )}
                            {vm.kind === 'done' && (
                              <div className="analysis-cell-done">
                                {vm.text}
                              </div>
                            )}
                          </div>
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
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
                <div className="analysis-drawer-paper">
                  {activePaper?.title || drawer.paperId}
                </div>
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
                      ? (cit) => navigateToCitation({ paperId: drawer.paperId, page: cit?.page, excerpt: cit?.excerpt })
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
                {activeCell.provider}{activeCell.model ? ` · ${activeCell.model}` : ''}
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
                  <ChevronLeft size={14} /> Prev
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
                  Next <ChevronRight size={14} />
                </button>
              </div>
              <div className="analysis-drawer-btn-group">
                {activeCell?.detail && (
                  <button
                    type="button"
                    className="btn btn-secondary"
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
