import React, { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { useApp } from '../context/AppContext';
import { EvidenceInspectionPanel } from '../components/reader/EvidenceDrawer';
import ModelConfigModal from '../components/modals/ModelConfigModal';
import ChatSidebar from '../components/chat/ChatSidebar';
import ChatHeader from '../components/chat/ChatHeader';
import ChatMessageList from '../components/chat/ChatMessageList';
import ChatComposer from '../components/chat/ChatComposer';
import LibraryPaperPickerModal from '../components/chat/LibraryPaperPickerModal';
import {
  runMockStream,
  isChatMockEnabled,
  getMockProvidersList,
  buildStreamRequestBody,
  sendChatWithStreamFallback,
  streamRegenerate,
  streamEdit,
  sendFeedback,
  apiFeedbackToUi,
} from '../components/chat/streamClient';
import {
  buildParamFields,
  loadGenParams,
  saveGenParams,
  learnUnsupportedParams,
  setProvidersListCapabilities,
} from '../components/chat/genParams';
import {
  fetchChatThreads,
  createRemoteChatThread,
  updateRemoteChatThread,
  renameRemoteChatThread,
  deleteRemoteChatThread,
  fetchThreadMessages,
  migrateLegacyChatThreadsOnce,
  normalizeChatCitations,
  getPaperIdentity,
  MAX_SELECTED_PAPERS,
} from '../utils/researchState';
import { normalizePapersList, removePaperFromScope } from '../components/chat/citationHelpers';
import { uploadSinglePdf } from '../utils/paperActions';
import {
  useIngestStatus,
  ensureIngestion,
  seedUploadedPaperIngest,
  retryPaperIngest,
  cancelPaperIngest,
  getIngestErrorMessage,
} from '../components/chat/ingestStatus';
import EmbedderBanner from '../components/chat/EmbedderBanner';
import {
  useEmbedderStatus,
  requestReindexStale,
  setMockEmbedderScenario,
} from '../components/chat/embedderStatus';
import { warmupScheduler, isWorkspaceDeactivated } from '../utils/workspaceWarmup';

const getStorage = () => (typeof localStorage !== 'undefined' ? localStorage : null);

const PROVIDER_STORAGE_KEY = 'rc_chat_provider';
const MODEL_STORAGE_KEY = 'rc_chat_model';

const EMPTY_THREAD_META = {
  messages: [],
  hasMore: false,
  nextBeforeId: null,
  loaded: false,
  loading: false,
  loadingOlder: false,
  error: null,
};

function isRealMessageId(id) {
  return typeof id === 'number' || /^\d+$/.test(String(id || ''));
}

export default function ChatView() {
  const navigate = useNavigate();
  const location = useLocation();
  const {
    workspaces,
    activeWorkspace,
    switchWorkspace,
    deactivateWorkspace,
    activeReaderPaper,
    setActiveReaderPaper,
    workspaceMemories,
    selectedPapers,
    addSelectedPaper,
    navigateToCitation,
  } = useApp();

  const activeWsId = activeWorkspace?.id || null;
  const activeWsKey = activeWsId || 'default';
  const loadedWsKeyRef = useRef(null);
  const migrationRanRef = useRef(false);
  const threadsAbortRef = useRef(null);
  const messagesAbortRef = useRef(null);
  const abortControllerRef = useRef(null);

  const [threads, setThreads] = useState([]);
  const [activeThreadId, setActiveThreadId] = useState(null);
  const [loadingThreads, setLoadingThreads] = useState(true);
  const [threadsError, setThreadsError] = useState(null);
  const [threadMessagesMap, setThreadMessagesMap] = useState({});
  const [showThreadSidebar, setShowThreadSidebar] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1100 : true
  );

  // Scope state: 'single' | 'selected' | 'library' + paperIds[]
  const [scopeMode, setScopeMode] = useState(() =>
    selectedPapers.length > 1 ? 'selected' : 'single'
  );
  const [paperIds, setPaperIds] = useState(() => {
    if (selectedPapers.length > 1) {
      return selectedPapers.map((p) => getPaperIdentity(p)).filter(Boolean).slice(0, MAX_SELECTED_PAPERS);
    }
    const activeId = getPaperIdentity(activeReaderPaper);
    return activeId ? [activeId] : [];
  });

  // Keep paperIds synced when activeReaderPaper or selectedPapers change externally
  useEffect(() => {
    const activeId = getPaperIdentity(activeReaderPaper);
    if (scopeMode === 'single') {
      setPaperIds(activeId ? [activeId] : []);
    } else if (scopeMode === 'selected') {
      const selIds = selectedPapers
        .map((p) => getPaperIdentity(p))
        .filter(Boolean)
        .slice(0, MAX_SELECTED_PAPERS);
      if (selIds.length > 0) setPaperIds(selIds);
    }
  }, [activeReaderPaper, selectedPapers, scopeMode]);

  const activeThread = threads.find((t) => t.id === activeThreadId) || null;
  const activeThreadState = (activeThreadId && threadMessagesMap[activeThreadId]) || EMPTY_THREAD_META;
  const messages = activeThreadState.messages || [];

  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [chatError, setChatError] = useState(null);
  const [copiedIndex, setCopiedIndex] = useState(null);
  const [uploadingPdf, setUploadingPdf] = useState(false);
  const [uploadError, setUploadError] = useState(null);
  const [uploadNotice, setUploadNotice] = useState(null);

  const [researchMode, setResearchMode] = useState('auto');
  const [activeCitation, setActiveCitation] = useState(null);
  const [feedbackMap, setFeedbackMap] = useState({});

  const [providers, setProviders] = useState([]);
  const [selectedProviderId, setSelectedProviderId] = useState(
    () => getStorage()?.getItem(PROVIDER_STORAGE_KEY) || ''
  );
  const [selectedModel, setSelectedModel] = useState(
    () => getStorage()?.getItem(MODEL_STORAGE_KEY) || ''
  );
  const [genParams, setGenParams] = useState(() =>
    loadGenParams(
      getStorage()?.getItem(PROVIDER_STORAGE_KEY) || '',
      getStorage()?.getItem(MODEL_STORAGE_KEY) || ''
    )
  );
  const [draftSystemPrompt, setDraftSystemPrompt] = useState('');
  const [instructionsOpenSignal, setInstructionsOpenSignal] = useState(0);
  const [openModelSignal, setOpenModelSignal] = useState(0);
  const [openScopeSignal, setOpenScopeSignal] = useState(0);
  const [paperStatesMap, setPaperStatesMap] = useState({});
  const [ingestNote, setIngestNote] = useState(null);
  const [dismissedEmbedderReason, setDismissedEmbedderReason] = useState(null);
  const [reindexError, setReindexError] = useState(null);
  const composerTextareaRef = useRef(null);

  const {
    status: embedderStatus,
    apiAvailable: embedderApiAvailable,
    recoveredBanner: embedderRecoveredBanner,
    refreshNow: refreshEmbedderNow,
    triggerDebouncedRefresh: triggerEmbedderRefresh,
  } = useEmbedderStatus();

  // Warm active workspace indexes once on chat view mount (scheduler dedupes across AppContext)
  const mountWarmupSentRef = useRef(false);
  useEffect(() => {
    if (mountWarmupSentRef.current) return;
    if (!activeWsId || isWorkspaceDeactivated()) return;
    mountWarmupSentRef.current = true;
    warmupScheduler.schedule(activeWsId);
  }, [activeWsId]);

  const trackedIngestIds = useMemo(() => {
    const ids = new Set(paperIds || []);
    const activeId = getPaperIdentity(activeReaderPaper);
    if (activeId) ids.add(activeId);
    for (const p of selectedPapers || []) {
      const id = getPaperIdentity(p);
      if (id) ids.add(id);
    }
    return Array.from(ids);
  }, [paperIds, activeReaderPaper, selectedPapers]);

  const handleIngestTransition = useCallback(
    (pId, _fromState, toState, item) => {
      if (toState === 'ready') {
        setPaperStatesMap((prev) => ({ ...prev, [pId]: 'full_text' }));
        triggerEmbedderRefresh();
        if (activeWsId && !isWorkspaceDeactivated()) {
          warmupScheduler.schedule(activeWsId, { force: true });
        }
        const match = (selectedPapers || []).find((p) => getPaperIdentity(p) === pId);
        const title = match?.title || (getPaperIdentity(activeReaderPaper) === pId ? activeReaderPaper?.title : null) || pId;
        setIngestNote({
          kind: 'ready',
          paperId: pId,
          text: `${title} is ready — full-text answers on your next message`,
        });
      } else if (toState === 'abstract_only') {
        setPaperStatesMap((prev) => ({ ...prev, [pId]: 'abstract_only' }));
      } else if (toState === 'failed') {
        const match = (selectedPapers || []).find((p) => getPaperIdentity(p) === pId);
        const title = match?.title || pId;
        setIngestNote({
          kind: 'failed',
          paperId: pId,
          paper: match || null,
          text: `Couldn't read ${title}: ${getIngestErrorMessage(item?.errorCode, item?.errorMessage)}`,
        });
      }
    },
    [selectedPapers, activeReaderPaper, activeWsId, triggerEmbedderRefresh]
  );

  const ingestStatusMap = useIngestStatus(trackedIngestIds, {
    onTransition: handleIngestTransition,
  });

  const handleRemoveFailingPaper = (msg) => {
    const failingId = msg?.paper_id || primaryPaperId || paperIds[0] || null;
    const { nextPaperIds, nextScopeMode } = removePaperFromScope(paperIds, failingId);
    setPaperIds(nextPaperIds);
    setScopeMode(nextScopeMode);
    if (nextPaperIds.length === 0) {
      setActiveReaderPaper(null);
    } else if (getPaperIdentity(activeReaderPaper) === failingId) {
      const nextPaper = (selectedPapers || []).find((p) => getPaperIdentity(p) === nextPaperIds[0]) || null;
      setActiveReaderPaper(nextPaper);
    }
    requestAnimationFrame(() => composerTextareaRef.current?.focus());
  };

  useEffect(() => {
    setGenParams(loadGenParams(selectedProviderId, selectedModel));
  }, [selectedProviderId, selectedModel]);

  const handleChangeGenParams = (nextParams) => {
    const saved = saveGenParams(selectedProviderId, selectedModel, nextParams);
    setGenParams(saved);
  };

  const handleSaveCustomInstructions = async (threadId, systemPromptText) => {
    if (!threadId) {
      setDraftSystemPrompt(systemPromptText);
      return;
    }
    const updated = await updateRemoteChatThread(threadId, { system_prompt: systemPromptText });
    setThreads((prev) => prev.map((t) => (t.id === threadId ? { ...t, ...updated } : t)));
  };
  const [configModalOpen, setConfigModalOpen] = useState(false);
  const [libraryPickerOpen, setLibraryPickerOpen] = useState(false);

  const fileInputRef = useRef(null);

  const loadProviders = useCallback(async () => {
    try {
      let list = [];
      if (isChatMockEnabled()) {
        list = getMockProvidersList();
      } else {
        const res = await fetch('/api/v1/settings/providers');
        if (!res.ok) return;
        const data = await res.json();
        list = Array.isArray(data?.providers) ? data.providers : [];
      }
      setProvidersListCapabilities(list);
      setProviders(list);
      const preferred =
        list.find((p) => p.provider_id === selectedProviderId && p.has_key) ||
        list.find((p) => p.has_key) ||
        list[0];
      if (preferred) {
        if (!selectedProviderId) {
          setSelectedProviderId(preferred.provider_id);
          getStorage()?.setItem(PROVIDER_STORAGE_KEY, preferred.provider_id);
        }
        if (!selectedModel && preferred.model) {
          setSelectedModel(preferred.model);
          getStorage()?.setItem(MODEL_STORAGE_KEY, preferred.model);
        }
      }
    } catch {
      // Backend falls back to default configured provider
    }
  }, [selectedProviderId, selectedModel]);

  useEffect(() => {
    loadProviders();
  }, []);

  const loadMessagesForThread = useCallback(
    async (threadId, { beforeId = null } = {}) => {
      if (!threadId) return;
      const isOlder = beforeId != null;

      if (!isOlder && messagesAbortRef.current) {
        messagesAbortRef.current.abort();
      }
      const controller = new AbortController();
      if (!isOlder) {
        messagesAbortRef.current = controller;
      }

      setThreadMessagesMap((prev) => {
        const cur = prev[threadId] || EMPTY_THREAD_META;
        return {
          ...prev,
          [threadId]: {
            ...cur,
            loading: !isOlder,
            loadingOlder: isOlder,
            error: null,
          },
        };
      });

      try {
        const page = await fetchThreadMessages(threadId, {
          limit: 50,
          beforeId,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;

        const normalized = page.messages.map((m) => ({
          ...m,
          citations: normalizeChatCitations(m.citations, activeReaderPaper),
          web_sources: Array.isArray(m.web_sources) ? m.web_sources : [],
          papers: normalizePapersList(m.papers),
          paper_ids: Array.isArray(m.paper_ids) ? m.paper_ids : [],
          skipped_papers: Array.isArray(m.skipped_papers) ? m.skipped_papers : [],
          paper_states: Array.isArray(m.paper_states) ? m.paper_states : [],
          timestamp: m.created_at,
        }));

        setFeedbackMap((prev) => {
          const next = { ...prev };
          for (const m of normalized) {
            if (isRealMessageId(m.id) && m.feedback !== undefined) {
              const uiVal = apiFeedbackToUi(m.feedback);
              if (uiVal) next[m.id] = uiVal;
              else delete next[m.id];
            }
          }
          return next;
        });

        setThreadMessagesMap((prev) => {
          const cur = prev[threadId] || EMPTY_THREAD_META;
          const existing = cur.messages || [];
          const merged = isOlder
            ? [
                ...normalized,
                ...existing.filter((e) => !normalized.some((n) => n.id === e.id)),
              ]
            : normalized;
          return {
            ...prev,
            [threadId]: {
              messages: merged,
              hasMore: page.has_more,
              nextBeforeId: page.next_before_id,
              loaded: true,
              loading: false,
              loadingOlder: false,
              error: null,
            },
          };
        });
      } catch (err) {
        if (err?.name === 'AbortError') return;
        setThreadMessagesMap((prev) => {
          const cur = prev[threadId] || EMPTY_THREAD_META;
          return {
            ...prev,
            [threadId]: {
              ...cur,
              loading: false,
              loadingOlder: false,
              error: err?.message || 'Failed to load messages.',
            },
          };
        });
      }
    },
    [activeReaderPaper]
  );

  const loadWorkspaceThreads = useCallback(async () => {
    const requestWsKey = activeWsKey;
    if (threadsAbortRef.current) {
      threadsAbortRef.current.abort();
    }
    const controller = new AbortController();
    threadsAbortRef.current = controller;

    setLoadingThreads(true);
    setThreadsError(null);

    try {
      if (!migrationRanRef.current) {
        migrationRanRef.current = true;
        try {
          await migrateLegacyChatThreadsOnce({ storage: getStorage() });
        } catch (migErr) {
          console.warn('Legacy chat migration failed:', migErr);
        }
      }

      const data = await fetchChatThreads(activeWsId, { signal: controller.signal });
      if (controller.signal.aborted || loadedWsKeyRef.current !== requestWsKey) return;

      const list = Array.isArray(data?.threads) ? data.threads : [];
      setThreads(list);
      setLoadingThreads(false);

      if (list.length > 0) {
        const firstId = list[0].id;
        setActiveThreadId(firstId);
        loadMessagesForThread(firstId);
      } else {
        setActiveThreadId(null);
      }
    } catch (err) {
      if (err?.name === 'AbortError' || loadedWsKeyRef.current !== requestWsKey) return;
      setLoadingThreads(false);
      setThreadsError(err?.message || 'Failed to load conversations.');
    }
  }, [activeWsId, activeWsKey, loadMessagesForThread]);

  useEffect(() => {
    if (loadedWsKeyRef.current !== activeWsKey) {
      loadedWsKeyRef.current = activeWsKey;
      setActiveThreadId(null);
      setThreadMessagesMap({});
      setChatError(null);
      loadWorkspaceThreads();
    }
  }, [activeWsKey, loadWorkspaceThreads]);

  useEffect(() => {
    if (location.state?.paper && getPaperIdentity(location.state.paper)) {
      setActiveReaderPaper(location.state.paper);
      setScopeMode('single');
    }
  }, [location.state, setActiveReaderPaper]);

  useEffect(() => {
    return () => {
      if (abortControllerRef.current) abortControllerRef.current.abort();
      if (threadsAbortRef.current) threadsAbortRef.current.abort();
      loadedWsKeyRef.current = null;
      if (messagesAbortRef.current) messagesAbortRef.current.abort();
    };
  }, []);

  const primaryPaperId =
    scopeMode === 'library'
      ? null
      : paperIds[0] || getPaperIdentity(activeReaderPaper) || null;

  const updateThreadMessages = useCallback((threadId, updater) => {
    if (!threadId) return;
    setThreadMessagesMap((prev) => {
      const cur = prev[threadId] || { ...EMPTY_THREAD_META, loaded: true };
      const nextMsgs = typeof updater === 'function' ? updater(cur.messages || []) : updater;
      return {
        ...prev,
        [threadId]: { ...cur, loaded: true, messages: nextMsgs },
      };
    });
  }, []);

  const refreshThreadMetadataQuietly = useCallback(async () => {
    try {
      const data = await fetchChatThreads(activeWsId);
      const list = Array.isArray(data?.threads) ? data.threads : [];
      if (list.length > 0) setThreads(list);
    } catch {
      // non-fatal
    }
  }, [activeWsId]);

  const reconcileThreadMessageIds = useCallback(
    async (targetThreadId) => {
      if (!targetThreadId || isChatMockEnabled()) return;
      try {
        const page = await fetchThreadMessages(targetThreadId, { limit: 50 });
        const serverMsgs = Array.isArray(page?.messages) ? page.messages : [];
        if (serverMsgs.length === 0) return;
        setThreadMessagesMap((prev) => {
          const cur = prev[targetThreadId];
          if (!cur || !Array.isArray(cur.messages)) return prev;
          const localMsgs = cur.messages;
          const offset = Math.max(0, serverMsgs.length - localMsgs.length);
          const reconciled = localMsgs.map((m, idx) => {
            if (isRealMessageId(m.id)) return m;
            const match = serverMsgs[offset + idx];
            if (match && match.role === m.role) {
              return { ...m, id: match.id };
            }
            return m;
          });
          return {
            ...prev,
            [targetThreadId]: { ...cur, messages: reconciled },
          };
        });
      } catch {
        // non-fatal
      }
    },
    []
  );

  const handleNewThread = async () => {
    if (abortControllerRef.current) abortControllerRef.current.abort();
    setLoading(false);
    setStreaming(false);
    setChatError(null);
    setDraftSystemPrompt('');

    try {
      const created = await createRemoteChatThread({
        workspaceId: activeWsId,
        paperId: primaryPaperId || null,
        title: 'New Chat',
      });
      setThreads((prev) => [created, ...prev]);
      setThreadMessagesMap((prev) => ({
        ...prev,
        [created.id]: { ...EMPTY_THREAD_META, loaded: true },
      }));
      setActiveThreadId(created.id);
      requestAnimationFrame(() => composerTextareaRef.current?.focus());
    } catch (err) {
      setChatError(err?.message || 'Failed to create a new conversation.');
    }
  };

  const handleRenameThread = async (threadId, newTitle) => {
    try {
      const updated = await renameRemoteChatThread(threadId, newTitle);
      setThreads((prev) => prev.map((t) => (t.id === threadId ? updated : t)));
    } catch (err) {
      setChatError(err?.message || 'Failed to rename conversation.');
    }
  };

  const handleDeleteThread = async (threadId) => {
    try {
      await deleteRemoteChatThread(threadId);
    } catch (err) {
      setChatError(err?.message || 'Failed to delete conversation.');
      return;
    }

    const remaining = threads.filter((t) => t.id !== threadId);
    setThreads(remaining);
    setThreadMessagesMap((prev) => {
      const next = { ...prev };
      delete next[threadId];
      return next;
    });

    if (threadId === activeThreadId) {
      if (remaining.length > 0) {
        const nextId = remaining[0].id;
        setActiveThreadId(nextId);
        if (!threadMessagesMap[nextId]?.loaded) {
          loadMessagesForThread(nextId);
        }
      } else {
        setActiveThreadId(null);
      }
    }
  };

  const handleOpenCitationInReader = (cit) => {
    const targetPaperId =
      cit.paper_id || primaryPaperId || getPaperIdentity(activeReaderPaper);
    if (targetPaperId) {
      if (getPaperIdentity(activeReaderPaper) !== targetPaperId) {
        const matched = (selectedPapers || []).find((p) => getPaperIdentity(p) === targetPaperId);
        setActiveReaderPaper(
          matched || { id: targetPaperId, paper_id: targetPaperId, title: cit.paper_title || targetPaperId }
        );
      }
      navigateToCitation({
        paperId: targetPaperId,
        page: cit.page || 1,
        excerpt: cit.excerpt || '',
        highlight_rects: cit.highlight_rects || [],
      });
      navigate(`/pdf-inspector?paper=${encodeURIComponent(targetPaperId)}`);
    } else {
      setActiveCitation(cit);
    }
  };

  const handleStop = () => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setLoading(false);
    setStreaming(false);
    if (activeThreadId) {
      updateThreadMessages(activeThreadId, (prev) =>
        prev.map((m, idx) =>
          idx === prev.length - 1 && m.role !== 'user'
            ? { ...m, isStopped: true, statusMessage: '' }
            : m
        )
      );
    }
  };

  const applyStreamEvent = (targetThreadId, assistantId, ev) => {
    if (ev.type === 'status') {
      updateThreadMessages(targetThreadId, (prev) =>
        prev.map((m) => {
          if (m.id !== assistantId) return m;
          if (ev.payload.stage === 'trimming') {
            return { ...m, trimmingMessage: ev.payload.message || '' };
          }
          return { ...m, statusMessage: ev.payload.message || ev.payload.stage };
        })
      );
    } else if (ev.type === 'sources') {
      const normCits = normalizeChatCitations(ev.payload.citations || [], activeReaderPaper);
      const normPapers = normalizePapersList(ev.payload.papers);
      const pStates = Array.isArray(ev.payload.paper_states) ? ev.payload.paper_states : [];
      if (pStates.length > 0) {
        setPaperStatesMap((prev) => {
          const next = { ...prev };
          for (const ps of pStates) {
            if (ps?.paper_id && ps?.state) next[ps.paper_id] = ps.state;
          }
          return next;
        });
      }
      updateThreadMessages(targetThreadId, (prev) =>
        prev.map((m) =>
          m.id === assistantId
            ? {
                ...m,
                citations: normCits,
                web_sources: ev.payload.web_sources || [],
                papers: normPapers,
                paper_ids: Array.isArray(ev.payload.paper_ids) ? ev.payload.paper_ids : [],
                skipped_papers: Array.isArray(ev.payload.skipped_papers) ? ev.payload.skipped_papers : [],
                paper_states: pStates,
                modeUsed: ev.payload.mode_used || '',
                routerReason: ev.payload.router_reason || '',
                ...(ev.payload.retrieval_mode ? { retrievalMode: ev.payload.retrieval_mode } : {}),
                ...(ev.payload.lexical_reason ? { lexicalReason: ev.payload.lexical_reason } : {}),
              }
            : m
        )
      );
      if (ev.payload.retrieval_mode === 'lexical') {
        triggerEmbedderRefresh();
      }
    } else if (ev.type === 'delta') {
      if (!ev.payload.content) return;
      updateThreadMessages(targetThreadId, (prev) =>
        prev.map((m) =>
          m.id === assistantId
            ? { ...m, content: (m.content || '') + ev.payload.content, statusMessage: '' }
            : m
        )
      );
    } else if (ev.type === 'error') {
      updateThreadMessages(targetThreadId, (prev) =>
        prev.map((m) =>
          m.id === assistantId
            ? {
                ...m,
                errorInfo: ev.payload,
                isStopped: Boolean(m.content),
                statusMessage: '',
              }
            : m
        )
      );
    } else if (ev.type === 'done') {
      if (ev.payload.params?.params_ignored?.length > 0) {
        learnUnsupportedParams(
          ev.payload.provider || selectedProviderId,
          ev.payload.params.params_ignored
        );
      }
      updateThreadMessages(targetThreadId, (prev) =>
        prev.map((m) => {
          if (m.id !== assistantId) return m;
          let trimMsg = m.trimmingMessage || '';
          const ctx = ev.payload.context;
          if (!trimMsg && ctx && (ctx.history_dropped > 0 || ctx.sources_dropped > 0)) {
            const parts = [];
            if (ctx.history_dropped > 0) {
              parts.push(`${ctx.history_dropped} older ${ctx.history_dropped === 1 ? 'message' : 'messages'}`);
            }
            if (ctx.sources_dropped > 0) {
              parts.push(`${ctx.sources_dropped} ${ctx.sources_dropped === 1 ? 'source' : 'sources'}`);
            }
            trimMsg = `Trimmed ${parts.join(' and ')} to fit the model's context`;
          }
          return {
            ...m,
            id: ev.payload.message_id || m.id,
            usage: ev.payload.usage || m.usage || null,
            model: ev.payload.model || m.model || '',
            provider: ev.payload.provider || m.provider || selectedProviderId || '',
            params: ev.payload.params || m.params || null,
            trimmingMessage: trimMsg,
            statusMessage: '',
          };
        })
      );
    }
  };

  const sendMessageInternal = async (queryText, existingHistory, targetThreadId = activeThread?.id) => {
    if (!targetThreadId) return;
    if (abortControllerRef.current) abortControllerRef.current.abort();

    const controller = new AbortController();
    abortControllerRef.current = controller;
    setLoading(true);
    setChatError(null);

    const sanitizedHistory = existingHistory
      .filter((m) => !m?.errorInfo)
      .map((m) => ({
        role: m.role,
        content: m.content,
      }));
    const assistantId = `assistant-${Date.now()}`;
    const startTs = performance.now();

    const appendPlaceholder = () => {
      updateThreadMessages(targetThreadId, (prev) => [
        ...prev,
        {
          id: assistantId,
          role: 'assistant',
          content: '',
          citations: [],
          web_sources: [],
          mode: researchMode,
          timestamp: new Date().toISOString(),
        },
      ]);
    };

    try {
      if (isChatMockEnabled()) {
      setMockEmbedderScenario(text);
    }
      if (isChatMockEnabled()) {
        appendPlaceholder();
        setStreaming(true);
        await runMockStream({
          query: queryText,
          mode: researchMode,
          provider: selectedProviderId || 'agy',
          model: selectedModel || 'gemini-4-hydrogen-medium',
          signal: controller.signal,
          onEvent: (ev) => applyStreamEvent(targetThreadId, assistantId, ev),
        });
        refreshThreadMetadataQuietly();
        return;
      }

      // Route ALL sends (single-paper, multi-paper, library, general) through /api/v1/chat/stream
      appendPlaceholder();
      setStreaming(true);
      const paramFields = buildParamFields(genParams, selectedProviderId);
      const streamBody = buildStreamRequestBody({
        threadId: targetThreadId,
        messages: sanitizedHistory,
        provider: selectedProviderId || undefined,
        model: selectedModel || undefined,
        mode: researchMode,
        primaryPaperId: primaryPaperId || null,
        paperIds,
        paperTitle: activeReaderPaper?.title || null,
        ...paramFields,
      });

      const fallbackPayload = {
        thread_id: targetThreadId,
        messages: sanitizedHistory,
        paper_id: primaryPaperId || null,
        paper_ids: paperIds,
        paper_title: activeReaderPaper?.title || null,
        paper_abstract: activeReaderPaper?.abstract || null,
        paper_markdown: activeReaderPaper?.markdown_content || activeReaderPaper?.markdown || null,
        workspace_topic: activeWorkspace?.title || null,
        workspace_id: activeWorkspace?.id || null,
        workspace_memories: workspaceMemories || [],
        provider: selectedProviderId || undefined,
        model: selectedModel || undefined,
        mode: researchMode,
        ...paramFields,
      };

      const result = await sendChatWithStreamFallback({
        streamBody,
        fallbackPayload,
        signal: controller.signal,
        onEvent: (ev) => applyStreamEvent(targetThreadId, assistantId, ev),
      });

      if (result.transport === 'legacy' && result.data) {
        const data = result.data;
        const normCits = normalizeChatCitations(data.citations, activeReaderPaper);
        const elapsedMs = Math.round(performance.now() - startTs);
        updateThreadMessages(targetThreadId, (prev) =>
          prev.map((m) =>
            m.id === assistantId
              ? {
                  ...m,
                  content: data.response,
                  citations: normCits,
                  web_sources: Array.isArray(data.web_sources) ? data.web_sources : [],
                  paper_referenced: data.paper_referenced,
                  mode: data.mode || researchMode,
                  model: selectedModel || m.model || '',
                  provider: data.provider || selectedProviderId || '',
                  usage: data.usage || { latency_ms: elapsedMs, estimated: true },
                }
              : m
          )
        );
      }

      refreshThreadMetadataQuietly();
      reconcileThreadMessageIds(targetThreadId);
    } catch (err) {
      if (err?.name === 'AbortError') return;
      updateThreadMessages(targetThreadId, (prev) =>
        prev.map((m) =>
          m.id === assistantId
            ? {
                ...m,
                errorInfo: {
                  code: err?.code || 'provider_error',
                  message: err?.message || 'Unable to reach backend.',
                  provider: selectedProviderId,
                  retryable: err?.code !== 'busy',
                },
              }
            : m
        )
      );
    } finally {
      setLoading(false);
      setStreaming(false);
      abortControllerRef.current = null;
    }
  };

  const handleSendMessage = async (overrideText) => {
    const query = (overrideText !== undefined ? overrideText : input).trim();
    if (!query || loading) return;

    let targetThreadId = activeThread?.id;
    if (!targetThreadId) {
      try {
        const created = await createRemoteChatThread({
          workspaceId: activeWsId,
          paperId: primaryPaperId || null,
          title: 'New Chat',
          systemPrompt: draftSystemPrompt,
        });
        targetThreadId = created.id;
        setDraftSystemPrompt('');
        setThreads((prev) => [created, ...prev]);
        setThreadMessagesMap((prev) => ({
          ...prev,
          [created.id]: { ...EMPTY_THREAD_META, loaded: true },
        }));
        setActiveThreadId(created.id);
      } catch (err) {
        setChatError(err?.message || 'Failed to start a chat thread.');
        return;
      }
    }

    const currentMsgs = threadMessagesMap[targetThreadId]?.messages || [];
    const userMsg = {
      id: `user-${Date.now()}`,
      role: 'user',
      content: query,
      timestamp: new Date().toISOString(),
    };

    const newHistory = [...currentMsgs, userMsg];
    updateThreadMessages(targetThreadId, newHistory);
    setInput('');
    await sendMessageInternal(query, newHistory, targetThreadId);
  };

  const handleRegenerate = async () => {
    if (loading || !activeThread?.id) return;
    const threadId = activeThread.id;
    const snapshot = [...messages];
    const lastIdx = snapshot.length - 1;
    const oldAssistant = lastIdx >= 0 && snapshot[lastIdx].role !== 'user' ? snapshot[lastIdx] : null;
    const withoutLastAssistant = oldAssistant ? snapshot.slice(0, lastIdx) : snapshot;
    const lastUser = [...withoutLastAssistant].reverse().find((m) => m.role === 'user');
    if (!lastUser) return;

    if (abortControllerRef.current) abortControllerRef.current.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;
    setLoading(true);
    setStreaming(true);
    setChatError(null);

    const targetId = oldAssistant ? oldAssistant.id : `assistant-${Date.now()}`;
    if (oldAssistant) {
      updateThreadMessages(threadId, (prev) =>
        prev.map((m, idx) =>
          idx === prev.length - 1 ? { ...m, isRegenerating: true, errorInfo: null } : m
        )
      );
    } else {
      updateThreadMessages(threadId, (prev) => [
        ...prev,
        {
          id: targetId,
          role: 'assistant',
          content: '',
          citations: [],
          web_sources: [],
          timestamp: new Date().toISOString(),
        },
      ]);
    }

    let firstDeltaSeen = false;
    let streamErrored = false;

    try {
      for await (const ev of streamRegenerate(
        threadId,
        {
          provider: selectedProviderId || undefined,
          model: selectedModel || undefined,
          mode: researchMode,
          paper_id: primaryPaperId || null,
          paper_ids: paperIds,
          query: lastUser.content,
          ...buildParamFields(genParams, selectedProviderId),
        },
        { signal: controller.signal }
      )) {
        if (ev.type === 'delta' && ev.payload.content) {
          if (!firstDeltaSeen) {
            firstDeltaSeen = true;
            updateThreadMessages(threadId, (prev) =>
              prev.map((m) =>
                m.id === targetId
                  ? {
                      ...m,
                      content: ev.payload.content,
                      isRegenerating: false,
                      errorInfo: null,
                      statusMessage: '',
                    }
                  : m
              )
            );
          } else {
            applyStreamEvent(threadId, targetId, ev);
          }
        } else if (ev.type === 'error') {
          streamErrored = true;
          if (!firstDeltaSeen && oldAssistant) {
            updateThreadMessages(threadId, (prev) =>
              prev.map((m) =>
                m.id === targetId
                  ? { ...oldAssistant, isRegenerating: false, errorInfo: ev.payload, statusMessage: '' }
                  : m
              )
            );
          } else {
            applyStreamEvent(threadId, targetId, ev);
          }
        } else {
          applyStreamEvent(threadId, targetId, ev);
        }
      }
      if (!streamErrored) {
        refreshThreadMetadataQuietly();
        reconcileThreadMessageIds(threadId);
      }
    } catch (err) {
      if (err?.name === 'AbortError') return;
      if (err?.status === 404) {
        // Old backend fallback: client-side replace + resend
        updateThreadMessages(threadId, withoutLastAssistant);
        setLoading(false);
        setStreaming(false);
        abortControllerRef.current = null;
        await sendMessageInternal(lastUser.content, withoutLastAssistant, threadId);
        return;
      }
      const errPayload =
        err?.code === 'busy'
          ? { code: 'busy', message: 'Another response is still generating in this chat', retryable: false }
          : { code: err?.code || 'provider_error', message: err?.message || 'Regenerate failed', retryable: true };
      if (oldAssistant) {
        updateThreadMessages(threadId, (prev) =>
          prev.map((m) =>
            m.id === targetId ? { ...oldAssistant, isRegenerating: false, errorInfo: errPayload } : m
          )
        );
      } else {
        updateThreadMessages(threadId, snapshot);
        setChatError(errPayload.message);
      }
    } finally {
      setLoading(false);
      setStreaming(false);
      abortControllerRef.current = null;
    }
  };

  const handleEditUserMessage = async (targetMsg, newText) => {
    if (loading || !activeThread) return;
    const threadId = activeThread.id;
    const idx = messages.findIndex((m) => m.id === targetMsg.id);
    if (idx === -1) return;

    const snapshot = [...messages];
    const truncated = [
      ...messages.slice(0, idx),
      { ...targetMsg, content: newText, timestamp: new Date().toISOString() },
    ];

    if (!isRealMessageId(targetMsg.id)) {
      updateThreadMessages(threadId, truncated);
      await sendMessageInternal(newText, truncated, threadId);
      return;
    }

    if (abortControllerRef.current) abortControllerRef.current.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;
    setLoading(true);
    setStreaming(true);
    setChatError(null);

    const assistantId = `assistant-${Date.now()}`;
    updateThreadMessages(threadId, [
      ...truncated,
      {
        id: assistantId,
        role: 'assistant',
        content: '',
        citations: [],
        web_sources: [],
        timestamp: new Date().toISOString(),
      },
    ]);

    try {
      for await (const ev of streamEdit(
        targetMsg.id,
        {
          content: newText,
          provider: selectedProviderId || undefined,
          model: selectedModel || undefined,
          mode: researchMode,
          paper_id: primaryPaperId || null,
          paper_ids: paperIds,
          ...buildParamFields(genParams, selectedProviderId),
        },
        { signal: controller.signal }
      )) {
        applyStreamEvent(threadId, assistantId, ev);
      }
      refreshThreadMetadataQuietly();
      reconcileThreadMessageIds(threadId);
    } catch (err) {
      if (err?.name === 'AbortError') return;
      updateThreadMessages(threadId, snapshot);
      setChatError(
        err?.code === 'busy'
          ? 'Another response is still generating in this chat'
          : err?.message || 'Failed to edit message.'
      );
    } finally {
      setLoading(false);
      setStreaming(false);
      abortControllerRef.current = null;
    }
  };

  const handleFeedback = async (msg, value) => {
    if (!isRealMessageId(msg.id)) return;
    const prevVal = feedbackMap[msg.id] || null;
    const nextVal = prevVal === value ? null : value;

    const applyLocal = (val) => {
      setFeedbackMap((prev) => {
        const next = { ...prev };
        if (val) next[msg.id] = val;
        else delete next[msg.id];
        return next;
      });
    };

    applyLocal(nextVal);
    setChatError(null);

    try {
      const res = await sendFeedback(msg.id, nextVal);
      applyLocal(res.feedback);
    } catch (err) {
      if (err?.status === 404) {
        // Old backend fallback: persist locally only on 404
        try {
          const raw = getStorage()?.getItem('rc_chat_feedback_v1');
          const map = raw ? JSON.parse(raw) : {};
          if (nextVal) map[msg.id] = nextVal;
          else delete map[msg.id];
          getStorage()?.setItem('rc_chat_feedback_v1', JSON.stringify(map));
        } catch {
          // ignore quota
        }
        return;
      }
      applyLocal(prevVal);
      setChatError(err?.message || 'Failed to save feedback.');
    }
  };

  const handleCopyMessage = (content, index) => {
    navigator.clipboard.writeText(content);
    setCopiedIndex(index);
    setTimeout(() => setCopiedIndex(null), 2000);
  };

  const handlePdfUpload = async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;

    setUploadingPdf(true);
    setUploadError(null);
    setUploadNotice(null);

    const res = await uploadSinglePdf(file, { topic: activeWorkspace?.title || null });
    if (res.ok && res.paper) {
      setActiveReaderPaper(res.paper);
      addSelectedPaper(res.paper);
      const pid = getPaperIdentity(res.paper);
      if (pid) {
        setScopeMode('single');
        setPaperIds([pid]);
        if (res.ingest) {
          seedUploadedPaperIngest(pid, res.ingest);
        }
      }
      setUploadNotice(`Grounded on "${res.paper.title}" (${res.paper.total_pages || 1} pages).`);
    } else {
      setUploadError(res.error || 'Upload failed.');
    }

    setUploadingPdf(false);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  const handleAddLibraryPaper = (paper) => {
    const pid = getPaperIdentity(paper);
    if (!pid) return;
    addSelectedPaper(paper);
    ensureIngestion([paper], { workspaceId: activeWorkspace?.id || null });
    if (!activeReaderPaper) setActiveReaderPaper(paper);
    setPaperIds((prev) => {
      if (prev.includes(pid)) return prev;
      return [...prev, pid].slice(0, MAX_SELECTED_PAPERS);
    });
    if (paperIds.length >= 1) {
      setScopeMode('selected');
    } else {
      setScopeMode('single');
      setActiveReaderPaper(paper);
    }
  };

  const handleSelectScopeMode = (mode) => {
    if (mode === 'library') {
      // Whole-library scope is not yet supported by the backend
      return;
    }
    setScopeMode(mode);
    if (mode === 'single') {
      const id = getPaperIdentity(activeReaderPaper) || paperIds[0];
      setPaperIds(id ? [id] : []);
    } else if (mode === 'selected') {
      const ids = selectedPapers
        .map((p) => getPaperIdentity(p))
        .filter(Boolean)
        .slice(0, MAX_SELECTED_PAPERS);
      setPaperIds(ids);
    }
  };

  const handleTogglePaperId = (pId, paperObj) => {
    setPaperIds((prev) => {
      if (prev.includes(pId)) {
        return prev.filter((id) => id !== pId);
      }
      if (prev.length >= MAX_SELECTED_PAPERS) return prev;
      if (prev.length === 0 && paperObj) setActiveReaderPaper(paperObj);
      ensureIngestion([paperObj || pId], { workspaceId: activeWorkspace?.id || null });
      return [...prev, pId];
    });
  };

  const handleClearScope = () => {
    setScopeMode('single');
    setPaperIds([]);
    setActiveReaderPaper(null);
  };

  const handleSelectModel = (providerId, modelName) => {
    setSelectedProviderId(providerId);
    setSelectedModel(modelName);
    getStorage()?.setItem(PROVIDER_STORAGE_KEY, providerId);
    getStorage()?.setItem(MODEL_STORAGE_KEY, modelName);
  };

  const scopeTitle =
    scopeMode === 'library'
      ? 'Whole library'
      : activeReaderPaper?.title || activeWorkspace?.title || '';

  return (
    <section id="view-chat" className="rc-chat-shell">
      <ChatSidebar
        threads={threads}
        activeThreadId={activeThread?.id}
        workspaceLabel={activeWorkspace?.title || 'Global'}
        isOpen={showThreadSidebar}
        loadingThreads={loadingThreads}
        threadsError={threadsError}
        onRetryLoadThreads={() => loadWorkspaceThreads()}
        onCloseMobile={() => setShowThreadSidebar(false)}
        onNewThread={handleNewThread}
        onSelectThread={(id) => {
          setActiveThreadId(id);
          setChatError(null);
          if (!threadMessagesMap[id]?.loaded && !threadMessagesMap[id]?.loading) {
            loadMessagesForThread(id);
          }
          if (typeof window !== 'undefined' && window.innerWidth < 768) {
            setShowThreadSidebar(false);
          }
        }}
        onRenameThread={handleRenameThread}
        onDeleteThread={handleDeleteThread}
        onEditThreadInstructions={(thread) => {
          setActiveThreadId(thread.id);
          setInstructionsOpenSignal((n) => n + 1);
        }}
      />

      <div className="rc-chat-main">
        <ChatHeader
          showThreadSidebar={showThreadSidebar}
          onToggleSidebar={() => setShowThreadSidebar((v) => !v)}
          scopeMode={scopeMode}
          paperIds={paperIds}
          activeReaderPaper={activeReaderPaper}
          activeWorkspace={activeWorkspace}
          workspaces={workspaces}
          selectedPapers={selectedPapers}
          activeThread={activeThread}
          draftSystemPrompt={draftSystemPrompt}
          instructionsOpenSignal={instructionsOpenSignal}
          paperStatesMap={paperStatesMap}
          ingestStatusMap={ingestStatusMap}
          openScopeSignal={openScopeSignal}
          onSelectWorkspace={switchWorkspace}
          onDeactivateWorkspace={deactivateWorkspace}
          onSelectScopeMode={handleSelectScopeMode}
          onTogglePaperId={handleTogglePaperId}
          onClearScope={handleClearScope}
          onReadPaper={(paper) => ensureIngestion([paper], { workspaceId: activeWorkspace?.id || null })}
          onRetryPaper={(pId, paper) => retryPaperIngest(pId, paper, activeWorkspace?.id || null)}
          onCancelIngest={(pId) => cancelPaperIngest(pId)}
          onUploadPdfClick={() => fileInputRef.current?.click()}
          onOpenReader={() =>
            navigate(`/pdf-inspector?paper=${encodeURIComponent(primaryPaperId || '')}`)
          }
          onSaveCustomInstructions={handleSaveCustomInstructions}
        />

        {(uploadError || chatError) && (
          <div className="rc-chat-error-banner" role="alert">
            {uploadError || chatError}
          </div>
        )}
        {uploadNotice && !uploadError && (
          <div className="rc-chat-notice-banner" role="status">
            {uploadNotice}
          </div>
        )}

        <ChatMessageList
          messages={messages}
          activeThreadId={activeThread?.id || null}
          loading={loading}
          streaming={streaming}
          loadingMessages={activeThreadState.loading}
          loadingOlder={activeThreadState.loadingOlder}
          hasMoreMessages={activeThreadState.hasMore}
          messagesError={activeThreadState.error}
          copiedIndex={copiedIndex}
          feedbackMap={feedbackMap}
          scopeMode={scopeMode}
          scopeTitle={scopeTitle}
          paperCount={paperIds.length}
          selectedPapers={selectedPapers}
          onSendPrompt={handleSendMessage}
          onCopyMessage={handleCopyMessage}
          onRegenerate={handleRegenerate}
          onEditSave={handleEditUserMessage}
          onFeedback={handleFeedback}
          onLoadOlder={() => {
            if (activeThreadId && activeThreadState.nextBeforeId != null) {
              loadMessagesForThread(activeThreadId, { beforeId: activeThreadState.nextBeforeId });
            }
          }}
          onRetryLoadMessages={() => {
            if (activeThreadId) loadMessagesForThread(activeThreadId);
          }}
          onOpenCitation={(cit) => setActiveCitation(cit)}
          onOpenCitationInReader={handleOpenCitationInReader}
          onOpenConfigModal={() => setConfigModalOpen(true)}
          onNewChat={handleNewThread}
          onOpenModelPicker={() => setOpenModelSignal((n) => n + 1)}
          onRemoveFailingPaper={handleRemoveFailingPaper}
          onOpenScopePopover={() => setOpenScopeSignal((n) => n + 1)}
        />

        {ingestNote && (
          <div
            className={`rc-chat-ingest-note kind-${ingestNote.kind}`}
            role="status"
            aria-live="polite"
          >
            <span>{ingestNote.text}</span>
            <span className="rc-chat-ingest-note-actions">
              {ingestNote.kind === 'failed' && (
                <button
                  type="button"
                  className="rc-ingest-inline-btn"
                  onClick={() => {
                    retryPaperIngest(ingestNote.paperId, ingestNote.paper, activeWorkspace?.id || null);
                    setIngestNote(null);
                  }}
                >
                  Retry
                </button>
              )}
              <button
                type="button"
                className="rc-ingest-inline-btn"
                onClick={() => setIngestNote(null)}
                aria-label="Dismiss notice"
              >
                Dismiss
              </button>
            </span>
          </div>
        )}

        <EmbedderBanner
          status={embedderStatus}
          apiAvailable={embedderApiAvailable}
          hasPaperInScope={trackedIngestIds.length > 0}
          recoveredBanner={embedderRecoveredBanner}
          dismissedReason={dismissedEmbedderReason}
          reindexError={reindexError}
          onDismiss={(reason) => setDismissedEmbedderReason(reason)}
          onCheckAgain={() => {
            setReindexError(null);
            refreshEmbedderNow();
          }}
          onReindexNow={async () => {
            setReindexError(null);
            const res = await requestReindexStale();
            if (!res.ok) {
              setReindexError(res.error);
            } else {
              refreshEmbedderNow();
            }
          }}
        />

        <ChatComposer
          input={input}
          loading={loading}
          streaming={streaming}
          uploadingPdf={uploadingPdf}
          scopeMode={scopeMode}
          paperCount={paperIds.length}
          researchMode={researchMode}
          providers={providers}
          selectedProviderId={selectedProviderId}
          selectedModel={selectedModel}
          genParams={genParams}
          onChangeGenParams={handleChangeGenParams}
          composerTextareaRef={composerTextareaRef}
          openModelSignal={openModelSignal}
          onInputChange={setInput}
          onSend={() => handleSendMessage()}
          onStop={handleStop}
          onUploadPdfClick={() => fileInputRef.current?.click()}
          onAddFromLibraryClick={() => setLibraryPickerOpen(true)}
          onChangeMode={setResearchMode}
          onSelectModel={handleSelectModel}
          onOpenConfigModal={() => setConfigModalOpen(true)}
        />

        <input
          ref={fileInputRef}
          type="file"
          accept="application/pdf"
          onChange={handlePdfUpload}
          disabled={uploadingPdf}
          style={{ display: 'none' }}
        />
      </div>

      {activeCitation && (
        <EvidenceInspectionPanel
          citation={activeCitation}
          onClose={() => setActiveCitation(null)}
          onOpenPaper={handleOpenCitationInReader}
          onBackToAnswer={() => setActiveCitation(null)}
        />
      )}

      <LibraryPaperPickerModal
        isOpen={libraryPickerOpen}
        selectedPaperIds={paperIds}
        onSelectPaper={handleAddLibraryPaper}
        onClose={() => setLibraryPickerOpen(false)}
      />

      {configModalOpen && (
        <ModelConfigModal
          isOpen={configModalOpen}
          onClose={() => {
            setConfigModalOpen(false);
            loadProviders();
          }}
          onSaved={loadProviders}
        />
      )}
    </section>
  );
}
