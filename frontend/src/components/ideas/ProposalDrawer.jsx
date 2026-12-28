import React, { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  X,
  MoreHorizontal,
  Copy,
  Check,
  Download,
  RefreshCw,
  Trash2,
  Edit3,
  Square,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Plus,
  Loader2,
} from 'lucide-react';
import MarkdownRenderer from '../common/MarkdownRenderer';
import { trapDrawerTabFocus } from '../../utils/paperAnalysis';
import {
  STRATEGY_LABELS,
  CLOSEST_LABEL_MAP,
  getBadgeViewModel,
  getStoredChatProvider,
} from '../../utils/noveltyRuns';
import {
  PROPOSAL_SECTION_ORDER,
  PROPOSAL_SECTION_TITLES,
  LIST_SECTION_KEYS,
  MAX_SECTION_TEXT_CHARS,
  MAX_LIST_ITEMS,
  PROPOSAL_STAGE_LABELS,
  PROPOSAL_UI_COPY,
  buildEditPayload,
  buildVersionOptions,
  collectProposalWarnings,
  computeDirtySections,
  createEditDraft,
  createInitialProposalState,
  decideEntryAction,
  deleteProposal,
  expandProposalStream,
  fetchProposal,
  fetchProposalMarkdown,
  formatProposalMarkdownClient,
  formatProposalStaleReasons,
  getSourceTagMeta,
  hydrateProposalRecord,
  applyProposalSseEvent,
  pollProposalUntilReady,
  resolveGroundingChips,
  saveProposalEdit,
  slugifyFilename,
  validateEditDraft,
} from '../../utils/noveltyProposals';

export default function ProposalDrawer({
  runId,
  idea,
  onClose,
  onProposalMeta,
  onProposalDeleted,
  onUnavailable,
}) {
  const navigate = useNavigate();
  const drawerRef = useRef(null);
  const closeBtnRef = useRef(null);
  const menuRef = useRef(null);
  const abortRef = useRef(null);
  const pollAbortRef = useRef(null);

  const ideaId = idea?.id || idea?.card?.id || '';
  const providerSel = useMemo(() => getStoredChatProvider(), []);

  const [state, setState] = useState(createInitialProposalState);
  const [menuOpen, setMenuOpen] = useState(false);
  const [confirmRegen, setConfirmRegen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [copiedBanner, setCopiedBanner] = useState('');
  const [notesOpen, setNotesOpen] = useState(false);

  const verdictBadge = useMemo(() => getBadgeViewModel(idea), [idea]);
  const strategyLabel = STRATEGY_LABELS[idea?.card?.strategy] || '';
  const defaultPriorOpen =
    verdictBadge.key === 'close_match' || verdictBadge.key === 'partial_overlap';
  const [priorOpen, setPriorOpen] = useState(defaultPriorOpen);

  // Edit mode state
  const [editing, setEditing] = useState(false);
  const [originalDraft, setOriginalDraft] = useState(null);
  const [draft, setDraft] = useState(null);
  const [fieldErrors, setFieldErrors] = useState({});
  const [saving, setSaving] = useState(false);
  const [conflictText, setConflictText] = useState(null);
  const [saveError, setSaveError] = useState(null);

  const dirtyKeys = useMemo(
    () => (editing && originalDraft && draft ? computeDirtySections(originalDraft, draft) : []),
    [editing, originalDraft, draft]
  );
  const isDirty = dirtyKeys.length > 0;

  const confirmDiscardIfDirty = useCallback(() => {
    if (!editing || !isDirty) return true;
    return window.confirm('Discard your unsaved edits?');
  }, [editing, isDirty]);

  const requestClose = useCallback(() => {
    if (!confirmDiscardIfDirty()) return;
    abortRef.current?.abort();
    pollAbortRef.current?.abort();
    onClose?.();
  }, [confirmDiscardIfDirty, onClose]);

  const startExpand = useCallback(
    async ({ force = false } = {}) => {
      abortRef.current?.abort();
      pollAbortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;

      setEditing(false);
      setConflictText(null);
      setSaveError(null);
      setState((prev) => ({
        ...createInitialProposalState(),
        phase: 'generating',
        stage: 'building_context',
        stageMessage: PROPOSAL_STAGE_LABELS.building_context,
        versions: prev.versions,
      }));

      const body = { force, include_fulltext: true };
      if (providerSel.provider) body.provider = providerSel.provider;
      if (providerSel.model) body.model = providerSel.model;

      const outcome = await expandProposalStream(runId, ideaId, body, {
        signal: ctrl.signal,
        onEvent: (ev, payload) => {
          setState((prev) => applyProposalSseEvent(prev, ev, payload));
          if (ev === 'result' && payload?.version) {
            onProposalMeta?.(ideaId, { version: payload.version, status: payload.status || 'done' });
          }
        },
      });

      if (outcome.aborted) {
        const reloaded = await fetchProposal(runId, ideaId);
        if (reloaded.record) {
          setState(hydrateProposalRecord(reloaded.record));
          onProposalMeta?.(ideaId, {
            version: reloaded.record.version,
            status: reloaded.record.status,
          });
        } else {
          setState((prev) => ({ ...prev, phase: prev.proposal ? 'ready' : 'idle', stage: null }));
        }
      } else if (outcome.error) {
        if (outcome.error.code === 'busy') {
          startPolling();
        } else if (outcome.error.code === 'unavailable') {
          onUnavailable?.();
          setState((prev) => ({ ...prev, phase: 'error', error: outcome.error }));
        } else {
          setState((prev) => ({
            ...prev,
            phase: prev.proposal ? 'ready' : 'error',
            error: outcome.error,
          }));
        }
      }
    },
    [runId, ideaId, providerSel.provider, providerSel.model, onProposalMeta, onUnavailable]
  );

  const startPolling = useCallback(() => {
    pollAbortRef.current?.abort();
    const ctrl = new AbortController();
    pollAbortRef.current = ctrl;
    setState((prev) => ({
      ...prev,
      phase: 'polling',
      stageMessage: PROPOSAL_UI_COPY.busy,
      error: null,
    }));
    pollProposalUntilReady(runId, ideaId, {
      signal: ctrl.signal,
    }).then((res) => {
      if (ctrl.signal.aborted) return;
      if (res.stoppedReason === 'ready' && res.record) {
        setState(hydrateProposalRecord(res.record));
        onProposalMeta?.(ideaId, { version: res.record.version, status: res.record.status });
      } else if (res.stoppedReason === 'unavailable') {
        onUnavailable?.();
        setState((prev) => ({
          ...prev,
          phase: 'error',
          error: { code: 'unavailable', message: PROPOSAL_UI_COPY.unavailable, action: 'none' },
        }));
      } else if (res.stoppedReason === 'timeout') {
        setState((prev) => ({
          ...prev,
          phase: 'error',
          error: {
            code: 'timeout',
            message: 'Timed out waiting for the running proposal.',
            action: 'retry',
            actionLabel: 'Try again',
          },
        }));
      }
    });
  }, [runId, ideaId, onProposalMeta, onUnavailable]);

  // Initial GET on open: 200 -> show, 404 -> auto-expand, 409 -> poll
  useEffect(() => {
    let active = true;
    setPriorOpen(defaultPriorOpen);
    setEditing(false);
    setConflictText(null);
    setSaveError(null);
    setState({ ...createInitialProposalState(), phase: 'loading' });

    fetchProposal(runId, ideaId).then((res) => {
      if (!active) return;
      const action = decideEntryAction(res);
      if (action === 'show') {
        setState(hydrateProposalRecord(res.record));
        onProposalMeta?.(ideaId, { version: res.record.version, status: res.record.status });
      } else if (action === 'expand') {
        startExpand({ force: false });
      } else if (action === 'poll') {
        startPolling();
      } else if (action === 'unavailable') {
        onUnavailable?.();
        setState((prev) => ({
          ...prev,
          phase: 'error',
          error: { code: 'unavailable', message: PROPOSAL_UI_COPY.unavailable, action: 'none' },
        }));
      } else {
        setState((prev) => ({ ...prev, phase: 'error', error: res.error }));
      }
    });

    return () => {
      active = false;
      abortRef.current?.abort();
      pollAbortRef.current?.abort();
    };
  }, [runId, ideaId]); // eslint-disable-line react-hooks/exhaustive-deps

  // Focus trap + Esc close + mobile body scroll lock
  useEffect(() => {
    closeBtnRef.current?.focus();
    const isSheet = window.innerWidth < 1100;
    const prevOverflow = document.body.style.overflow;
    if (isSheet) document.body.style.overflow = 'hidden';

    const onKey = (e) => {
      if (e.key === 'Escape') {
        if (menuOpen) {
          setMenuOpen(false);
          setConfirmDelete(false);
          setConfirmRegen(false);
          return;
        }
        requestClose();
      } else if (e.key === 'Tab') {
        trapDrawerTabFocus(drawerRef.current, e);
      }
    };
    const onDown = (e) => {
      if (menuOpen && menuRef.current && !menuRef.current.contains(e.target)) {
        setMenuOpen(false);
        setConfirmDelete(false);
        setConfirmRegen(false);
      }
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onDown);
    return () => {
      if (isSheet) document.body.style.overflow = prevOverflow;
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onDown);
    };
  }, [menuOpen, requestClose]);

  const versionVm = useMemo(
    () => buildVersionOptions(state.versions, state.version),
    [state.versions, state.version]
  );

  const handleVersionChange = async (verNum) => {
    if (!confirmDiscardIfDirty()) return;
    setEditing(false);
    setConflictText(null);
    setSaveError(null);
    const res = await fetchProposal(runId, ideaId, { version: verNum });
    if (res.record) {
      setState(hydrateProposalRecord(res.record));
    }
  };

  const handleEnterEdit = () => {
    if (!state.proposal || versionVm.isOlderVersion) return;
    const next = createEditDraft(state.proposal);
    setOriginalDraft(next);
    setDraft(next);
    setFieldErrors({});
    setSaveError(null);
    setConflictText(null);
    setEditing(true);
  };

  const handleCancelEdit = () => {
    if (!confirmDiscardIfDirty()) return;
    setEditing(false);
    setFieldErrors({});
    setSaveError(null);
    setConflictText(null);
  };

  const handleSaveEdit = async () => {
    if (dirtyKeys.length === 0) {
      setEditing(false);
      return;
    }
    const errs = validateEditDraft(draft, dirtyKeys);
    setFieldErrors(errs);
    if (Object.keys(errs).length > 0) return;

    setSaving(true);
    setSaveError(null);
    const payload = buildEditPayload(draft, dirtyKeys, state.version);
    const res = await saveProposalEdit(runId, ideaId, payload);
    setSaving(false);

    if (res.conflict) {
      const backup = dirtyKeys
        .map((k) => {
          const title = PROPOSAL_SECTION_TITLES[k] || k;
          const body = LIST_SECTION_KEYS.includes(k)
            ? (draft[k]?.items || []).map((it) => `- ${it.name}${it.note ? ` — ${it.note}` : ''}`).join('\n')
            : draft[k]?.text || '';
          return `### ${title}\n${body}`;
        })
        .join('\n\n');
      setConflictText(backup);
      setSaveError(PROPOSAL_UI_COPY.conflictMessage);
      return;
    }
    if (!res.ok) {
      setSaveError(res.error?.message || 'Could not save edits.');
      return;
    }
    setState(hydrateProposalRecord(res.record));
    onProposalMeta?.(ideaId, { version: res.record.version, status: res.record.status });
    setEditing(false);
    setConflictText(null);
    setFieldErrors({});
  };

  const handleRestoreOlder = async () => {
    if (!state.proposal) return;
    const snapDraft = createEditDraft(state.proposal);
    const payload = buildEditPayload(snapDraft, PROPOSAL_SECTION_ORDER, versionVm.latestVersion);
    const res = await saveProposalEdit(runId, ideaId, payload);
    if (res.ok && res.record) {
      setState(hydrateProposalRecord(res.record));
      onProposalMeta?.(ideaId, { version: res.record.version, status: res.record.status });
    } else {
      setSaveError(res.error?.message || 'Could not restore this version.');
    }
  };

  const getExportMarkdown = async () => {
    if (!versionVm.isOlderVersion) {
      const res = await fetchProposalMarkdown(runId, ideaId);
      if (res.ok && res.markdown) return res.markdown;
    }
    return formatProposalMarkdownClient(state.proposal, {
      closestPapers: idea?.verdict?.closest || [],
      model: state.model,
      createdAt: state.createdAt,
      version: state.version,
    });
  };

  const handleCopyMarkdown = async () => {
    setMenuOpen(false);
    const md = await getExportMarkdown();
    try {
      await navigator.clipboard.writeText(md);
      setCopiedBanner(PROPOSAL_UI_COPY.copySuccess);
      setTimeout(() => setCopiedBanner(''), 2000);
    } catch {
      setCopiedBanner('Copy failed');
    }
  };

  const handleDownloadMarkdown = async () => {
    setMenuOpen(false);
    const md = await getExportMarkdown();
    const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = slugifyFilename(state.proposal?.title || idea?.card?.title, state.version || 1);
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const handleDeleteProposal = async () => {
    setMenuOpen(false);
    setConfirmDelete(false);
    const res = await deleteProposal(runId, ideaId);
    if (res.ok) {
      onProposalDeleted?.(ideaId);
      onClose?.();
    } else {
      setSaveError('Could not delete proposal.');
    }
  };

  const handleCopySection = async (text) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedBanner(PROPOSAL_UI_COPY.copySuccess);
      setTimeout(() => setCopiedBanner(''), 1500);
    } catch {
      // ignore clipboard errors
    }
  };

  const warnings = useMemo(() => collectProposalWarnings(state.proposal), [state.proposal]);
  const staleLines = useMemo(
    () => formatProposalStaleReasons(state.staleReasons),
    [state.staleReasons]
  );
  const closest = Array.isArray(idea?.verdict?.closest) ? idea.verdict.closest.slice(0, 3) : [];
  const sections = state.proposal?.sections || {};
  const isGenerating = state.phase === 'generating';
  const statusChipText = isGenerating
    ? PROPOSAL_UI_COPY.generatingStatus
    : state.status === 'partial'
    ? PROPOSAL_UI_COPY.partialStatus
    : state.source === 'edited'
    ? PROPOSAL_UI_COPY.editedStatus
    : '';

  return (
    <>
      <div className="ri-drawer-scrim" onClick={requestClose} aria-hidden="true" />
      <aside
        ref={drawerRef}
        className="ri-drawer"
        role="dialog"
        aria-modal="false"
        aria-labelledby="ri-drawer-title"
      >
        <div className="ri-sr-only" aria-live="polite">
          {copiedBanner}
        </div>

        {/* Sticky Header */}
        <header className="ri-drawer-header">
          <div className="ri-drawer-title-row">
            <h2 id="ri-drawer-title" className="ri-drawer-title">
              {state.proposal?.title || idea?.card?.title || 'Proposal'}
            </h2>
            <button
              ref={closeBtnRef}
              type="button"
              className="ri-btn ri-btn-ghost ri-btn-sm"
              aria-label="Close proposal drawer"
              onClick={requestClose}
            >
              <X size={16} />
            </button>
          </div>

          <div className="ri-drawer-meta-row">
            {strategyLabel && <span className="ri-strategy-chip">{strategyLabel}</span>}
            <span className={`ri-verdict-badge ${verdictBadge.tone}`}>{verdictBadge.label}</span>
            {statusChipText && <span className="ri-flag-tag">{statusChipText}</span>}
            {copiedBanner && <span className="ri-muted-note">{copiedBanner}</span>}
          </div>

          {state.proposal?.evidence_level === 'abstract_only' && (
            <div className="ri-muted-note">{PROPOSAL_UI_COPY.abstractOnlyLine}</div>
          )}

          {/* Toolbar: version selector + Edit + More menu */}
          <div className="ri-drawer-toolbar">
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              {versionVm.options.length > 0 && (
                <select
                  className="ri-select"
                  style={{ fontSize: 12, padding: '4px 8px' }}
                  aria-label="Proposal version"
                  value={state.version ?? ''}
                  disabled={isGenerating}
                  onChange={(e) => handleVersionChange(Number(e.target.value))}
                >
                  {versionVm.options.map((opt) => (
                    <option key={opt.version} value={opt.version}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              )}
              {isGenerating && (
                <button
                  type="button"
                  className="ri-btn ri-btn-sm"
                  onClick={() => abortRef.current?.abort()}
                >
                  <Square size={11} /> Stop
                </button>
              )}
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              {!isGenerating && state.proposal && !editing && !versionVm.isOlderVersion && (
                <button type="button" className="ri-btn ri-btn-sm" onClick={handleEnterEdit}>
                  <Edit3 size={12} /> Edit
                </button>
              )}
              {editing && (
                <>
                  <button type="button" className="ri-btn ri-btn-sm" onClick={handleCancelEdit}>
                    Cancel
                  </button>
                  <button
                    type="button"
                    className="ri-btn ri-btn-primary ri-btn-sm"
                    disabled={saving || dirtyKeys.length === 0}
                    onClick={handleSaveEdit}
                  >
                    {saving ? 'Saving…' : 'Save as new version'}
                  </button>
                </>
              )}

              <div className="ri-popover-anchor" ref={menuRef}>
                <button
                  type="button"
                  className="ri-btn ri-btn-ghost ri-btn-sm"
                  aria-label="Proposal actions"
                  onClick={() => {
                    setMenuOpen((o) => !o);
                    setConfirmDelete(false);
                    setConfirmRegen(false);
                  }}
                >
                  <MoreHorizontal size={15} />
                </button>
                {menuOpen && (
                  <div className="ri-popover" style={{ minWidth: 210, padding: 6, gap: 4 }}>
                    {!confirmRegen ? (
                      <button
                        type="button"
                        className="ri-run-item"
                        disabled={isGenerating}
                        onClick={() => setConfirmRegen(true)}
                      >
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                          <RefreshCw size={13} /> Regenerate
                        </span>
                      </button>
                    ) : (
                      <div style={{ padding: 6, display: 'flex', flexDirection: 'column', gap: 6 }}>
                        <span className="ri-muted-note">{PROPOSAL_UI_COPY.regenerateConfirm}</span>
                        <div style={{ display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                          <button type="button" className="ri-btn ri-btn-sm" onClick={() => setConfirmRegen(false)}>
                            Cancel
                          </button>
                          <button
                            type="button"
                            className="ri-btn ri-btn-primary ri-btn-sm"
                            onClick={() => {
                              if (!confirmDiscardIfDirty()) return;
                              setMenuOpen(false);
                              setConfirmRegen(false);
                              startExpand({ force: true });
                            }}
                          >
                            Regenerate
                          </button>
                        </div>
                      </div>
                    )}

                    <button type="button" className="ri-run-item" disabled={!state.proposal} onClick={handleCopyMarkdown}>
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                        <Copy size={13} /> Copy as Markdown
                      </span>
                    </button>
                    <button type="button" className="ri-run-item" disabled={!state.proposal} onClick={handleDownloadMarkdown}>
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                        <Download size={13} /> Download .md
                      </span>
                    </button>

                    {!confirmDelete ? (
                      <button
                        type="button"
                        className="ri-run-item ri-btn-danger"
                        disabled={!state.proposal}
                        onClick={() => setConfirmDelete(true)}
                      >
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                          <Trash2 size={13} /> Delete proposal
                        </span>
                      </button>
                    ) : (
                      <div style={{ padding: 6, display: 'flex', flexDirection: 'column', gap: 6 }}>
                        <span className="ri-muted-note">Delete all versions of this proposal?</span>
                        <div style={{ display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                          <button type="button" className="ri-btn ri-btn-sm" onClick={() => setConfirmDelete(false)}>
                            Cancel
                          </button>
                          <button type="button" className="ri-btn ri-btn-sm ri-btn-danger" onClick={handleDeleteProposal}>
                            Delete
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Older version bar */}
          {versionVm.isOlderVersion && (
            <div className="ri-notice" style={{ padding: '6px 10px', fontSize: 12 }}>
              <span>{PROPOSAL_UI_COPY.olderVersionBar} (read-only)</span>
              <button type="button" className="ri-btn ri-btn-sm" onClick={handleRestoreOlder}>
                {PROPOSAL_UI_COPY.restoreVersion}
              </button>
            </div>
          )}

          {/* Stale banner */}
          {state.stale && (
            <div className="ri-notice ri-notice-warn" style={{ padding: '8px 10px', fontSize: 12 }}>
              <div>
                <AlertTriangle size={12} style={{ verticalAlign: 'middle', marginRight: 4 }} />
                <span>{PROPOSAL_UI_COPY.staleBanner}</span>
                {staleLines.length > 0 && (
                  <div className="ri-muted-note">{staleLines.join(' · ')}</div>
                )}
              </div>
              <button
                type="button"
                className="ri-btn ri-btn-sm"
                disabled={isGenerating}
                onClick={() => startExpand({ force: true })}
              >
                Regenerate
              </button>
            </div>
          )}
        </header>

        {/* Scrollable Body */}
        <div className="ri-drawer-body">
          {state.phase === 'loading' && (
            <div className="ri-muted-note" style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <Loader2 size={14} className="ri-spin" /> Loading proposal…
            </div>
          )}

          {state.phase === 'polling' && (
            <div className="ri-notice">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                <Loader2 size={14} className="ri-spin" /> {PROPOSAL_UI_COPY.busy} — checking for updates…
              </span>
            </div>
          )}

          {isGenerating && (
            <div className="ri-muted-note" style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <Loader2 size={14} className="ri-spin" />
              <span>{state.stageMessage || PROPOSAL_STAGE_LABELS[state.stage] || 'Generating…'}</span>
            </div>
          )}

          {state.error && (
            <div className="ri-notice ri-notice-error" role="alert">
              <span>{state.error.message}</span>
              <div className="ri-notice-actions">
                {state.error.action === 'configure' && (
                  <button type="button" className="ri-btn ri-btn-sm" onClick={() => navigate('/settings')}>
                    {state.error.actionLabel}
                  </button>
                )}
                {state.error.action === 'retry' && (
                  <button type="button" className="ri-btn ri-btn-sm" onClick={() => startExpand({ force: true })}>
                    {state.error.actionLabel}
                  </button>
                )}
                {state.error.action === 'close' && (
                  <button type="button" className="ri-btn ri-btn-sm" onClick={onClose}>
                    Close
                  </button>
                )}
              </div>
            </div>
          )}

          {saveError && (
            <div className="ri-conflict-box" role="alert">
              <span>{saveError}</span>
              {conflictText && (
                <>
                  <button
                    type="button"
                    className="ri-btn ri-btn-sm"
                    style={{ width: 'fit-content' }}
                    onClick={async () => {
                      const res = await fetchProposal(runId, ideaId);
                      if (res.record) {
                        setState(hydrateProposalRecord(res.record));
                        setEditing(false);
                        setSaveError(null);
                      }
                    }}
                  >
                    Reload latest
                  </button>
                  <div className="ri-muted-note">Your unsaved edits (copy before discarding):</div>
                  <textarea className="ri-textarea" readOnly value={conflictText} rows={5} />
                </>
              )}
            </div>
          )}

          {/* Top Prior-art check box */}
          {(state.proposal?.prior_art_note || closest.length > 0) && (
            <section className="ri-closest">
              <button
                type="button"
                className="ri-btn ri-btn-ghost ri-btn-sm"
                style={{ justifyContent: 'space-between', width: '100%', padding: '2px 0' }}
                onClick={() => setPriorOpen((o) => !o)}
              >
                <span className="ri-closest-heading">Prior-art check</span>
                {priorOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
              </button>
              {state.proposal?.prior_art_note && (
                <div className="ri-closest-meta">{state.proposal.prior_art_note}</div>
              )}
              {priorOpen && closest.length > 0 && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 4 }}>
                  {closest.map((cp, idx) => {
                    const href = cp.url || cp.pdf_url || (cp.doi ? `https://doi.org/${cp.doi}` : null);
                    const quote = cp.quote_verified && cp.quote ? cp.quote : '';
                    return (
                      <div key={cp.doi || cp.title || idx} className="ri-closest-item" title={quote || undefined}>
                        <div className="ri-closest-top">
                          {href ? (
                            <a href={href} target="_blank" rel="noopener noreferrer" className="ri-closest-link">
                              {cp.title} <ExternalLink size={11} style={{ verticalAlign: 'middle' }} />
                            </a>
                          ) : (
                            <span style={{ fontWeight: 500 }}>{cp.title}</span>
                          )}
                          {cp.year && <span className="ri-closest-meta">({cp.year})</span>}
                          <span className="ri-strategy-chip">{CLOSEST_LABEL_MAP[cp.label] || cp.label || 'related'}</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          )}

          {/* Sections in contract order */}
          {(state.proposal || isGenerating) &&
            PROPOSAL_SECTION_ORDER.map((key) => {
              const isList = LIST_SECTION_KEYS.includes(key);
              const sec = sections[key];
              const hasContent = isList ? Boolean(sec?.items?.length) : Boolean(sec?.text);
              const isPending = isGenerating && !hasContent;
              const isEdited = state.editedSections.includes(key);
              const chips = resolveGroundingChips(sec?.grounding, idea);

              if (!isGenerating && !editing && !hasContent) return null;

              return (
                <section key={key} className="ri-drawer-section">
                  <div className="ri-drawer-section-head">
                    <h3 className="ri-drawer-section-title">
                      <span>{PROPOSAL_SECTION_TITLES[key] || key}</span>
                      {isEdited && <span className="ri-edited-dot" title="Edited" />}
                      {key === 'expected_outcomes' && (
                        <span className="ri-muted-note" style={{ fontWeight: 400 }}>
                          {PROPOSAL_UI_COPY.expectedOutcomesNote}
                        </span>
                      )}
                    </h3>
                    {!editing && !isList && hasContent && (
                      <button
                        type="button"
                        className="ri-btn ri-btn-ghost ri-btn-sm ri-section-copy-btn"
                        aria-label={`Copy ${PROPOSAL_SECTION_TITLES[key]}`}
                        onClick={() => handleCopySection(sec.text)}
                      >
                        <Copy size={12} />
                      </button>
                    )}
                  </div>

                  {isPending && (
                    <div className="ri-skeleton-block" aria-label="Loading section">
                      <div className="ri-skeleton-line" />
                      <div className="ri-skeleton-line short" />
                    </div>
                  )}

                  {!isPending && editing && draft && (
                    isList ? (
                      <div className="ri-list-items">
                        {(draft[key]?.items || []).map((it, idx) => (
                          <div key={idx} className="ri-edit-list-row">
                            <input
                              className="ri-input"
                              placeholder="Name"
                              value={it.name}
                              onChange={(e) => {
                                const nextItems = [...draft[key].items];
                                nextItems[idx] = { ...nextItems[idx], name: e.target.value };
                                setDraft({ ...draft, [key]: { items: nextItems } });
                              }}
                            />
                            <input
                              className="ri-input"
                              placeholder="Note (optional)"
                              value={it.note}
                              onChange={(e) => {
                                const nextItems = [...draft[key].items];
                                nextItems[idx] = { ...nextItems[idx], note: e.target.value };
                                setDraft({ ...draft, [key]: { items: nextItems } });
                              }}
                            />
                            <button
                              type="button"
                              className="ri-btn ri-btn-ghost ri-btn-sm"
                              aria-label="Remove item"
                              onClick={() => {
                                const nextItems = draft[key].items.filter((_, i) => i !== idx);
                                setDraft({ ...draft, [key]: { items: nextItems } });
                              }}
                            >
                              <X size={13} />
                            </button>
                          </div>
                        ))}
                        {(draft[key]?.items || []).length < MAX_LIST_ITEMS && (
                          <button
                            type="button"
                            className="ri-btn ri-btn-sm"
                            style={{ width: 'fit-content' }}
                            onClick={() => {
                              const nextItems = [...(draft[key]?.items || []), { name: '', note: '', source: 'suggested' }];
                              setDraft({ ...draft, [key]: { items: nextItems } });
                            }}
                          >
                            <Plus size={12} /> Add item
                          </button>
                        )}
                        {fieldErrors[key] && (
                          <span className="ri-muted-note" style={{ color: 'var(--accent-rose)' }}>
                            {fieldErrors[key]}
                          </span>
                        )}
                      </div>
                    ) : (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        <textarea
                          className="ri-textarea"
                          rows={key === 'proposed_method' || key === 'experiment_plan' ? 5 : 3}
                          value={draft[key]?.text || ''}
                          onChange={(e) => setDraft({ ...draft, [key]: { text: e.target.value } })}
                        />
                        <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11 }}>
                          <span style={{ color: 'var(--accent-rose)' }}>{fieldErrors[key] || ''}</span>
                          <span className="ri-muted-note">
                            {(draft[key]?.text || '').length}/{MAX_SECTION_TEXT_CHARS}
                          </span>
                        </div>
                      </div>
                    )
                  )}

                  {!isPending && !editing && hasContent && (
                    isList ? (
                      <div className="ri-list-items">
                        {sec.items.map((it, idx) => {
                          const tag = getSourceTagMeta(it.source);
                          return (
                            <div key={`${it.name}-${idx}`} className="ri-list-row">
                              <div>
                                <strong>{it.name}</strong>
                                {it.note && <span className="ri-muted-note"> — {it.note}</span>}
                              </div>
                              <span
                                className={`ri-source-tag ${tag.suggested ? 'ri-source-tag--suggested' : ''}`}
                                title={tag.tooltip}
                              >
                                {tag.label}
                              </span>
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      <MarkdownRenderer content={sec.text} />
                    )
                  )}

                  {chips.length > 0 && (
                    <div className="ri-grounding-row">
                      {chips.map((c) =>
                        c.href ? (
                          <a
                            key={c.key}
                            href={c.href}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="ri-grounding-chip ri-grounding-chip--link"
                            title={c.tooltip}
                          >
                            {c.label}
                          </a>
                        ) : (
                          <span key={c.key} className="ri-grounding-chip" title={c.tooltip}>
                            {c.label}
                          </span>
                        )
                      )}
                    </div>
                  )}
                </section>
              );
            })}

          {/* Partial Draft recovery CTA */}
          {state.status === 'partial' && !isGenerating && (
            <div className="ri-notice">
              <span>This proposal stopped before finishing and was saved as a draft.</span>
              <button type="button" className="ri-btn ri-btn-sm" onClick={() => startExpand({ force: true })}>
                Generate again
              </button>
            </div>
          )}

          {/* Collapsible Notes / Warnings */}
          {warnings.length > 0 && (
            <section className="ri-closest">
              <button
                type="button"
                className="ri-btn ri-btn-ghost ri-btn-sm"
                style={{ justifyContent: 'space-between', width: '100%', padding: '2px 0' }}
                onClick={() => setNotesOpen((o) => !o)}
              >
                <span className="ri-closest-heading">Notes ({warnings.length})</span>
                {notesOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
              </button>
              {notesOpen && (
                <ul style={{ margin: '4px 0 0', paddingLeft: 18, fontSize: 12, color: 'var(--text-secondary)' }}>
                  {warnings.map((w, i) => (
                    <li key={i}>{w}</li>
                  ))}
                </ul>
              )}
            </section>
          )}
        </div>

        {/* Footer meta */}
        {state.proposal && (
          <footer className="ri-drawer-footer">
            <span>
              {state.provider ? `${state.provider}` : ''}
              {state.model ? ` · ${state.model}` : ''}
            </span>
            <span>
              {state.createdAt ? new Date(state.createdAt).toLocaleString() : ''}
              {state.version != null ? ` · v${state.version}` : ''}
            </span>
          </footer>
        )}
      </aside>
    </>
  );
}
