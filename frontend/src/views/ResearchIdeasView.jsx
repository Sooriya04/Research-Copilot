import React, { useState, useEffect, useMemo, useRef, useCallback, memo } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  Sparkles,
  SlidersHorizontal,
  History,
  Plus,
  X,
  CheckCircle2,
  HelpCircle,
  AlertTriangle,
  XCircle,
  Loader2,
  MinusCircle,
  RefreshCw,
  MoreHorizontal,
  ExternalLink,
  ChevronDown,
  ChevronUp,
  StickyNote,
  Trash2,
  Info,
  Square,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { getPaperIdentity } from '../utils/researchState';
import ProposalDrawer from '../components/ideas/ProposalDrawer';
import '../styles/research-ideas.css';
import {
  PROPOSAL_UI_COPY,
  canDevelopIdea,
  deleteProposal,
  getDevelopButtonLabel,
} from '../utils/noveltyProposals';
import {
  STRATEGY_LABELS,
  STRATEGY_KEYS,
  FILTER_CHIPS,
  MAX_IDEAS_PAPERS,
  MAX_FOCUS_LENGTH,
  MAX_NOTE_LENGTH,
  MIN_IDEAS_COUNT,
  MAX_IDEAS_COUNT,
  VERDICT_INFO_TOOLTIP,
  UI_COPY,
  getStoredChatProvider,
  capSelectedPapers,
  loadIdeasOptions,
  saveIdeasOptions,
  createInitialRunState,
  applyRunSseEvent,
  hydrateStateFromRun,
  buildIdeaCardViewModel,
  computeFilterCounts,
  filterIdeasList,
  formatSummaryBarText,
  resolveDisplayedIdeas,
  listNoveltyRuns,
  getNoveltyRun,
  startNoveltyRunStream,
  recheckIdeaStream,
  patchIdeaNote,
  softDeleteIdea,
  pollRunUntilTerminal,
  isTerminalRunStatus,
} from '../utils/noveltyRuns';

function VerdictIcon({ icon }) {
  if (icon === 'check') return <CheckCircle2 size={13} aria-hidden="true" />;
  if (icon === 'help') return <HelpCircle size={13} aria-hidden="true" />;
  if (icon === 'alert') return <AlertTriangle size={13} aria-hidden="true" />;
  if (icon === 'x') return <XCircle size={13} aria-hidden="true" />;
  if (icon === 'spinner') return <Loader2 size={13} className="ri-spin" aria-hidden="true" />;
  return <MinusCircle size={13} aria-hidden="true" />;
}

const IdeaCard = memo(function IdeaCard({
  idea,
  subStatus,
  runActive,
  rechecking,
  expanded,
  onToggleExpand,
  onHoverChange,
  onRecheck,
  onSaveNote,
  onDelete,
  proposalMeta,
  proposalsAvailable,
  onOpenProposal,
}) {
  const vm = useMemo(() => buildIdeaCardViewModel(idea), [idea]);
  const [menuOpen, setMenuOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [noteOpen, setNoteOpen] = useState(false);
  const [noteDraft, setNoteDraft] = useState(vm.userNote);
  const [noteState, setNoteState] = useState('idle'); // idle | saving | saved | error
  const [openWhyKeys, setOpenWhyKeys] = useState({});
  const noteTimerRef = useRef(null);
  const menuAnchorRef = useRef(null);

  useEffect(() => {
    setNoteDraft(vm.userNote);
  }, [vm.userNote]);

  useEffect(() => () => {
    if (noteTimerRef.current) clearTimeout(noteTimerRef.current);
  }, []);

  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e) => {
      if (menuAnchorRef.current && !menuAnchorRef.current.contains(e.target)) {
        setMenuOpen(false);
        setConfirmDelete(false);
      }
    };
    const onKey = (e) => {
      if (e.key === 'Escape') {
        setMenuOpen(false);
        setConfirmDelete(false);
      }
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [menuOpen]);

  const showClosestInline = vm.closest.length > 0;
  const closestList = expanded ? vm.closest.slice(0, 5) : vm.closest.slice(0, 2);

  const handleSaveNote = async () => {
    setNoteState('saving');
    const ok = await onSaveNote(vm.id, noteDraft);
    setNoteState(ok ? 'saved' : 'error');
    if (ok) {
      if (noteTimerRef.current) clearTimeout(noteTimerRef.current);
      noteTimerRef.current = setTimeout(() => setNoteState('idle'), 2000);
    }
  };

  const toggleWhy = (k) => {
    setOpenWhyKeys((prev) => ({ ...prev, [k]: !prev[k] }));
  };

  const canRecheck = !runActive && !rechecking;
  const showRetryBtn = vm.badge.key === 'failed';
  const showCheckNowBtn = vm.badge.key === 'skipped';

  return (
    <article
      className="ri-card"
      tabIndex={0}
      aria-expanded={expanded}
      onMouseEnter={() => onHoverChange(vm.id, true)}
      onMouseLeave={() => onHoverChange(vm.id, false)}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onToggleExpand(vm.id);
        }
      }}
    >
      {/* Row 1: Title + Strategy + Verdict Badge */}
      <div className="ri-card-row1">
        <div className="ri-card-title-wrap">
          <h3 className="ri-card-title">{vm.title}</h3>
          {vm.strategyLabel && <span className="ri-strategy-chip">{vm.strategyLabel}</span>}
        </div>
        <div className="ri-verdict-col">
          <div className="ri-badge-row">
            <span className={`ri-verdict-badge ${vm.badge.tone}`}>
              <VerdictIcon icon={rechecking ? 'spinner' : vm.badge.icon} />
              <span>{rechecking ? 'Checking…' : vm.badge.label}</span>
            </span>
            <span
              className="ri-info-icon"
              title={VERDICT_INFO_TOOLTIP}
              aria-label={VERDICT_INFO_TOOLTIP}
            >
              <Info size={13} aria-hidden="true" />
            </span>
          </div>
          {subStatus && (vm.badge.key === 'pending' || vm.badge.key === 'running') && (
            <span className="ri-muted-note">{subStatus}</span>
          )}
        </div>
      </div>

      {/* Row 2: Full summary (no clamp) */}
      <p className="ri-card-summary">{vm.summary}</p>

      {/* Verdict template summary + coverage line */}
      {(vm.verdictSummary || vm.coverageLine) && (
        <div className="ri-verdict-meta">
          {vm.verdictSummary && <span>{vm.verdictSummary}</span>}
          {vm.coverageLine && (
            <span title={vm.coverageTooltip} style={{ cursor: 'help', width: 'fit-content' }}>
              {vm.coverageLine}
            </span>
          )}
        </div>
      )}

      {vm.checkError && (
        <div className="ri-muted-note" style={{ color: 'var(--accent-rose)' }}>
          {vm.checkError}
        </div>
      )}

      {/* Basis refs + status tags */}
      {(vm.refs.length > 0 || vm.isAbstract || vm.stale || vm.verdictOld) && (
        <div className="ri-refs-row">
          {vm.refs.map((r) => (
            <span
              key={r.key}
              className="ri-ref-chip"
              title={r.quote ? `${r.paperTitle}\n"${r.quote}"` : r.paperTitle}
            >
              {r.label}
            </span>
          ))}
          {vm.isAbstract && <span className="ri-flag-tag">abstract</span>}
          {vm.stale && (
            <span className="ri-flag-tag warn" title={vm.staleTooltip}>
              <AlertTriangle size={11} aria-hidden="true" />
              {UI_COPY.staleBadge}
            </span>
          )}
          {vm.verdictOld && vm.verdictAgeDays != null && (
            <span className="ri-flag-tag">Check is {vm.verdictAgeDays} days old</span>
          )}
          {proposalMeta?.version != null && (
            <button
              type="button"
              className="ri-proposal-chip"
              onClick={(e) => onOpenProposal(vm.id, e.currentTarget)}
            >
              Proposal v{proposalMeta.version}
            </button>
          )}
        </div>
      )}

      {/* User-meaningful warnings */}
      {vm.warnings.length > 0 && (
        <div className="ri-muted-note">{vm.warnings.join(' · ')}</div>
      )}

      {/* Closest papers */}
      {showClosestInline && (
        <div className={`ri-closest ${vm.defaultExpandClosest ? 'prominent' : ''}`}>
          <div className="ri-closest-heading">Closest literature</div>
          {closestList.map((p) => {
            const whyOpen = vm.defaultExpandClosest ? openWhyKeys[p.key] !== false : Boolean(openWhyKeys[p.key]);
            const href = p.url || p.pdf_url || (p.doi ? `https://doi.org/${p.doi}` : null);
            return (
              <div key={p.key} className="ri-closest-item">
                <div className="ri-closest-top">
                  {href ? (
                    <a
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="ri-closest-link"
                    >
                      {p.title}{' '}
                      <ExternalLink size={11} style={{ verticalAlign: 'middle' }} aria-hidden="true" />
                    </a>
                  ) : (
                    <span style={{ fontWeight: 500 }}>{p.title}</span>
                  )}
                  {p.year && <span className="ri-closest-meta">({p.year})</span>}
                  <span className="ri-strategy-chip">{p.labelText}</span>
                  {p.recent && <span className="ri-flag-tag">recent</span>}
                </div>
                {p.overlapsText && <span className="ri-closest-meta">{p.overlapsText}</span>}
                {(p.verifiedQuote || p.differs) && (
                  <div>
                    <button
                      type="button"
                      className="ri-btn ri-btn-ghost ri-btn-sm"
                      style={{ padding: '2px 4px' }}
                      onClick={() => toggleWhy(p.key)}
                    >
                      {whyOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                      <span>Why</span>
                    </button>
                    {whyOpen && (
                      <div style={{ marginTop: 4 }}>
                        {p.verifiedQuote && (
                          <blockquote className="ri-quote-block">“{p.verifiedQuote}”</blockquote>
                        )}
                        {p.differs && (
                          <div className="ri-closest-meta" style={{ marginTop: 4 }}>
                            {p.differs}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Expanded details */}
      {expanded && (
        <div className="ri-expanded">
          {vm.problem && (
            <div className="ri-detail-row">
              <span className="ri-detail-label">Problem</span>
              <span>{vm.problem}</span>
            </div>
          )}
          {vm.mechanism && (
            <div className="ri-detail-row">
              <span className="ri-detail-label">Mechanism</span>
              <span>{vm.mechanism}</span>
            </div>
          )}
          {vm.setting && (
            <div className="ri-detail-row">
              <span className="ri-detail-label">Setting</span>
              <span>{vm.setting}</span>
            </div>
          )}
          {vm.rationale && (
            <div className="ri-detail-row">
              <span className="ri-detail-label">Rationale</span>
              <span>{vm.rationale}</span>
            </div>
          )}
          {vm.risk && (
            <div className="ri-detail-row">
              <span className="ri-detail-label">Key risk</span>
              <span>{vm.risk}</span>
            </div>
          )}
        </div>
      )}

      {/* Note editor */}
      {noteOpen && (
        <div className="ri-note-box">
          <textarea
            className="ri-textarea"
            maxLength={MAX_NOTE_LENGTH}
            value={noteDraft}
            onChange={(e) => setNoteDraft(e.target.value)}
            placeholder="Write a personal note about this direction…"
            aria-label="Personal note"
          />
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
            <span className="ri-muted-note">
              {noteDraft.length}/{MAX_NOTE_LENGTH}
              {noteState === 'saved' ? ' · Saved' : noteState === 'error' ? ' · Save failed' : ''}
            </span>
            <div style={{ display: 'flex', gap: 6 }}>
              <button type="button" className="ri-btn ri-btn-sm" onClick={() => setNoteOpen(false)}>
                Close
              </button>
              <button
                type="button"
                className="ri-btn ri-btn-primary ri-btn-sm"
                disabled={noteState === 'saving'}
                onClick={handleSaveNote}
              >
                {noteState === 'saving' ? 'Saving…' : 'Save note'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Footer Actions */}
      <div className="ri-card-footer">
        <button
          type="button"
          className="ri-btn ri-btn-ghost ri-btn-sm"
          onClick={() => onToggleExpand(vm.id)}
        >
          {expanded ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
          <span>{expanded ? 'Show less' : 'Details'}</span>
        </button>

        <div className="ri-card-actions">
          <button
            type="button"
            className="ri-btn ri-btn-sm"
            disabled={!canRecheck}
            onClick={() => onRecheck(vm.id)}
          >
            <RefreshCw size={12} className={rechecking ? 'ri-spin' : ''} aria-hidden="true" />
            <span>{showRetryBtn ? 'Retry' : showCheckNowBtn ? 'Check now' : 'Recheck'}</span>
          </button>

          <button
            type="button"
            className="ri-btn ri-btn-sm"
            disabled={!proposalsAvailable || !canDevelopIdea(idea, runActive)}
            title={
              !proposalsAvailable
                ? PROPOSAL_UI_COPY.unavailable
                : runActive
                ? 'Wait for the current run to finish'
                : !canDevelopIdea(idea, runActive)
                ? 'Wait for this idea check to finish'
                : undefined
            }
            onClick={(e) => onOpenProposal(vm.id, e.currentTarget)}
          >
            {getDevelopButtonLabel(Boolean(proposalMeta))}
          </button>

          <div className="ri-popover-anchor" ref={menuAnchorRef}>
            <button
              type="button"
              className="ri-btn ri-btn-ghost ri-btn-sm"
              aria-label="More actions"
              onClick={() => {
                setMenuOpen((o) => !o);
                setConfirmDelete(false);
              }}
            >
              <MoreHorizontal size={14} />
            </button>
            {menuOpen && (
              <div className="ri-popover" style={{ minWidth: 180, padding: 6, gap: 4 }}>
                <button
                  type="button"
                  className="ri-run-item"
                  onClick={() => {
                    setNoteOpen(true);
                    setMenuOpen(false);
                  }}
                >
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <StickyNote size={13} /> {vm.userNote ? 'Edit note' : 'Add note'}
                  </span>
                </button>
                {!confirmDelete ? (
                  <button
                    type="button"
                    className="ri-run-item ri-btn-danger"
                    onClick={() => setConfirmDelete(true)}
                  >
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                      <Trash2 size={13} /> Delete
                    </span>
                  </button>
                ) : (
                  <div style={{ padding: 6, display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <span className="ri-muted-note">Remove this idea from the run?</span>
                    <div style={{ display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                      <button
                        type="button"
                        className="ri-btn ri-btn-sm"
                        onClick={() => setConfirmDelete(false)}
                      >
                        Cancel
                      </button>
                      <button
                        type="button"
                        className="ri-btn ri-btn-sm ri-btn-danger"
                        onClick={() => {
                          setMenuOpen(false);
                          onDelete(vm.id);
                        }}
                      >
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
    </article>
  );
});

export default function ResearchIdeasView() {
  const navigate = useNavigate();
  const { selectedPapers, removeSelectedPaper, activeWorkspace } = useApp();
  const workspaceId = activeWorkspace?.id || null;

  const [available, setAvailable] = useState(true);
  const [runs, setRuns] = useState([]);
  const [runState, setRunState] = useState(createInitialRunState);
  const [options, setOptions] = useState(() => loadIdeasOptions());
  const [optionsOpen, setOptionsOpen] = useState(false);
  const [runsMenuOpen, setRunsMenuOpen] = useState(false);
  const [warningsDismissed, setWarningsDismissed] = useState(false);
  const [filter, setFilter] = useState('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [expandedIds, setExpandedIds] = useState(() => new Set());
  const [hoveredIds, setHoveredIds] = useState(() => new Set());
  const [recheckingIds, setRecheckingIds] = useState(() => new Set());
  const [loadingRuns, setLoadingRuns] = useState(true);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [announcement, setAnnouncement] = useState('');
  const [activeProposalIdeaId, setActiveProposalIdeaId] = useState(null);
  const [proposalMetaByIdea, setProposalMetaByIdea] = useState({});
  const [proposalsAvailable, setProposalsAvailable] = useState(true);

  const abortRef = useRef(null);
  const pollAbortRef = useRef(null);
  const recheckAbortsRef = useRef(new Map());
  const activeRunIdRef = useRef(null);
  const refreshSeqRef = useRef(0);
  const displayedOrderRef = useRef([]);
  const proposalTriggerRef = useRef(null);

  useEffect(() => {
    activeRunIdRef.current = runState.runId;
  }, [runState.runId]);

  const abortAllRechecks = useCallback(() => {
    for (const ctrl of recheckAbortsRef.current.values()) {
      ctrl.abort();
    }
    recheckAbortsRef.current.clear();
  }, []);

  // Close Options/Runs popovers on outside click or Escape
  useEffect(() => {
    if (!optionsOpen && !runsMenuOpen) return;
    const onDown = (e) => {
      if (!e.target.closest?.('.ri-popover-anchor')) {
        setOptionsOpen(false);
        setRunsMenuOpen(false);
      }
    };
    const onKey = (e) => {
      if (e.key === 'Escape') {
        setOptionsOpen(false);
        setRunsMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [optionsOpen, runsMenuOpen]);

  const providerSel = useMemo(() => getStoredChatProvider(), []);
  const { visible: cappedPapers, overflowCount } = useMemo(
    () => capSelectedPapers(selectedPapers, MAX_IDEAS_PAPERS),
    [selectedPapers]
  );

  const isRunning = runState.status === 'running' || runState.backgroundPolling;
  const holdOrder = expandedIds.size > 0 || hoveredIds.size > 0;

  // Persist options changes
  const updateOptions = useCallback((patch) => {
    setOptions((prev) => saveIdeasOptions({ ...prev, ...patch }));
  }, []);

  // Load runs list and most recent run on mount / workspace change
  const refreshRuns = useCallback(
    async ({ autoSelectLatest = false } = {}) => {
      const seq = ++refreshSeqRef.current;
      if (autoSelectLatest) setLoadingRuns(true);
      const res = await listNoveltyRuns({ workspaceId });
      if (seq !== refreshSeqRef.current) return;
      setAvailable(res.available);
      if (!res.available) {
        setLoadingRuns(false);
        return;
      }
      setRuns(res.runs);
      if (autoSelectLatest && res.runs.length > 0) {
        const latest = res.runs[0];
        const loaded = await getNoveltyRun(latest.id);
        if (seq !== refreshSeqRef.current) return;
        if (loaded.run) {
          setRunState(hydrateStateFromRun(loaded.run));
        }
      }
      setLoadingRuns(false);
    },
    [workspaceId]
  );

  useEffect(() => {
    refreshRuns({ autoSelectLatest: true });
    return () => {
      refreshSeqRef.current += 1;
      abortRef.current?.abort();
      pollAbortRef.current?.abort();
      abortAllRechecks();
    };
  }, [refreshRuns, abortAllRechecks]);

  // Poll when a loaded run is still running in the background
  useEffect(() => {
    if (!runState.backgroundPolling || !runState.runId) return;
    const ctrl = new AbortController();
    pollAbortRef.current = ctrl;
    pollRunUntilTerminal(runState.runId, {
      intervalMs: 3000,
      signal: ctrl.signal,
      onUpdate: (runObj) => {
        setRunState((prev) => {
          const next = hydrateStateFromRun(runObj);
          next.backgroundPolling = !isTerminalRunStatus(runObj.status);
          return next;
        });
      },
    });
    return () => ctrl.abort();
  }, [runState.backgroundPolling, runState.runId]);

  // Elapsed timer strictly while a run is active
  useEffect(() => {
    if (!isRunning) {
      setElapsedSec(0);
      return;
    }
    const start = runState.startedAt || Date.now();
    const tick = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - start) / 1000)));
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [isRunning, runState.startedAt]);

  const handleLoadRun = async (runId) => {
    setRunsMenuOpen(false);
    pollAbortRef.current?.abort();
    abortAllRechecks();
    const loaded = await getNoveltyRun(runId);
    if (loaded.run) {
      setWarningsDismissed(false);
      setExpandedIds(new Set());
      setActiveProposalIdeaId(null);
      setProposalMetaByIdea({});
      setRunState(hydrateStateFromRun(loaded.run));
    } else {
      setRunState((prev) => ({
        ...prev,
        error: {
          code: 'not_found',
          message: loaded.notFound ? 'That run is no longer available.' : 'Could not load that run.',
          action: 'none',
          actionLabel: '',
          retryable: false,
        },
      }));
      if (loaded.notFound) refreshRuns();
    }
  };

  const handleNewRunView = () => {
    setRunsMenuOpen(false);
    pollAbortRef.current?.abort();
    abortAllRechecks();
    setExpandedIds(new Set());
    setRunState(createInitialRunState());
  };

  const handleGenerate = async () => {
    if (!available || cappedPapers.length === 0 || isRunning) return;
    pollAbortRef.current?.abort();
    abortRef.current?.abort();
    abortAllRechecks();
    const ctrl = new AbortController();
    abortRef.current = ctrl;

    setWarningsDismissed(false);
    setExpandedIds(new Set());
    setFilter('all');

    const paperIds = cappedPapers.map((p) => getPaperIdentity(p)).filter(Boolean);
    const body = {
      paper_ids: paperIds,
      workspace_id: workspaceId,
      count: options.count,
      strategies: options.strategies,
      check_prior_art: options.check_prior_art,
      recent_months: options.recent_months,
    };
    if (options.focus.trim()) body.focus = options.focus.trim();
    if (providerSel.provider) body.provider = providerSel.provider;
    if (providerSel.model) body.model = providerSel.model;

    setRunState({
      ...createInitialRunState(),
      status: 'running',
      stage: 'ensuring_analysis',
      analysisTotal: paperIds.length,
      paperIds,
      startedAt: Date.now(),
    });

    const outcome = await startNoveltyRunStream(body, {
      signal: ctrl.signal,
      onEvent: (ev, payload) => {
        setRunState((prev) => applyRunSseEvent(prev, ev, payload));
        if (ev === 'verdict' && payload?.idea_id) {
          setAnnouncement(`Literature check updated: ${payload.verdict?.status?.replace(/_/g, ' ') || 'done'}.`);
        }
      },
    });

    if (outcome.aborted) {
      const rid = activeRunIdRef.current;
      setRunState((prev) => ({
        ...prev,
        status: 'cancelled',
        stage: 'done',
        backgroundPolling: false,
      }));
      if (rid) {
        const loaded = await getNoveltyRun(rid);
        if (loaded.run && activeRunIdRef.current === rid) {
          setRunState(hydrateStateFromRun(loaded.run));
        }
      }
    } else if (outcome.error) {
      setRunState((prev) => ({
        ...prev,
        status: prev.ideas.length > 0 ? 'partial' : 'failed',
        stage: 'done',
        backgroundPolling: false,
        error: outcome.error,
      }));
    }
    refreshRuns();
  };

  const handleCancel = () => {
    abortRef.current?.abort();
    pollAbortRef.current?.abort();
  };

  const handleRecheck = useCallback(
    async (ideaId) => {
      if (!runState.runId || isRunning) return;
      recheckAbortsRef.current.get(ideaId)?.abort();
      const ctrl = new AbortController();
      recheckAbortsRef.current.set(ideaId, ctrl);
      setRecheckingIds((prev) => new Set(prev).add(ideaId));
      const body = { recent_months: options.recent_months };
      if (providerSel.provider) body.provider = providerSel.provider;
      if (providerSel.model) body.model = providerSel.model;

      const res = await recheckIdeaStream(runState.runId, ideaId, body, {
        signal: ctrl.signal,
        onEvent: (ev, payload) => {
          setRunState((prev) => applyRunSseEvent(prev, ev, payload));
          if (ev === 'verdict') {
            setAnnouncement(`Recheck complete: ${payload?.verdict?.status?.replace(/_/g, ' ') || 'done'}.`);
          }
        },
      });
      if (recheckAbortsRef.current.get(ideaId) === ctrl) {
        recheckAbortsRef.current.delete(ideaId);
      }
      if (!res.aborted && res.error) {
        setRunState((prev) => ({ ...prev, error: res.error }));
      }
      setRecheckingIds((prev) => {
        const next = new Set(prev);
        next.delete(ideaId);
        return next;
      });
    },
    [runState.runId, isRunning, options.recent_months, providerSel.provider, providerSel.model]
  );

  const handleSaveNote = useCallback(
    async (ideaId, note) => {
      if (!runState.runId) return false;
      const res = await patchIdeaNote(runState.runId, ideaId, note);
      if (res.ok) {
        setRunState((prev) => ({
          ...prev,
          ideas: prev.ideas.map((it) => (it.id === ideaId ? { ...it, user_note: res.note } : it)),
        }));
      }
      return res.ok;
    },
    [runState.runId]
  );

  const handleDeleteIdea = useCallback(
    async (ideaId) => {
      if (!runState.runId) return;
      await deleteProposal(runState.runId, ideaId);
      const res = await softDeleteIdea(runState.runId, ideaId);
      if (res.ok) {
        setProposalMetaByIdea((prev) => {
          const next = { ...prev };
          delete next[ideaId];
          return next;
        });
        if (activeProposalIdeaId === ideaId) {
          setActiveProposalIdeaId(null);
        }
        setRunState((prev) => ({
          ...prev,
          ideas: prev.ideas.filter((it) => it.id !== ideaId),
        }));
      } else {
        setRunState((prev) => ({
          ...prev,
          error: {
            code: 'delete_failed',
            message: 'Could not delete that idea. Please try again.',
            action: 'none',
            actionLabel: '',
            retryable: false,
          },
        }));
      }
    },
    [runState.runId, activeProposalIdeaId]
  );

  const handleOpenProposal = useCallback((ideaId, triggerEl) => {
    proposalTriggerRef.current = triggerEl || null;
    setActiveProposalIdeaId(ideaId);
  }, []);

  const handleCloseProposal = useCallback(() => {
    setActiveProposalIdeaId(null);
    proposalTriggerRef.current?.focus?.();
  }, []);

  const handleProposalMeta = useCallback((ideaId, meta) => {
    setProposalMetaByIdea((prev) => ({ ...prev, [ideaId]: meta }));
  }, []);

  const handleProposalDeleted = useCallback((ideaId) => {
    setProposalMetaByIdea((prev) => {
      const next = { ...prev };
      delete next[ideaId];
      return next;
    });
  }, []);

  const activeProposalIdea = useMemo(
    () => runState.ideas.find((it) => it.id === activeProposalIdeaId) || null,
    [runState.ideas, activeProposalIdeaId]
  );

  const handleToggleExpand = useCallback((id) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const handleHoverChange = useCallback((id, hovering) => {
    setHoveredIds((prev) => {
      const has = prev.has(id);
      if (hovering && has) return prev;
      if (!hovering && !has) return prev;
      const next = new Set(prev);
      if (hovering) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);

  const displayedIdeas = useMemo(() => {
    const filtered = filterIdeasList(runState.ideas, { filter, query: searchQuery });
    const ordered = resolveDisplayedIdeas(filtered, displayedOrderRef.current, { holdOrder });
    displayedOrderRef.current = ordered.map((it) => it.id);
    return ordered;
  }, [runState.ideas, filter, searchQuery, holdOrder]);

  const filterCounts = useMemo(() => computeFilterCounts(runState.ideas), [runState.ideas]);
  const summaryBar = useMemo(() => formatSummaryBarText(runState.ideas), [runState.ideas]);

  const analysisReadyCount = Object.keys(runState.paperStates).length;
  const checkedCount = runState.ideas.filter(
    (it) => it.check_status === 'done' || it.check_status === 'failed' || it.check_status === 'skipped'
  ).length;

  const runningRunFromList = runs.find((r) => r.status === 'running');

  const providerLabel = providerSel.provider
    ? `Using ${providerSel.provider}${providerSel.model ? ` · ${providerSel.model}` : ''}`
    : 'Using default model';

  return (
    <div className={`ri-page ${activeProposalIdea ? 'ri-page--drawer-open' : ''}`}>
      <div className="ri-sr-only" aria-live="polite" aria-atomic="true">
        {announcement}
      </div>

      {/* Header */}
      <header className="ri-header">
        <div className="ri-header-top">
          <div className="ri-title-group">
            <h1 className="ri-title">{UI_COPY.pageTitle}</h1>
            <p className="ri-subtitle">{UI_COPY.pageSubtitle}</p>
          </div>
          <button
            type="button"
            className="ri-provider-pill"
            onClick={() => navigate('/chat')}
            title="Change provider or model in Research Chat"
          >
            <span>{providerLabel}</span>
            <span className="ri-provider-link">Change in chat</span>
          </button>
        </div>

        {/* Selected papers chips */}
        {cappedPapers.length > 0 && (
          <div className="ri-chips-row">
            {cappedPapers.map((p) => {
              const pid = getPaperIdentity(p);
              const title = p.title || pid;
              const pState = isRunning ? runState.paperStates[pid]?.state : null;
              return (
                <span key={pid} className="ri-paper-chip" title={title}>
                  <span className="ri-paper-chip-title">{title}</span>
                  {pState && <span className="ri-paper-chip-state">{pState}</span>}
                  <button
                    type="button"
                    className="ri-paper-chip-remove"
                    aria-label={`Remove ${title}`}
                    disabled={isRunning}
                    onClick={() => removeSelectedPaper?.(pid)}
                  >
                    <X size={12} />
                  </button>
                </span>
              );
            })}
            {overflowCount > 0 && (
              <span className="ri-muted-note">Using first {MAX_IDEAS_PAPERS} ({overflowCount} more selected)</span>
            )}
          </div>
        )}

        {/* Primary actions */}
        <div className="ri-controls-row">
          <button
            type="button"
            className="ri-btn ri-btn-primary"
            disabled={!available || cappedPapers.length === 0 || isRunning}
            title={cappedPapers.length === 0 ? 'Select at least one paper first' : undefined}
            onClick={handleGenerate}
          >
            <Sparkles size={14} aria-hidden="true" />
            <span>Generate ideas</span>
          </button>

          {/* Options popover */}
          <div className="ri-popover-anchor">
            <button
              type="button"
              className="ri-btn"
              disabled={!available}
              onClick={() => {
                setOptionsOpen((o) => !o);
                setRunsMenuOpen(false);
              }}
            >
              <SlidersHorizontal size={14} aria-hidden="true" />
              <span>Options</span>
            </button>
            {optionsOpen && (
              <div className="ri-popover ri-popover-left">
                <label className="ri-field-label">
                  Number of ideas ({MIN_IDEAS_COUNT}–{MAX_IDEAS_COUNT})
                  <input
                    type="number"
                    className="ri-input"
                    min={MIN_IDEAS_COUNT}
                    max={MAX_IDEAS_COUNT}
                    value={options.count}
                    onChange={(e) => updateOptions({ count: Number(e.target.value) })}
                  />
                </label>

                <label className="ri-field-label">
                  Focus ({options.focus.length}/{MAX_FOCUS_LENGTH})
                  <textarea
                    className="ri-textarea"
                    maxLength={MAX_FOCUS_LENGTH}
                    placeholder="Optional: a direction to focus on"
                    value={options.focus}
                    onChange={(e) => updateOptions({ focus: e.target.value })}
                  />
                </label>

                <div className="ri-field-label">
                  Strategies
                  <div className="ri-check-grid">
                    {STRATEGY_KEYS.map((sk) => {
                      const checked = options.strategies.includes(sk);
                      return (
                        <label key={sk} className="ri-check-label">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => {
                              const next = checked
                                ? options.strategies.filter((s) => s !== sk)
                                : [...options.strategies, sk];
                              if (next.length > 0) updateOptions({ strategies: next });
                            }}
                          />
                          <span>{STRATEGY_LABELS[sk]}</span>
                        </label>
                      );
                    })}
                  </div>
                </div>

                <label className="ri-check-label">
                  <input
                    type="checkbox"
                    checked={options.check_prior_art}
                    onChange={(e) => updateOptions({ check_prior_art: e.target.checked })}
                  />
                  <span>Check prior art</span>
                </label>

                <label className="ri-field-label">
                  Recent window
                  <select
                    className="ri-select"
                    value={options.recent_months}
                    onChange={(e) => updateOptions({ recent_months: Number(e.target.value) })}
                  >
                    <option value={6}>Last 6 months</option>
                    <option value={12}>Last 12 months</option>
                    <option value={24}>Last 24 months</option>
                  </select>
                </label>
              </div>
            )}
          </div>

          {/* Runs dropdown */}
          <div className="ri-popover-anchor">
            <button
              type="button"
              className="ri-btn"
              disabled={!available}
              onClick={() => {
                setRunsMenuOpen((o) => !o);
                setOptionsOpen(false);
              }}
            >
              <History size={14} aria-hidden="true" />
              <span>Runs{runs.length > 0 ? ` (${runs.length})` : ''}</span>
            </button>
            {runsMenuOpen && (
              <div className="ri-popover ri-popover-left">
                <button type="button" className="ri-run-item" onClick={handleNewRunView}>
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 500 }}>
                    <Plus size={13} /> New run
                  </span>
                </button>
                {runs.length === 0 ? (
                  <span className="ri-muted-note" style={{ padding: '4px 8px' }}>
                    No previous runs yet.
                  </span>
                ) : (
                  runs.map((r) => (
                    <button
                      key={r.id}
                      type="button"
                      className={`ri-run-item ${runState.runId === r.id ? 'active' : ''}`}
                      onClick={() => handleLoadRun(r.id)}
                    >
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                        <span className={`ri-status-dot ${r.status}`} title={r.status} />
                        <span>
                          {r.created_at ? new Date(r.created_at).toLocaleDateString() : 'Run'} ·{' '}
                          {r.paper_count || r.paper_ids?.length || 0} papers · {r.ideas_count || 0} ideas
                        </span>
                      </span>
                    </button>
                  ))
                )}
              </div>
            )}
          </div>
        </div>
      </header>

      {/* Feature-detect unavailable banner */}
      {!available && (
        <div className="ri-notice ri-notice-warn" role="alert">
          <span>{UI_COPY.unavailableMessage}</span>
        </div>
      )}

      {/* Real event-driven progress panel */}
      {isRunning && (
        <section className="ri-progress" aria-label="Run progress">
          <div className="ri-progress-top">
            <div className="ri-stepper">
              <span
                className={`ri-step ${
                  runState.stage === 'ensuring_analysis'
                    ? 'active'
                    : runState.stage === 'generating' || runState.stage === 'checking'
                    ? 'done'
                    : ''
                }`}
              >
                {runState.stage === 'ensuring_analysis' && <Loader2 size={13} className="ri-spin" />}
                Analyzing papers
                {runState.analysisTotal > 0 ? ` (${analysisReadyCount} of ${runState.analysisTotal})` : ''}
              </span>
              <span
                className={`ri-step ${
                  runState.stage === 'generating'
                    ? 'active'
                    : runState.stage === 'checking'
                    ? 'done'
                    : ''
                }`}
              >
                {runState.stage === 'generating' && <Loader2 size={13} className="ri-spin" />}
                Generating ideas
              </span>
              <span className={`ri-step ${runState.stage === 'checking' ? 'active' : ''}`}>
                {runState.stage === 'checking' && <Loader2 size={13} className="ri-spin" />}
                Checking the literature
                {runState.ideas.length > 0 ? ` (${checkedCount} of ${runState.ideas.length})` : ''}
              </span>
            </div>
            <button type="button" className="ri-btn ri-btn-sm" onClick={handleCancel}>
              <Square size={11} aria-hidden="true" />
              <span>Cancel</span>
            </button>
          </div>
          <div className="ri-step-meta">
            {runState.backgroundPolling ? `${UI_COPY.bgRunningLabel} · ` : ''}
            {runState.statusMessage ? `${runState.statusMessage} · ` : ''}
            {elapsedSec}s elapsed
          </div>
        </section>
      )}

      {/* Cancelled notice */}
      {runState.status === 'cancelled' && (
        <div className="ri-notice">
          <span>{UI_COPY.cancelledNote}</span>
        </div>
      )}

      {/* Inline error notice */}
      {runState.error && (
        <div className="ri-notice ri-notice-error" role="alert">
          <span>{runState.error.message}</span>
          <div className="ri-notice-actions">
            {runState.error.action === 'configure' && (
              <button type="button" className="ri-btn ri-btn-sm" onClick={() => navigate('/settings')}>
                {runState.error.actionLabel}
              </button>
            )}
            {runState.error.action === 'analysis' && (
              <button type="button" className="ri-btn ri-btn-sm" onClick={() => navigate('/analysis')}>
                {runState.error.actionLabel}
              </button>
            )}
            {runState.error.action === 'show_running' && runningRunFromList && (
              <button
                type="button"
                className="ri-btn ri-btn-sm"
                onClick={() => handleLoadRun(runningRunFromList.id)}
              >
                {runState.error.actionLabel}
              </button>
            )}
            {runState.error.action === 'retry' && (
              <button
                type="button"
                className="ri-btn ri-btn-sm"
                disabled={cappedPapers.length === 0 || isRunning}
                onClick={handleGenerate}
              >
                {runState.error.actionLabel}
              </button>
            )}
          </div>
        </div>
      )}

      {/* Dismissible run warnings */}
      {!warningsDismissed && runState.warnings.length > 0 && (
        <div className="ri-notice ri-notice-warn">
          <div>
            <strong>{UI_COPY.warningPrefix}:</strong> {runState.warnings.join(' · ')}
          </div>
          <button
            type="button"
            className="ri-btn ri-btn-ghost ri-btn-sm"
            aria-label="Dismiss warnings"
            onClick={() => setWarningsDismissed(true)}
          >
            <X size={13} />
          </button>
        </div>
      )}

      {/* List controls + Cards */}
      {runState.ideas.length > 0 && (
        <>
          <div className="ri-list-controls">
            <div className="ri-summary-bar">{summaryBar}</div>
            <div className="ri-filter-row">
              <div className="ri-filter-chips" role="tablist" aria-label="Filter ideas by verdict">
                {FILTER_CHIPS.map((fc) => (
                  <button
                    key={fc.key}
                    type="button"
                    role="tab"
                    aria-selected={filter === fc.key}
                    className={`ri-filter-chip ${filter === fc.key ? 'active' : ''}`}
                    onClick={() => setFilter(fc.key)}
                  >
                    <span>{fc.label}</span>
                    <span>{filterCounts[fc.key] ?? 0}</span>
                  </button>
                ))}
              </div>
              <input
                type="search"
                className="ri-input ri-search-input"
                placeholder="Filter by title or summary…"
                aria-label="Filter ideas"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
            </div>
          </div>

          <section className="ri-cards" aria-label="Generated research ideas">
            {displayedIdeas.length === 0 ? (
              <div className="ri-empty" style={{ padding: '28px 20px' }}>
                <p className="ri-empty-body">No ideas match your current filter.</p>
                <button
                  type="button"
                  className="ri-btn ri-btn-sm"
                  onClick={() => {
                    setFilter('all');
                    setSearchQuery('');
                  }}
                >
                  Clear filters
                </button>
              </div>
            ) : (
              displayedIdeas.map((idea) => (
                <IdeaCard
                  key={idea.id}
                  idea={idea}
                  subStatus={runState.checkSubStatus[idea.id] || ''}
                  runActive={isRunning}
                  rechecking={recheckingIds.has(idea.id)}
                  expanded={expandedIds.has(idea.id)}
                  onToggleExpand={handleToggleExpand}
                  onHoverChange={handleHoverChange}
                  onRecheck={handleRecheck}
                  onSaveNote={handleSaveNote}
                  onDelete={handleDeleteIdea}
                  proposalMeta={proposalMetaByIdea[idea.id] || null}
                  proposalsAvailable={proposalsAvailable}
                  onOpenProposal={handleOpenProposal}
                />
              ))
            )}
          </section>
        </>
      )}

      {/* Initial loading state */}
      {loadingRuns && runState.ideas.length === 0 && !isRunning && (
        <div className="ri-muted-note" style={{ textAlign: 'center', padding: '32px 0' }}>
          Loading runs…
        </div>
      )}

      {/* Empty state */}
      {!loadingRuns && runState.ideas.length === 0 && !isRunning && runState.status !== 'failed' && (
        <section className="ri-empty">
          <h2 className="ri-empty-title">{UI_COPY.emptyTitle}</h2>
          <p className="ri-empty-body">
            {cappedPapers.length > 0 ? UI_COPY.emptyBody : UI_COPY.noPapersBody}
          </p>
          {cappedPapers.length > 0 ? (
            <button
              type="button"
              className="ri-btn ri-btn-primary"
              disabled={!available}
              onClick={handleGenerate}
            >
              <Sparkles size={14} aria-hidden="true" />
              <span>Generate ideas</span>
            </button>
          ) : (
            <div style={{ display: 'flex', gap: 8 }}>
              <Link to="/workspaces" className="ri-btn ri-btn-primary">
                Go to Workspaces
              </Link>
              <Link to="/search" className="ri-btn">
                Discover papers
              </Link>
            </div>
          )}
        </section>
      )}
      {activeProposalIdea && runState.runId && (
        <ProposalDrawer
          runId={runState.runId}
          idea={activeProposalIdea}
          onClose={handleCloseProposal}
          onProposalMeta={handleProposalMeta}
          onProposalDeleted={handleProposalDeleted}
          onUnavailable={() => setProposalsAvailable(false)}
        />
      )}
    </div>
  );
}
