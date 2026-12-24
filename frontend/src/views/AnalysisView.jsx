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
  const providerSel = useMemo(() => getStoredChatProviderSelection(), []);

  useEffect(() => {
    const onResize = () => setIsMobile(window.innerWidth < 768);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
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
      const body = { force };
      if (fields && fields.length < ANALYSIS_FIELD_KEYS.length) body.fields = fields;
      if (providerSel.provider) body.provider = providerSel.provider;
      if (providerSel.model) body.model = providerSel.model;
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
      <div style={{ padding: '48px 24px', textAlign: 'center', maxWidth: 520, margin: '0 auto' }}>
        <h2 style={{ fontSize: 20, fontWeight: 600, marginBottom: 8 }}>Paper Analysis</h2>
        <p style={{ color: 'var(--text-muted, #888)', marginBottom: 20 }}>
          Select papers in Discover or Library to analyze them.
        </p>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => navigate('/library')}
        >
          Go to Library <ArrowRight size={14} style={{ marginLeft: 6 }} />
        </button>
      </div>
    );
  }

  return (
    <div style={{ padding: '20px 24px', display: 'flex', flexDirection: 'column', gap: 14, minHeight: 0 }}>
      {/* Toolbar */}
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 10, justifyContent: 'space-between' }}>
        <div>
          <h1 style={{ fontSize: 18, fontWeight: 600, margin: 0 }}>Paper Analysis</h1>
          <div style={{ fontSize: 12, color: 'var(--text-muted, #888)', marginTop: 2 }}>
            {providerSel.provider
              ? `Using ${providerSel.provider}${providerSel.model ? ` · ${providerSel.model}` : ''}`
              : 'Using default provider'}
            {' · '}
            <button
              type="button"
              onClick={() => navigate('/chat')}
              style={{
                background: 'none',
                border: 'none',
                padding: 0,
                color: 'var(--accent-primary, #4f8cff)',
                cursor: 'pointer',
                fontSize: 12,
                textDecoration: 'underline',
              }}
            >
              Change in chat
            </button>
            {overflowCount > 0 && ` · Showing first 10 of ${selectedPapers.length} selected papers`}
          </div>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
          {running ? (
            <button type="button" className="btn btn-secondary" onClick={handleStop}>
              <Square size={13} style={{ marginRight: 5 }} /> Stop
            </button>
          ) : (
            <button
              type="button"
              className="btn btn-primary"
              disabled={!analysisAvailable}
              onClick={handleAnalyzeAll}
            >
              <Play size={13} style={{ marginRight: 5 }} /> Analyze all
            </button>
          )}
          <button
            type="button"
            className="btn btn-secondary"
            disabled={!hasAnyAnalyzed}
            onClick={handleCopyMarkdown}
          >
            {copiedKey === 'md' ? <Check size={13} style={{ marginRight: 5 }} /> : <Copy size={13} style={{ marginRight: 5 }} />}
            {copiedKey === 'md' ? 'Copied' : 'Copy as Markdown'}
          </button>
          <button
            type="button"
            className="btn btn-secondary"
            disabled={!hasAnyAnalyzed}
            onClick={handleDownloadMarkdown}
          >
            <Download size={13} style={{ marginRight: 5 }} /> Download .md
          </button>
        </div>
      </div>

      {!analysisAvailable && (
        <div
          role="alert"
          style={{
            padding: '10px 14px',
            borderRadius: 8,
            border: '1px solid var(--border-color, #333)',
            background: 'var(--bg-secondary, #1a1a1a)',
            fontSize: 13,
          }}
        >
          Analysis isn&apos;t available on this backend.
        </div>
      )}

      {fatalError && (
        <div
          role="alert"
          style={{
            padding: '10px 14px',
            borderRadius: 8,
            border: '1px solid #d97706',
            background: 'var(--bg-secondary, #1a1a1a)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            fontSize: 13,
          }}
        >
          <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <AlertTriangle size={15} /> {fatalError.message}
          </span>
          <button type="button" className="btn btn-secondary" onClick={() => navigate('/settings')}>
            <Settings size={13} style={{ marginRight: 5 }} /> Configure providers
          </button>
        </div>
      )}

      {statusLine && (
        <div style={{ fontSize: 12, color: 'var(--text-muted, #888)' }} aria-live="polite">
          {statusLine}
        </div>
      )}

      {/* Desktop horizontal table / Mobile accordion */}
      {isMobile ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          {visiblePapers.map((p) => {
            const pid = getPaperIdentity(p);
            const row = resultsMap[pid];
            const ingestState = ingestStatusMap instanceof Map ? ingestStatusMap.get(pid)?.state : null;
            const stale = shouldShowStaleNudge(row, ingestState);
            return (
              <details
                key={pid}
                open
                style={{
                  border: '1px solid var(--border-color, #333)',
                  borderRadius: 10,
                  padding: 12,
                  background: 'var(--bg-secondary, #161616)',
                }}
              >
                <summary style={{ fontWeight: 600, cursor: 'pointer', marginBottom: 8 }}>
                  {p.title || pid}
                </summary>
                {stale && (
                  <div style={{ fontSize: 11, color: '#d97706', marginBottom: 6 }}>
                    Re-analyze with full text
                  </div>
                )}
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                  {ANALYSIS_FIELDS.map((f) => {
                    const cell = row?.fields?.[f.key] || null;
                    const vm = getCellViewModel(cell, pendingMap[pid]?.has(f.key));
                    return (
                      <button
                        key={f.key}
                        type="button"
                        onClick={(e) => openCellDrawer(pid, f.key, e.currentTarget)}
                        style={{
                          textAlign: 'left',
                          padding: '8px 10px',
                          borderRadius: 6,
                          border: '1px solid var(--border-color, #2a2a2a)',
                          background: 'var(--bg-primary, #111)',
                          color: 'inherit',
                          cursor: 'pointer',
                        }}
                      >
                        <div style={{ fontSize: 11, color: 'var(--text-muted, #888)', fontWeight: 600 }}>
                          {f.number}. {f.title}
                        </div>
                        <div style={{ fontSize: 12, marginTop: 2 }}>{vm.text}</div>
                      </button>
                    );
                  })}
                </div>
              </details>
            );
          })}
        </div>
      ) : (
        <div
          style={{
            overflowX: 'auto',
            border: '1px solid var(--border-color, #333)',
            borderRadius: 10,
          }}
        >
          <table
            style={{
              width: '100%',
              minWidth: 1400,
              borderCollapse: 'collapse',
              fontSize: 13,
            }}
          >
            <thead>
              <tr style={{ background: 'var(--bg-secondary, #1a1a1a)' }}>
                <th
                  style={{
                    position: 'sticky',
                    left: 0,
                    zIndex: 2,
                    background: 'var(--bg-secondary, #1a1a1a)',
                    textAlign: 'left',
                    padding: '10px 12px',
                    minWidth: 240,
                    borderBottom: '1px solid var(--border-color, #333)',
                    borderRight: '1px solid var(--border-color, #333)',
                  }}
                >
                  Research Paper
                </th>
                {ANALYSIS_FIELDS.map((f) => (
                  <th
                    key={f.key}
                    style={{
                      textAlign: 'left',
                      padding: '10px 12px',
                      minWidth: 200,
                      borderBottom: '1px solid var(--border-color, #333)',
                      fontWeight: 600,
                      fontSize: 12,
                    }}
                  >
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
                  <tr key={pid} style={{ borderBottom: '1px solid var(--border-color, #2a2a2a)' }}>
                    <td
                      style={{
                        position: 'sticky',
                        left: 0,
                        zIndex: 1,
                        background: 'var(--bg-primary, #121212)',
                        padding: '10px 12px',
                        verticalAlign: 'top',
                        borderRight: '1px solid var(--border-color, #333)',
                      }}
                    >
                      <div style={{ fontWeight: 600, lineHeight: 1.35, marginBottom: 4 }}>
                        {p.title || pid}
                      </div>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center', fontSize: 11, color: 'var(--text-muted, #888)' }}>
                        {p.year && <span>{p.year}</span>}
                        <PaperStatusBadge statusItem={ingestItem} isSelected />
                        {row?.evidenceLevel === 'abstract_only' && (
                          <span style={{ padding: '1px 6px', borderRadius: 4, border: '1px solid var(--border-color, #444)' }}>
                            Abstract only
                          </span>
                        )}
                      </div>
                      {stale && (
                        <div style={{ fontSize: 11, color: '#d97706', marginTop: 4 }}>
                          Re-analyze with full text
                        </div>
                      )}
                      {rErr && (
                        <div style={{ fontSize: 11, color: '#ef4444', marginTop: 4 }}>
                          {rErr.message}
                          {rErr.code === 'paper_not_found' && (
                            <button
                              type="button"
                              onClick={() => removeSelectedPaper?.(pid)}
                              style={{ marginLeft: 6, background: 'none', border: 'none', color: 'inherit', textDecoration: 'underline', cursor: 'pointer', fontSize: 11 }}
                            >
                              Remove from selection
                            </button>
                          )}
                        </div>
                      )}
                      <div style={{ display: 'flex', gap: 6, marginTop: 8 }}>
                        <button
                          type="button"
                          disabled={!analysisAvailable || running}
                          onClick={() => handleRunSingle(pid, { force: false })}
                          style={{ fontSize: 11, padding: '3px 7px', borderRadius: 5, border: '1px solid var(--border-color, #444)', background: 'transparent', color: 'inherit', cursor: 'pointer' }}
                        >
                          Analyze
                        </button>
                        <button
                          type="button"
                          disabled={!analysisAvailable || running}
                          onClick={() => handleRunSingle(pid, { force: true })}
                          title="Re-analyze all fields"
                          style={{ fontSize: 11, padding: '3px 6px', borderRadius: 5, border: '1px solid var(--border-color, #444)', background: 'transparent', color: 'inherit', cursor: 'pointer' }}
                        >
                          <RotateCcw size={11} />
                        </button>
                        <button
                          type="button"
                          disabled={!row || running}
                          onClick={() => handleDeleteRow(pid)}
                          title="Delete analysis"
                          style={{ fontSize: 11, padding: '3px 6px', borderRadius: 5, border: '1px solid var(--border-color, #444)', background: 'transparent', color: 'inherit', cursor: 'pointer' }}
                        >
                          <Trash2 size={11} />
                        </button>
                      </div>
                    </td>

                    {ANALYSIS_FIELDS.map((f) => {
                      const cell = row?.fields?.[f.key] || null;
                      const vm = getCellViewModel(cell, pendingMap[pid]?.has(f.key));
                      return (
                        <td
                          key={f.key}
                          style={{
                            padding: '10px 12px',
                            verticalAlign: 'top',
                            borderRight: '1px solid var(--border-color, #222)',
                          }}
                        >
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
                            style={{ cursor: 'pointer', minHeight: 56 }}
                          >
                            {vm.kind === 'pending' && (
                              <span style={{ color: 'var(--text-muted, #888)', fontSize: 12 }}>
                                Analyzing…
                              </span>
                            )}
                            {vm.kind === 'empty' && (
                              <div style={{ color: 'var(--text-muted, #777)', fontSize: 12 }}>
                                —
                              </div>
                            )}
                            {vm.kind === 'failed' && (
                              <div style={{ color: '#ef4444', fontSize: 12 }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                                  <AlertTriangle size={12} /> {vm.text}
                                </div>
                                <button
                                  type="button"
                                  disabled={!analysisAvailable || running}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleRunSingle(pid, { fields: [f.key], force: true });
                                  }}
                                  style={{ marginTop: 4, fontSize: 11, padding: '2px 6px', borderRadius: 4, border: '1px solid #ef4444', background: 'transparent', color: '#ef4444', cursor: 'pointer' }}
                                >
                                  Retry
                                </button>
                              </div>
                            )}
                            {vm.kind === 'done' && (
                              <div
                                style={{
                                  display: '-webkit-box',
                                  WebkitLineClamp: 4,
                                  WebkitBoxOrient: 'vertical',
                                  overflow: 'hidden',
                                  lineHeight: 1.45,
                                  fontSize: 12.5,
                                }}
                              >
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
            style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.45)', zIndex: 40 }}
          />
          <aside
            ref={drawerRef}
            role="dialog"
            aria-modal="true"
            aria-label={`${activeFieldMeta.title} detail`}
            style={{
              position: 'fixed',
              top: 0,
              right: 0,
              bottom: 0,
              width: 'min(480px, 100vw)',
              background: 'var(--bg-primary, #121212)',
              borderLeft: '1px solid var(--border-color, #333)',
              zIndex: 50,
              display: 'flex',
              flexDirection: 'column',
              padding: 20,
              overflowY: 'auto',
              gap: 14,
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 10 }}>
              <div>
                <div style={{ fontSize: 11, color: 'var(--text-muted, #888)' }}>
                  {activePaper?.title || drawer.paperId}
                </div>
                <h2 style={{ fontSize: 17, fontWeight: 600, margin: '4px 0 0' }}>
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
                style={{ background: 'none', border: 'none', color: 'inherit', cursor: 'pointer', padding: 4 }}
              >
                <X size={18} />
              </button>
            </div>

            {activeCell?.evidenceLevel === 'abstract_only' && (
              <div style={{ fontSize: 12, color: 'var(--text-muted, #888)' }}>
                Based on abstract only (full text not indexed yet).
              </div>
            )}

            <div style={{ flex: 1, lineHeight: 1.6, fontSize: 14 }}>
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
                <div style={{ color: '#ef4444' }}>
                  Failed: {activeCell.errorMessage || activeCell.errorCode}
                </div>
              ) : (
                <div style={{ color: 'var(--text-muted, #888)' }}>Not analyzed yet.</div>
              )}
            </div>

            {activeCell?.provider && (
              <div style={{ fontSize: 11, color: 'var(--text-muted, #888)' }}>
                {activeCell.provider}{activeCell.model ? ` · ${activeCell.model}` : ''}
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', borderTop: '1px solid var(--border-color, #333)', paddingTop: 12, gap: 8 }}>
              <div style={{ display: 'flex', gap: 6 }}>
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
              <div style={{ display: 'flex', gap: 6 }}>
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
                  <RotateCcw size={13} style={{ marginRight: 5 }} /> Re-analyze
                </button>
              </div>
            </div>
          </aside>
        </>
      )}
    </div>
  );
}
