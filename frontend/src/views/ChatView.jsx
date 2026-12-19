import React, { useState, useRef, useEffect, useCallback } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { useApp } from '../context/AppContext';
import { EvidenceInspectionPanel, EvidenceDrawer } from '../components/reader/EvidenceDrawer';
import ModelConfigModal from '../components/modals/ModelConfigModal';
import ChatSidebar from '../components/chat/ChatSidebar';
import ChatHeader from '../components/chat/ChatHeader';
import ChatMessageList from '../components/chat/ChatMessageList';
import ChatComposer from '../components/chat/ChatComposer';
import {
  fetchChatThreads,
  createRemoteChatThread,
  renameRemoteChatThread,
  deleteRemoteChatThread,
  fetchThreadMessages,
  migrateLegacyChatThreadsOnce,
  normalizeChatCitations,
  getPaperIdentity,
} from '../utils/researchState';
import { uploadSinglePdf } from '../utils/paperActions';

const SUGGESTED_ACTIONS = [
  {
    title: 'Summarize this paper',
    prompt: 'Provide a concise academic summary of this paper: problem statement, core method, main experiments, and primary takeaway.',
  },
  {
    title: 'Explain methodology',
    prompt: 'Explain the core methodology, architecture, and key algorithmic steps introduced in this work.',
  },
  {
    title: 'Identify limitations',
    prompt: 'Identify the key limitations, unaddressed assumptions, failure modes, and open research directions.',
  },
  {
    title: 'Extract key findings',
    prompt: 'Extract the main empirical findings, reported metrics, datasets, and baseline comparisons.',
  },
];

const RESEARCH_MODES = [
  { value: 'auto', label: 'Auto' },
  { value: 'paper', label: 'Paper' },
  { value: 'research', label: 'Research' },
];

const getStorage = () => (typeof localStorage !== 'undefined' ? localStorage : null);

const EMPTY_THREAD_META = {
  messages: [],
  hasMore: false,
  nextBeforeId: null,
  loaded: false,
  loading: false,
  loadingOlder: false,
  error: null,
};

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
    removeSelectedPaper,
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
  const [settingsOpen, setSettingsOpen] = useState(false);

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
  const [drawerSources, setDrawerSources] = useState(null);

  const [providers, setProviders] = useState([]);
  const [selectedProviderId, setSelectedProviderId] = useState('');
  const [selectedModel, setSelectedModel] = useState('');
  const [configModalOpen, setConfigModalOpen] = useState(false);

  const fileInputRef = useRef(null);

  const loadProviders = useCallback(async () => {
    try {
      const res = await fetch('/api/v1/settings/providers');
      if (!res.ok) return;
      const data = await res.json();
      const list = Array.isArray(data?.providers) ? data.providers : [];
      setProviders(list);
      const preferred =
        list.find((p) => p.provider_id === selectedProviderId && p.has_key) ||
        list.find((p) => p.has_key) ||
        list[0];
      if (preferred) {
        if (!selectedProviderId) setSelectedProviderId(preferred.provider_id);
        if (!selectedModel && preferred.model) setSelectedModel(preferred.model);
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
          timestamp: m.created_at,
        }));

        setThreadMessagesMap((prev) => {
          const cur = prev[threadId] || EMPTY_THREAD_META;
          let nextMessages = normalized;
          if (isOlder) {
            const existingIds = new Set(cur.messages.map((m) => m.id));
            const uniqueOlder = normalized.filter((m) => !existingIds.has(m.id));
            nextMessages = [...uniqueOlder, ...cur.messages];
          } else if (cur.messages && cur.messages.length > 0) {
            // Preserve any optimistic local messages sent while the initial fetch was in flight
            const fetchedIds = new Set(normalized.map((m) => m.id));
            const optimistic = cur.messages.filter((m) => !fetchedIds.has(m.id));
            nextMessages = [...normalized, ...optimistic];
          }
          return {
            ...prev,
            [threadId]: {
              ...cur,
              messages: nextMessages,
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
              error: err?.message || 'Failed to load conversation messages.',
            },
          };
        });
      }
    },
    [activeReaderPaper]
  );

  const loadWorkspaceThreads = useCallback(
    async (preferredThreadId = null) => {
      if (threadsAbortRef.current) {
        threadsAbortRef.current.abort();
      }
      const controller = new AbortController();
      threadsAbortRef.current = controller;

      setLoadingThreads(true);
      setThreadsError(null);

      try {
        if (!migrationRanRef.current) {
          try {
            await migrateLegacyChatThreadsOnce({ storage: getStorage() });
            migrationRanRef.current = true;
          } catch (migErr) {
            setChatError(migErr?.message || 'Failed to migrate legacy browser chat history.');
          }
        }

        const data = await fetchChatThreads(activeWsId, {
          limit: 50,
          offset: 0,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;

        const list = data.threads;
        setThreads(list);
        const requestedId =
          preferredThreadId ||
          new URLSearchParams(location.search).get('thread');
        const targetId =
          (requestedId && list.some((t) => t.id === requestedId) ? requestedId : null) ||
          list[0]?.id ||
          null;
        setActiveThreadId(targetId);

        if (targetId) {
          loadMessagesForThread(targetId);
        }
      } catch (err) {
        if (err?.name === 'AbortError') return;
        setThreadsError(err?.message || 'Failed to load chat threads.');
      } finally {
        if (threadsAbortRef.current === controller) {
          setLoadingThreads(false);
        }
      }
    },
    [activeWsId, location.search, loadMessagesForThread]
  );

  // Load server threads on mount and when active workspace changes
  useEffect(() => {
    if (loadedWsKeyRef.current === activeWsKey) return;
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    loadedWsKeyRef.current = activeWsKey;
    setLoading(false);
    setStreaming(false);
    setChatError(null);
    loadWorkspaceThreads();
  }, [activeWsKey, loadWorkspaceThreads]);

  useEffect(() => {
    return () => {
      if (threadsAbortRef.current) threadsAbortRef.current.abort();
      if (messagesAbortRef.current) messagesAbortRef.current.abort();
    };
  }, []);

  const updateThreadMessages = useCallback((threadId, updater) => {
    setThreadMessagesMap((prev) => {
      const cur = prev[threadId] || EMPTY_THREAD_META;
      const nextMsgs = typeof updater === 'function' ? updater(cur.messages || []) : updater;
      return {
        ...prev,
        [threadId]: {
          ...cur,
          messages: nextMsgs,
          loaded: true,
        },
      };
    });
  }, []);

  const refreshThreadMetadataQuietly = useCallback(async () => {
    const requestWsKey = activeWsKey;
    try {
      const data = await fetchChatThreads(activeWsId, { limit: 50, offset: 0 });
      if (loadedWsKeyRef.current === requestWsKey) {
        setThreads(data.threads);
      }
    } catch {
      // Non-fatal metadata refresh after message generation
    }
  }, [activeWsId, activeWsKey]);

  const handleNewThread = async () => {
    setChatError(null);
    try {
      const created = await createRemoteChatThread({
        workspaceId: activeWsId,
        title: 'New Chat',
      });
      setThreads((prev) => [created, ...prev]);
      setThreadMessagesMap((prev) => ({
        ...prev,
        [created.id]: { ...EMPTY_THREAD_META, loaded: true },
      }));
      setActiveThreadId(created.id);
      if (typeof window !== 'undefined' && window.innerWidth < 768) {
        setShowThreadSidebar(false);
      }
    } catch (err) {
      setChatError(err?.message || 'Failed to create new chat thread.');
    }
  };

  const handleRenameThread = async (threadId, newTitle) => {
    const clean = String(newTitle || '').trim();
    if (!clean) return;
    const previousThreads = threads;
    setThreads((prev) =>
      prev.map((t) => (t.id === threadId ? { ...t, title: clean } : t))
    );
    try {
      const updated = await renameRemoteChatThread(threadId, clean);
      setThreads((prev) => prev.map((t) => (t.id === threadId ? updated : t)));
    } catch (err) {
      setThreads(previousThreads);
      setChatError(err?.message || 'Failed to rename chat thread.');
    }
  };

  const handleDeleteThread = async (threadId) => {
    const previousThreads = threads;
    const previousActiveId = activeThreadId;
    const remaining = threads.filter((t) => t.id !== threadId);

    setThreads(remaining);
    if (activeThreadId === threadId) {
      const nextId = remaining[0]?.id || null;
      setActiveThreadId(nextId);
      if (nextId && !threadMessagesMap[nextId]?.loaded) {
        loadMessagesForThread(nextId);
      }
    }

    try {
      await deleteRemoteChatThread(threadId);
    } catch (err) {
      setThreads(previousThreads);
      setActiveThreadId(previousActiveId);
      setChatError(err?.message || 'Failed to delete chat thread.');
    }
  };

  const handleStop = () => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setLoading(false);
    setStreaming(false);
  };

  const primaryPaperId = activeReaderPaper ? getPaperIdentity(activeReaderPaper) : null;

  const handleOpenCitationInReader = (citation) => {
    const paperToOpen = activeReaderPaper || (selectedPapers && selectedPapers[0]) || null;
    const targetPaperId = citation?.paper_id || (paperToOpen ? getPaperIdentity(paperToOpen) : null);
    if (paperToOpen) {
      setActiveReaderPaper(paperToOpen);
    }
    if (targetPaperId) {
      navigateToCitation({
        paperId: targetPaperId,
        page: citation.page || 1,
        excerpt: citation.quote || citation.excerpt || '',
        highlight_rects: citation.highlight_rects || [],
      });
    }
    setActiveCitation(null);
    setDrawerSources(null);
    navigate(targetPaperId ? `/pdf-inspector?paper=${encodeURIComponent(targetPaperId)}` : '/pdf-inspector');
  };

  const streamMessage = async (targetThreadId, newHistory, assistantId, signal) => {
    const streamRes = await fetch('/api/v1/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal,
      body: JSON.stringify({
        thread_id: targetThreadId,
        messages: newHistory.map((m) => ({ role: m.role, content: m.content })),
        provider: selectedProviderId || undefined,
        model: selectedModel || undefined,
        paper_referenced: activeReaderPaper?.title || null,
        mode: researchMode,
      }),
    });
    if (!streamRes.ok || !streamRes.body) {
      throw new Error(`Stream request failed (${streamRes.status})`);
    }

    setStreaming(true);
    updateThreadMessages(targetThreadId, (prev) => [
      ...prev,
      { id: assistantId, role: 'assistant', content: '', timestamp: new Date().toISOString() },
    ]);

    const reader = streamRes.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let accumulated = '';

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';
      for (const rawLine of lines) {
        const line = rawLine.trim();
        if (!line.startsWith('data:')) continue;
        const jsonText = line.slice(5).trim();
        if (!jsonText) continue;
        try {
          const evt = JSON.parse(jsonText);
          if (evt?.content) {
            accumulated += evt.content;
            updateThreadMessages(targetThreadId, (prev) =>
              prev.map((m) => (m.id === assistantId ? { ...m, content: accumulated } : m))
            );
          }
        } catch {
          // Ignore non-JSON keepalive lines
        }
      }
    }
    return accumulated;
  };

  const sendMessageInternal = async (queryText, existingHistory, explicitThreadId = null) => {
    const targetThreadId = explicitThreadId || activeThread?.id;
    if (!targetThreadId) return;

    const controller = new AbortController();
    abortControllerRef.current = controller;
    setLoading(true);
    setStreaming(false);
    setChatError(null);

    const sanitizedHistory = existingHistory
      .filter((m) => !m?.isError)
      .map((m) => ({
        role: m.role,
        content: m.content,
      }));
    const assistantId = `assistant-${Date.now()}`;

    try {
      if (!primaryPaperId) {
        try {
          const streamed = await streamMessage(targetThreadId, sanitizedHistory, assistantId, controller.signal);
          if (streamed.trim().length > 0) {
            refreshThreadMetadataQuietly();
            return;
          }
          updateThreadMessages(targetThreadId, (prev) => prev.filter((m) => m.id !== assistantId));
        } catch (streamErr) {
          if (streamErr?.name === 'AbortError') return;
          updateThreadMessages(targetThreadId, (prev) => prev.filter((m) => m.id !== assistantId));
        } finally {
          setStreaming(false);
        }
      }

      const chatPayload = {
        thread_id: targetThreadId,
        messages: sanitizedHistory,
        paper_id: primaryPaperId || null,
        paper_title: activeReaderPaper?.title || null,
        paper_abstract: activeReaderPaper?.abstract || null,
        paper_markdown: activeReaderPaper?.markdown_content || activeReaderPaper?.markdown || null,
        workspace_topic: activeWorkspace?.title || null,
        workspace_id: activeWorkspace?.id || null,
        workspace_memories: workspaceMemories || [],
        provider: selectedProviderId || undefined,
        model: selectedModel || undefined,
        mode: researchMode,
      };

      const res = await fetch('/api/v1/chat/message', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: controller.signal,
        body: JSON.stringify(chatPayload),
      });

      if (!res.ok) {
        const errTxt = await res.text();
        throw new Error(errTxt || `Request failed (${res.status})`);
      }

      const data = await res.json();
      const normalizedCitations = normalizeChatCitations(data.citations, activeReaderPaper);
      updateThreadMessages(targetThreadId, (prev) => [
        ...prev,
        {
          id: assistantId,
          role: 'assistant',
          content: data.response || '',
          paper_referenced: data.paper_referenced || activeReaderPaper?.title || null,
          citations: normalizedCitations,
          web_sources: Array.isArray(data.web_sources) ? data.web_sources : [],
          mode: data.mode || researchMode,
          timestamp: new Date().toISOString(),
        },
      ]);
      refreshThreadMetadataQuietly();
    } catch (err) {
      if (err?.name === 'AbortError') return;
      setChatError(err?.message || 'Unable to reach AI Research engine.');
      updateThreadMessages(targetThreadId, (prev) => [
        ...prev,
        {
          id: assistantId,
          role: 'assistant',
          content: `Request failed: ${err?.message || 'Unknown error.'}`,
          isError: true,
          timestamp: new Date().toISOString(),
        },
      ]);
    } finally {
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null;
      }
      setLoading(false);
      setStreaming(false);
    }
  };

  const handleSendMessage = async (textToSend = null) => {
    const query = (textToSend || input).trim();
    if (!query || loading) return;

    let targetThreadId = activeThread?.id;
    if (!targetThreadId) {
      try {
        const created = await createRemoteChatThread({
          workspaceId: activeWsId,
          title: 'New Chat',
        });
        targetThreadId = created.id;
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

  const handleRetryLast = async () => {
    if (loading || !activeThread) return;
    const withoutError = messages.filter((m, idx) => !(idx === messages.length - 1 && m.isError));
    const lastUser = [...withoutError].reverse().find((m) => m.role === 'user');
    if (!lastUser) return;
    updateThreadMessages(activeThread.id, withoutError);
    await sendMessageInternal(lastUser.content, withoutError);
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
      setUploadNotice(`Grounded on "${res.paper.title}" (${res.paper.total_pages || 1} pages).`);
    } else {
      setUploadError(res.error || 'Upload failed.');
    }

    setUploadingPdf(false);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  const handleProviderChange = (providerId) => {
    setSelectedProviderId(providerId);
    const match = providers.find((p) => p.provider_id === providerId);
    if (match?.model) {
      setSelectedModel(match.model);
    }
  };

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
      />

      <div className="rc-chat-main">
        <ChatHeader
          showThreadSidebar={showThreadSidebar}
          onToggleSidebar={() => setShowThreadSidebar((v) => !v)}
          activeReaderPaper={activeReaderPaper}
          activeWorkspace={activeWorkspace}
          workspaces={workspaces}
          workspaceMemories={workspaceMemories}
          selectedPapers={selectedPapers}
          primaryPaperId={primaryPaperId}
          onSelectWorkspace={switchWorkspace}
          onDeactivateWorkspace={deactivateWorkspace}
          onSetPrimaryPaper={(p) => setActiveReaderPaper(p)}
          onDetachPrimaryPaper={() => setActiveReaderPaper(null)}
          onRemoveSelectedPaper={removeSelectedPaper}
          onOpenReader={() => navigate(`/pdf-inspector?paper=${encodeURIComponent(primaryPaperId || '')}`)}
          settingsOpen={settingsOpen}
          onToggleSettings={() => setSettingsOpen((v) => !v)}
          onCloseSettings={() => setSettingsOpen(false)}
          researchMode={researchMode}
          researchModes={RESEARCH_MODES}
          onChangeMode={setResearchMode}
          providers={providers}
          selectedProviderId={selectedProviderId}
          onChangeProvider={handleProviderChange}
          onOpenConfigModal={() => setConfigModalOpen(true)}
        />

        {(uploadError || chatError) && (
          <div className="rc-chat-error-banner" role="alert">
            {uploadError || chatError}
          </div>
        )}
        {uploadNotice && !uploadError && (
          <div
            style={{
              margin: '8px auto 0',
              width: 'min(768px, calc(100% - 32px))',
              padding: '7px 12px',
              borderRadius: 8,
              background: 'rgba(16, 185, 129, 0.1)',
              color: 'var(--accent-emerald)',
              fontSize: 12,
            }}
            role="status"
          >
            {uploadNotice}
          </div>
        )}

        <ChatMessageList
          messages={messages}
          loading={loading}
          streaming={streaming}
          loadingMessages={activeThreadState.loading}
          loadingOlder={activeThreadState.loadingOlder}
          hasMoreMessages={activeThreadState.hasMore}
          messagesError={activeThreadState.error}
          copiedIndex={copiedIndex}
          suggestedActions={SUGGESTED_ACTIONS}
          onSendPrompt={handleSendMessage}
          onCopyMessage={handleCopyMessage}
          onRetryLast={handleRetryLast}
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
          onOpenDrawer={(sources) => setDrawerSources(sources)}
        />

        <ChatComposer
          input={input}
          loading={loading}
          streaming={streaming}
          uploadingPdf={uploadingPdf}
          onInputChange={setInput}
          onSend={() => handleSendMessage()}
          onStop={handleStop}
          onAttachClick={() => fileInputRef.current?.click()}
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

      {drawerSources && (
        <EvidenceDrawer
          sources={drawerSources}
          onClose={() => setDrawerSources(null)}
          onOpenPaper={handleOpenCitationInReader}
          onSelectSource={(src) => {
            setDrawerSources(null);
            setActiveCitation(src);
          }}
        />
      )}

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
