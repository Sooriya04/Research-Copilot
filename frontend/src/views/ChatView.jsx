import React, { useState, useRef, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  MessageSquare,
  Send,
  Paperclip,
  Upload,
  Trash2,
  Copy,
  Check,
  Loader2,
  FileText,
  Brain,
  Settings,
  X,
  AlertTriangle,
  Layers,
  BookOpen,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import MarkdownRenderer from '../components/common/MarkdownRenderer';
import {
  CitationChip,
  WebCitationChip,
  EvidenceInspectionPanel,
  EvidenceDrawer,
} from '../components/reader/EvidenceDrawer';
import ModelConfigModal from '../components/modals/ModelConfigModal';
import {
  MAX_SELECTED_PAPERS,
  loadChatHistory,
  saveChatHistory,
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

  const [messages, setMessages] = useState(() =>
    loadChatHistory(activeWsKey, typeof localStorage !== 'undefined' ? localStorage : null, () => [])
  );

  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [chatError, setChatError] = useState(null);
  const [copiedIndex, setCopiedIndex] = useState(null);
  const [uploadingPdf, setUploadingPdf] = useState(false);
  const [uploadError, setUploadError] = useState(null);

  // Research mode, citations & evidence drawer
  const [researchMode, setResearchMode] = useState('auto');
  const [activeCitation, setActiveCitation] = useState(null);
  const [drawerSources, setDrawerSources] = useState(null);

  // Provider & model selection (reuses /api/v1/settings/providers & ModelConfigModal)
  const [providers, setProviders] = useState([]);
  const [selectedProviderId, setSelectedProviderId] = useState('');
  const [selectedModel, setSelectedModel] = useState('');
  const [configModalOpen, setConfigModalOpen] = useState(false);

  const messagesEndRef = useRef(null);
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
      // Non-fatal: backend falls back to default configured provider
    }
  }, [selectedProviderId, selectedModel]);

  useEffect(() => {
    loadProviders();
  }, []);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, loading]);

  // Reload chat history when active workspace changes (before persistence runs)
  useEffect(() => {
    if (loadedWsKeyRef.current === activeWsKey) return;
    loadedWsKeyRef.current = activeWsKey;
    const loaded = loadChatHistory(
      activeWsKey,
      typeof localStorage !== 'undefined' ? localStorage : null,
      () => []
    );
    setMessages(loaded);
    setChatError(null);
  }, [activeWsKey]);

  // Persist chat per active workspace (including global 'default')
  useEffect(() => {
    if (loadedWsKeyRef.current !== activeWsKey) return;
    saveChatHistory(
      activeWsKey,
      messages,
      typeof localStorage !== 'undefined' ? localStorage : null
    );
  }, [messages, activeWsKey]);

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

  const streamFallbackMessage = async (newHistory, assistantId) => {
    const streamRes = await fetch('/api/v1/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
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
    setMessages((prev) => [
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
            setMessages((prev) =>
              prev.map((m) => (m.id === assistantId ? { ...m, content: accumulated } : m))
            );
          }
        } catch {
          // Ignore non-JSON SSE keepalive lines
        }
      }
    }
    return accumulated;
  };

  const handleSendMessage = async (textToSend = null) => {
    const query = (textToSend || input).trim();
    if (!query || loading) return;

    const userMsg = {
      id: `user-${Date.now()}`,
      role: 'user',
      content: query,
      timestamp: new Date().toISOString(),
    };

    const newHistory = [...messages, userMsg];
    setMessages(newHistory);
    setInput('');
    setLoading(true);
    setStreaming(false);
    setChatError(null);

    const assistantId = `assistant-${Date.now()}`;

    try {
      // Single-paper RAG uses /api/v1/chat/message so backend returns real citations & web_sources.
      // General/workspace chat tries SSE streaming via /api/v1/chat/stream when no paper_id is set.
      if (!primaryPaperId) {
        try {
          const streamed = await streamFallbackMessage(newHistory, assistantId);
          if (streamed.trim().length > 0) {
            return;
          }
        } catch {
          // Remove empty streaming placeholder before falling back to /api/v1/chat/message
          setMessages((prev) => prev.filter((m) => m.id !== assistantId));
        } finally {
          setStreaming(false);
        }
      }

      const chatPayload = {
        messages: newHistory.map((m) => ({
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
        body: JSON.stringify(chatPayload),
      });

      if (!res.ok) {
        const errTxt = await res.text();
        throw new Error(errTxt || `Request failed (${res.status})`);
      }

      const data = await res.json();
      const normalizedCitations = normalizeChatCitations(data.citations, activeReaderPaper);
      const botMsg = {
        id: assistantId,
        role: 'assistant',
        content: data.response || '',
        paper_referenced: data.paper_referenced || activeReaderPaper?.title || null,
        citations: normalizedCitations,
        web_sources: Array.isArray(data.web_sources) ? data.web_sources : [],
        mode: data.mode || researchMode,
        timestamp: new Date().toISOString(),
      };
      setMessages((prev) => [...prev, botMsg]);
    } catch (err) {
      setChatError(err?.message || 'Unable to reach AI Research engine.');
      setMessages((prev) => [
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
      setLoading(false);
      setStreaming(false);
    }
  };

  const handleCopyMessage = (content, index) => {
    navigator.clipboard.writeText(content);
    setCopiedIndex(index);
    setTimeout(() => setCopiedIndex(null), 2000);
  };

  const handleClearChat = () => {
    if (confirm('Clear this research chat history?')) {
      setMessages([]);
      setChatError(null);
    }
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
      recordUploadedPapers([paper], typeof localStorage !== 'undefined' ? localStorage : null);
      setActiveReaderPaper(paper);

      setMessages((prev) => [
        ...prev,
        {
          id: `system-${Date.now()}`,
          role: 'assistant',
          content: `**Uploaded:** *${paper.title}* (${paper.total_pages || 1} pages). Context is now grounded on this document.`,
          paper_referenced: paper.title,
          timestamp: new Date().toISOString(),
        },
      ]);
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
      style={{ display: 'flex', flexDirection: 'column', height: 'calc(100vh - 76px)', gap: 10 }}
    >
      {/* ── Header: Title, Workspace Picker, Provider/Model & Actions ── */}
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
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
            <MessageSquare size={16} style={{ color: 'var(--accent-blue, #2563eb)' }} />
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

          {/* Workspace / Collection selector */}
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
          {/* Research mode */}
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

          {/* Provider selector */}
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

          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={handleClearChat}
            title="Clear Chat History"
            aria-label="Clear Chat History"
            style={{ color: 'var(--text-muted)', padding: '4px 8px' }}
          >
            <Trash2 size={13} />
          </button>
        </div>
      </div>

      {/* ── Compact Active Research Context Bar ── */}
      {(activeReaderPaper || (selectedPapers && selectedPapers.length > 0)) && (
        <div
          style={{
            padding: '8px 12px',
            background: 'var(--bg-subtle)',
            border: '1px solid var(--border-subtle)',
            borderRadius: 'var(--radius-sm, 6px)',
            display: 'flex',
            flexDirection: 'column',
            gap: 6,
            fontSize: 12,
          }}
        >
          {activeReaderPaper && (
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                <BookOpen size={13} style={{ color: 'var(--accent-blue, #2563eb)', flexShrink: 0 }} />
                <span style={{ color: 'var(--text-muted)', fontWeight: 600, flexShrink: 0 }}>Active Paper:</span>
                <span style={{ color: 'var(--text-primary)', fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {activeReaderPaper.title}
                </span>
                {activeReaderPaper.year && (
                  <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>({activeReaderPaper.year})</span>
                )}
              </div>
              <button
                type="button"
                onClick={() => setActiveReaderPaper(null)}
                title="Detach active paper"
                aria-label="Detach active paper"
                style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 2 }}
              >
                <X size={13} />
              </button>
            </div>
          )}

          {hasMultipleSelected && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <Layers size={12} style={{ color: 'var(--text-muted)' }} />
                <span style={{ fontSize: 11, color: 'var(--text-muted)', fontWeight: 600 }}>
                  Selected ({selectedPapers.length}/{MAX_SELECTED_PAPERS}):
                </span>
                {selectedPapers.map((p) => {
                  const pId = getPaperIdentity(p);
                  const isPrimary = primaryPaperId && pId === primaryPaperId;
                  return (
                    <span
                      key={pId}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 4,
                        padding: '2px 7px',
                        borderRadius: 'var(--radius-pill)',
                        fontSize: 11,
                        background: isPrimary ? 'var(--bg-accent-subtle)' : 'var(--bg-card)',
                        border: `1px solid ${isPrimary ? 'var(--accent-blue, #2563eb)' : 'var(--border-subtle)'}`,
                        color: 'var(--text-primary)',
                      }}
                    >
                      <button
                        type="button"
                        onClick={() => setActiveReaderPaper(p)}
                        title="Use as primary grounding paper"
                        style={{ background: 'none', border: 'none', color: 'inherit', fontSize: 11, cursor: 'pointer', padding: 0, maxWidth: 180, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                      >
                        {p.title}
                      </button>
                      <button
                        type="button"
                        onClick={() => removeSelectedPaper(pId)}
                        title="Remove from selection"
                        aria-label={`Remove ${p.title}`}
                        style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 0, display: 'inline-flex' }}
                      >
                        <X size={11} />
                      </button>
                    </span>
                  );
                })}
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, color: 'var(--accent-amber)' }}>
                <AlertTriangle size={12} />
                <span>
                  {selectedPapers.length} papers selected — grounded on primary paper; multi-paper RAG not yet supported by the backend.
                </span>
              </div>
            </div>
          )}
        </div>
      )}

      {(uploadError || chatError) && (
        <div style={{ padding: '7px 12px', borderRadius: 6, background: 'rgba(244, 63, 94, 0.1)', border: '1px solid rgba(244, 63, 94, 0.25)', color: 'var(--accent-rose)', fontSize: 12 }}>
          {uploadError || chatError}
        </div>
      )}

      {/* ── Main Conversation Thread ── */}
      <div
        style={{
          flex: 1,
          overflowY: 'auto',
          padding: '16px 20px',
          background: 'var(--bg-card)',
          border: '1px solid var(--border-subtle)',
          borderRadius: 'var(--radius-md)',
          display: 'flex',
          flexDirection: 'column',
          gap: 14,
        }}
      >
        {!hasUserMessages && messages.length === 0 ? (
          <div style={{ margin: 'auto', maxWidth: 640, width: '100%', padding: '20px 8px' }}>
            <h2 style={{ fontSize: 15, fontWeight: 700, color: 'var(--text-primary)', margin: '0 0 4px' }}>
              {activeReaderPaper
                ? `Ask about "${activeReaderPaper.title}"`
                : activeWorkspace
                ? `Research session: ${activeWorkspace.title}`
                : 'Start a research conversation'}
            </h2>
            <p style={{ fontSize: 12.5, color: 'var(--text-muted)', margin: '0 0 14px' }}>
              {activeReaderPaper
                ? 'Responses use single-paper RAG when indexed and show verifiable source citations.'
                : 'Attach a PDF, pick a workspace context, or choose a suggested research prompt below.'}
            </p>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: 8 }}>
              {SUGGESTED_ACTIONS.map((action) => (
                <button
                  key={action.title}
                  type="button"
                  onClick={() => handleSendMessage(action.prompt)}
                  disabled={loading}
                  style={{
                    textAlign: 'left',
                    padding: '9px 12px',
                    borderRadius: 'var(--radius-sm, 6px)',
                    border: '1px solid var(--border-subtle)',
                    background: 'var(--bg-subtle)',
                    color: 'var(--text-primary)',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  {action.title}
                </button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((msg, idx) => {
            const isUser = msg.role === 'user';
            const hasCitations = Array.isArray(msg.citations) && msg.citations.length > 0;
            const hasWebSources = Array.isArray(msg.web_sources) && msg.web_sources.length > 0;

            return (
              <div
                key={msg.id || idx}
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: isUser ? 'flex-end' : 'flex-start',
                  width: '100%',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 3, fontSize: 11, color: 'var(--text-muted)' }}>
                  <span>{isUser ? 'You' : 'Research Copilot'}</span>
                  {msg.paper_referenced && !isUser && (
                    <>
                      <span>·</span>
                      <span style={{ maxWidth: 260, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {msg.paper_referenced}
                      </span>
                    </>
                  )}
                  <span>·</span>
                  <span>{new Date(msg.timestamp || Date.now()).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
                </div>

                <div
                  className={`chat-bubble ${isUser ? 'chat-bubble-user' : 'chat-bubble-bot'}`}
                  style={{
                    maxWidth: isUser ? '78%' : '96%',
                    padding: isUser ? '10px 14px' : '14px 18px',
                    borderRadius: isUser ? '12px 12px 2px 12px' : '12px 12px 12px 2px',
                    background: isUser ? 'var(--accent-blue, #2563eb)' : 'var(--bg-subtle)',
                    color: isUser ? '#ffffff' : 'var(--text-primary)',
                    border: isUser ? 'none' : `1px solid ${msg.isError ? 'rgba(244, 63, 94, 0.35)' : 'var(--border-subtle)'}`,
                    lineHeight: 1.55,
                  }}
                >
                  {isUser ? (
                    <div style={{ whiteSpace: 'pre-wrap', fontSize: 13.5 }}>{msg.content}</div>
                  ) : (
                    <div>
                      <MarkdownRenderer content={msg.content || (streaming ? '…' : '')} />

                      {/* Grounded Citations & Web Sources (only rendered when returned by backend) */}
                      {(hasCitations || hasWebSources) && (
                        <div style={{ marginTop: 10, paddingTop: 8, borderTop: '1px solid var(--border-subtle)', display: 'flex', flexWrap: 'wrap', gap: 5, alignItems: 'center' }}>
                          {hasCitations &&
                            msg.citations.map((c) => (
                              <CitationChip
                                key={c.id}
                                citation={c}
                                onOpenEvidence={(cit) => setActiveCitation(cit)}
                                onOpenPaper={handleOpenCitationInReader}
                              />
                            ))}
                          {hasWebSources &&
                            msg.web_sources.map((src, sIdx) => (
                              <WebCitationChip key={src.url || sIdx} source={src} />
                            ))}
                          {hasCitations && (
                            <button
                              type="button"
                              onClick={() => setDrawerSources(msg.citations)}
                              style={{
                                background: 'none',
                                border: 'none',
                                color: 'var(--accent-blue, #2563eb)',
                                fontSize: 11,
                                cursor: 'pointer',
                                padding: '2px 4px',
                                fontWeight: 600,
                              }}
                            >
                              View all ({msg.citations.length})
                            </button>
                          )}
                        </div>
                      )}

                      <div style={{ marginTop: 8, display: 'flex', justifyContent: 'flex-end' }}>
                        <button
                          type="button"
                          onClick={() => handleCopyMessage(msg.content, idx)}
                          style={{
                            background: 'none',
                            border: 'none',
                            color: 'var(--text-muted)',
                            fontSize: 11,
                            cursor: 'pointer',
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: 4,
                          }}
                        >
                          {copiedIndex === idx ? <Check size={12} style={{ color: 'var(--accent-emerald)' }} /> : <Copy size={12} />}
                          <span>{copiedIndex === idx ? 'Copied' : 'Copy'}</span>
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              </div>
            );
          })
        )}

        {loading && !streaming && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '10px 14px', background: 'var(--bg-subtle)', borderRadius: 8, width: 'fit-content', border: '1px solid var(--border-subtle)' }}>
            <Loader2 size={14} className="animate-spin" style={{ color: 'var(--accent-blue, #2563eb)' }} />
            <span style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
              Generating grounded research response...
            </span>
          </div>
        )}

        <div ref={messagesEndRef} />
      </div>

      {/* ── Compact Suggested Actions Strip (shown during active conversation) ── */}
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

      {/* ── Composer ── */}
      <div
        style={{
          padding: '8px 12px',
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          borderRadius: 'var(--radius-md)',
          background: 'var(--bg-card)',
          border: '1px solid var(--border-subtle)',
        }}
      >
        <button
          type="button"
          onClick={() => fileInputRef.current?.click()}
          title="Attach PDF file"
          aria-label="Attach PDF file"
          style={{
            background: 'none',
            border: 'none',
            color: 'var(--text-muted)',
            cursor: 'pointer',
            padding: 6,
            borderRadius: 6,
            display: 'flex',
            alignItems: 'center',
          }}
        >
          <Paperclip size={16} />
        </button>

        <textarea
          rows={1}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              handleSendMessage();
            }
          }}
          placeholder={
            activeReaderPaper
              ? `Ask about "${activeReaderPaper.title}"...`
              : activeWorkspace
              ? `Ask a question in "${activeWorkspace.title}"...`
              : 'Ask a research question...'
          }
          style={{
            flex: 1,
            background: 'transparent',
            border: 'none',
            outline: 'none',
            color: 'var(--text-primary)',
            fontSize: 13.5,
            fontFamily: 'inherit',
            resize: 'none',
            padding: '6px 0',
          }}
        />

        <button
          type="button"
          className="btn btn-primary"
          onClick={() => handleSendMessage()}
          disabled={loading || !input.trim()}
          style={{
            padding: '7px 14px',
            display: 'inline-flex',
            alignItems: 'center',
            gap: 6,
            fontWeight: 600,
            fontSize: 12.5,
          }}
        >
          <span>{streaming ? 'Streaming...' : 'Send'}</span>
          <Send size={13} />
        </button>
      </div>

      {/* Evidence Inspection Panel & Drawer */}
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

      {/* Existing Provider / Model Config Modal */}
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
