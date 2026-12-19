import React, { useState, useRef, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  MessageSquare,
  Upload,
  Brain,
  Settings,
  FileText,
  PanelLeft,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { EvidenceInspectionPanel, EvidenceDrawer } from '../components/reader/EvidenceDrawer';
import ModelConfigModal from '../components/modals/ModelConfigModal';
import ChatSidebar from '../components/chat/ChatSidebar';
import ChatContextIndicator from '../components/chat/ChatContextIndicator';
import ChatMessageList from '../components/chat/ChatMessageList';
import ChatComposer from '../components/chat/ChatComposer';
import {
  MAX_SELECTED_PAPERS,
  createChatThread,
  loadChatThreads,
  saveChatThreads,
  renameChatThread,
  deleteChatThread,
  recordUploadedPapers,
  normalizeChatCitations,
  getPaperIdentity,
} from '../utils/researchState';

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
  {
    title: 'Explain an equation or figure',
    prompt: 'Walk through the central mathematical equations and key figures step-by-step using KaTeX notation.',
  },
];

const RESEARCH_MODES = [
  { value: 'auto', label: 'Auto' },
  { value: 'paper', label: 'Paper' },
  { value: 'research', label: 'Research' },
];

const getStorage = () => (typeof localStorage !== 'undefined' ? localStorage : null);

function initThreadsForWorkspace(wsKey) {
  const loaded = loadChatThreads(wsKey, getStorage());
  if (loaded.length > 0) return loaded;
  return [createChatThread('New conversation', [])];
}

export default function ChatView() {
  const navigate = useNavigate();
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

  const activeWsKey = activeWorkspace?.id || 'default';
  const loadedWsKeyRef = useRef(activeWsKey);
  const abortControllerRef = useRef(null);

  const [threads, setThreads] = useState(() => initThreadsForWorkspace(activeWsKey));
  const [activeThreadId, setActiveThreadId] = useState(() => {
    const initial = initThreadsForWorkspace(activeWsKey);
    return initial[0]?.id || null;
  });
  const [showThreadSidebar, setShowThreadSidebar] = useState(true);

  const activeThread = threads.find((t) => t.id === activeThreadId) || threads[0] || null;
  const messages = activeThread?.messages || [];

  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [chatError, setChatError] = useState(null);
  const [copiedIndex, setCopiedIndex] = useState(null);
  const [uploadingPdf, setUploadingPdf] = useState(false);
  const [uploadError, setUploadError] = useState(null);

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

  // Reload threads when active workspace changes (before persistence runs)
  useEffect(() => {
    if (loadedWsKeyRef.current === activeWsKey) return;
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    loadedWsKeyRef.current = activeWsKey;
    const loaded = initThreadsForWorkspace(activeWsKey);
    setThreads(loaded);
    setActiveThreadId(loaded[0]?.id || null);
    setLoading(false);
    setStreaming(false);
    setChatError(null);
  }, [activeWsKey]);

  // Persist threads per active workspace (including global 'default')
  useEffect(() => {
    if (loadedWsKeyRef.current !== activeWsKey) return;
    saveChatThreads(activeWsKey, threads, getStorage(), activeThreadId);
  }, [threads, activeThreadId, activeWsKey]);

  const updateThreadMessages = useCallback((threadId, updater) => {
    setThreads((prev) =>
      prev.map((t) => {
        if (t.id !== threadId) return t;
        const nextMsgs = typeof updater === 'function' ? updater(t.messages || []) : updater;
        const firstUser = nextMsgs.find((m) => m?.role === 'user');
        const nextTitle =
          t.title === 'New conversation' && firstUser?.content
            ? String(firstUser.content).trim().slice(0, 42)
            : t.title;
        return {
          ...t,
          title: nextTitle,
          messages: nextMsgs,
          updatedAt: new Date().toISOString(),
        };
      })
    );
  }, []);

  const handleNewThread = () => {
    const fresh = createChatThread('New conversation', []);
    setThreads((prev) => [fresh, ...prev]);
    setActiveThreadId(fresh.id);
    setChatError(null);
  };

  const handleRenameThread = (threadId, newTitle) => {
    setThreads((prev) => renameChatThread(prev, threadId, newTitle));
  };

  const handleDeleteThread = (threadId) => {
    setThreads((prev) => {
      const remaining = deleteChatThread(prev, threadId);
      if (remaining.length === 0) {
        const fresh = createChatThread('New conversation', []);
        setActiveThreadId(fresh.id);
        return [fresh];
      }
      if (activeThreadId === threadId) {
        setActiveThreadId(remaining[0].id);
      }
      return remaining;
    });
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
  const hasMultipleSelected = Array.isArray(selectedPapers) && selectedPapers.length > 1;
  const contextMode = hasMultipleSelected
    ? 'selected'
    : activeReaderPaper
    ? 'single'
    : activeWorkspace
    ? 'workspace'
    : 'general';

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
        messages: newHistory.map((m) => ({ role: m.role, content: m.content })),
        provider: selectedProviderId || undefined,
        model: selectedModel || undefined,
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

  const sendMessageInternal = async (queryText, existingHistory) => {
    const targetThreadId = activeThread?.id;
    if (!targetThreadId) return;

    const controller = new AbortController();
    abortControllerRef.current = controller;
    setLoading(true);
    setStreaming(false);
    setChatError(null);

    const assistantId = `assistant-${Date.now()}`;

    try {
      // Single-paper RAG uses /api/v1/chat/message so backend returns real citations & web_sources.
      // General/workspace chat streams via /api/v1/chat/stream when no paper_id is set.
      if (!primaryPaperId) {
        try {
          const streamed = await streamMessage(targetThreadId, existingHistory, assistantId, controller.signal);
          if (streamed.trim().length > 0) {
            return;
          }
        } catch (streamErr) {
          if (streamErr?.name === 'AbortError') return;
          updateThreadMessages(targetThreadId, (prev) => prev.filter((m) => m.id !== assistantId));
        } finally {
          setStreaming(false);
        }
      }

      const chatPayload = {
        messages: existingHistory.map((m) => ({
          role: m.role,
          content: m.content,
        })),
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
    if (!query || loading || !activeThread) return;

    const userMsg = {
      id: `user-${Date.now()}`,
      role: 'user',
      content: query,
      timestamp: new Date().toISOString(),
    };

    const newHistory = [...messages, userMsg];
    updateThreadMessages(activeThread.id, newHistory);
    setInput('');
    await sendMessageInternal(query, newHistory);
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

    if (!file.name.toLowerCase().endsWith('.pdf')) {
      setUploadError('Only PDF files are supported.');
      return;
    }

    setUploadingPdf(true);
    setUploadError(null);

    const formData = new FormData();
    formData.append('file', file);
    if (activeWorkspace?.title) {
      formData.append('topic', activeWorkspace.title);
    }

    try {
      const res = await fetch('/api/v1/paper/upload', {
        method: 'POST',
        body: formData,
      });

      if (!res.ok) {
        const errTxt = await res.text();
        throw new Error(errTxt || `PDF parsing failed (${res.status}).`);
      }

      const data = await res.json();
      const paper = data.paper;
      recordUploadedPapers([paper], getStorage());
      setActiveReaderPaper(paper);

      if (activeThread) {
        updateThreadMessages(activeThread.id, (prev) => [
          ...prev,
          {
            id: `system-${Date.now()}`,
            role: 'assistant',
            content: `**Uploaded:** *${paper.title}* (${paper.total_pages || 1} pages). Context is now grounded on this document.`,
            paper_referenced: paper.title,
            timestamp: new Date().toISOString(),
          },
        ]);
      }
    } catch (err) {
      setUploadError(err?.message || 'Upload failed.');
    } finally {
      setUploadingPdf(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  };

  const handleProviderChange = (providerId) => {
    setSelectedProviderId(providerId);
    const match = providers.find((p) => p.provider_id === providerId);
    if (match?.model) {
      setSelectedModel(match.model);
    }
  };

  const hasUserMessages = messages.some((m) => m.role === 'user');

  return (
    <section
      id="view-chat"
      className="view-panel active"
      style={{ display: 'flex', gap: 10, height: 'calc(100vh - 76px)' }}
    >
      {showThreadSidebar && (
        <ChatSidebar
          threads={threads}
          activeThreadId={activeThread?.id}
          workspaceLabel={activeWorkspace?.title || 'Global'}
          onNewThread={handleNewThread}
          onSelectThread={(id) => {
            setActiveThreadId(id);
            setChatError(null);
          }}
          onRenameThread={handleRenameThread}
          onDeleteThread={handleDeleteThread}
        />
      )}

      <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 10 }}>
        {/* ── Header ── */}
        <div
          style={{
            padding: '10px 14px',
            background: 'var(--bg-card)',
            border: '1px solid var(--border-subtle)',
            borderRadius: 'var(--radius-md)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 10,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => setShowThreadSidebar((v) => !v)}
              title={showThreadSidebar ? 'Hide conversations' : 'Show conversations'}
              aria-label="Toggle conversations sidebar"
              style={{ padding: '4px 7px' }}
            >
              <PanelLeft size={13} />
            </button>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <MessageSquare size={15} style={{ color: 'var(--accent-blue, #2563eb)' }} />
              <h1 style={{ fontSize: 15, fontWeight: 700, margin: 0, color: 'var(--text-primary)' }}>
                Research Chat
              </h1>
            </div>

            <span className="badge badge-neutral" style={{ fontSize: 10.5 }}>
              {contextMode === 'single'
                ? 'Single Paper'
                : contextMode === 'selected'
                ? `Selected (${selectedPapers.length}/${MAX_SELECTED_PAPERS})`
                : contextMode === 'workspace'
                ? 'Workspace'
                : 'General'}
            </span>

            <select
              aria-label="Select workspace context"
              value={activeWorkspace?.id || ''}
              onChange={(e) => {
                const id = e.target.value;
                if (id) switchWorkspace(id);
                else deactivateWorkspace();
              }}
              style={{
                padding: '4px 8px',
                fontSize: 11.5,
                borderRadius: 'var(--radius-sm, 6px)',
                border: '1px solid var(--border-subtle)',
                background: 'var(--bg-input)',
                color: 'var(--text-primary)',
              }}
            >
              <option value="">Global Chat</option>
              {(workspaces || []).map((ws) => (
                <option key={ws.id} value={ws.id}>
                  {ws.title}
                </option>
              ))}
            </select>

            {workspaceMemories && workspaceMemories.length > 0 && (
              <span className="badge badge-purple" style={{ fontSize: 10.5, display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <Brain size={11} />
                <span>{workspaceMemories.length} memories</span>
              </span>
            )}
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            <select
              aria-label="Research mode"
              value={researchMode}
              onChange={(e) => setResearchMode(e.target.value)}
              style={{
                padding: '4px 8px',
                fontSize: 11.5,
                borderRadius: 'var(--radius-sm, 6px)',
                border: '1px solid var(--border-subtle)',
                background: 'var(--bg-input)',
                color: 'var(--text-primary)',
              }}
            >
              {RESEARCH_MODES.map((m) => (
                <option key={m.value} value={m.value}>
                  Mode: {m.label}
                </option>
              ))}
            </select>

            {providers.length > 0 && (
              <select
                aria-label="Select LLM provider"
                value={selectedProviderId}
                onChange={(e) => handleProviderChange(e.target.value)}
                style={{
                  padding: '4px 8px',
                  fontSize: 11.5,
                  borderRadius: 'var(--radius-sm, 6px)',
                  border: '1px solid var(--border-subtle)',
                  background: 'var(--bg-input)',
                  color: 'var(--text-primary)',
                }}
              >
                {providers.map((p) => (
                  <option key={p.provider_id} value={p.provider_id}>
                    {p.provider_id}{p.has_key ? '' : ' (no key)'}
                  </option>
                ))}
              </select>
            )}

            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => setConfigModalOpen(true)}
              title="Configure AI Provider & Model"
              aria-label="Configure AI Provider"
              style={{ padding: '4px 8px' }}
            >
              <Settings size={13} />
            </button>

            {activeReaderPaper && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => navigate(`/pdf-inspector?paper=${encodeURIComponent(primaryPaperId || '')}`)}
                style={{ fontSize: 11.5, display: 'inline-flex', alignItems: 'center', gap: 4 }}
              >
                <FileText size={13} />
                <span>Reader</span>
              </button>
            )}

            <label
              className="btn btn-secondary btn-sm"
              style={{ fontSize: 11.5, display: 'inline-flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}
            >
              <Upload size={13} />
              <span>{uploadingPdf ? 'Parsing...' : 'Attach PDF'}</span>
              <input
                ref={fileInputRef}
                type="file"
                accept="application/pdf"
                onChange={handlePdfUpload}
                disabled={uploadingPdf}
                style={{ display: 'none' }}
              />
            </label>
          </div>
        </div>

        <ChatContextIndicator
          activeReaderPaper={activeReaderPaper}
          selectedPapers={selectedPapers}
          primaryPaperId={primaryPaperId}
          onSetPrimaryPaper={(p) => setActiveReaderPaper(p)}
          onDetachPrimaryPaper={() => setActiveReaderPaper(null)}
          onRemoveSelectedPaper={removeSelectedPaper}
        />

        {(uploadError || chatError) && (
          <div style={{ padding: '7px 12px', borderRadius: 6, background: 'rgba(244, 63, 94, 0.1)', border: '1px solid rgba(244, 63, 94, 0.25)', color: 'var(--accent-rose)', fontSize: 12 }}>
            {uploadError || chatError}
          </div>
        )}

        <ChatMessageList
          messages={messages}
          loading={loading}
          streaming={streaming}
          copiedIndex={copiedIndex}
          activeReaderPaper={activeReaderPaper}
          activeWorkspace={activeWorkspace}
          suggestedActions={SUGGESTED_ACTIONS}
          onSendPrompt={handleSendMessage}
          onCopyMessage={handleCopyMessage}
          onRetryLast={handleRetryLast}
          onOpenCitation={(cit) => setActiveCitation(cit)}
          onOpenCitationInReader={handleOpenCitationInReader}
          onOpenDrawer={(sources) => setDrawerSources(sources)}
        />

        {hasUserMessages && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, overflowX: 'auto' }}>
            {SUGGESTED_ACTIONS.map((action) => (
              <button
                key={action.title}
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => handleSendMessage(action.prompt)}
                disabled={loading}
                style={{ fontSize: 11, padding: '3px 10px', borderRadius: 'var(--radius-pill)', whiteSpace: 'nowrap' }}
              >
                {action.title}
              </button>
            ))}
          </div>
        )}

        <ChatComposer
          input={input}
          loading={loading}
          streaming={streaming}
          activeReaderPaper={activeReaderPaper}
          activeWorkspace={activeWorkspace}
          onInputChange={setInput}
          onSend={() => handleSendMessage()}
          onStop={handleStop}
          onAttachClick={() => fileInputRef.current?.click()}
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
