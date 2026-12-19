import React, { useRef, useEffect } from 'react';
import { Loader2 } from 'lucide-react';
import ChatMessage from './ChatMessage';

export default function ChatMessageList({
  messages,
  loading,
  streaming,
  copiedIndex,
  activeReaderPaper,
  activeWorkspace,
  suggestedActions,
  onSendPrompt,
  onCopyMessage,
  onRetryLast,
  onOpenCitation,
  onOpenCitationInReader,
  onOpenDrawer,
}) {
  const containerRef = useRef(null);
  const bottomRef = useRef(null);
  const shouldStickToBottomRef = useRef(true);

  const handleScroll = () => {
    const el = containerRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    shouldStickToBottomRef.current = distanceFromBottom < 80;
  };

  // Auto-scroll only when the user is already near the bottom
  useEffect(() => {
    if (shouldStickToBottomRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages, loading]);

  const hasUserMessages = messages.some((m) => m.role === 'user');

  return (
    <div
      ref={containerRef}
      onScroll={handleScroll}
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
            {suggestedActions.map((action) => (
              <button
                key={action.title}
                type="button"
                onClick={() => onSendPrompt(action.prompt)}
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
        messages.map((msg, idx) => (
          <ChatMessage
            key={msg.id || idx}
            msg={msg}
            isCopied={copiedIndex === idx}
            isStreamingLast={streaming && idx === messages.length - 1}
            onCopy={() => onCopyMessage(msg.content, idx)}
            onRetry={msg.isError && idx === messages.length - 1 ? onRetryLast : null}
            onOpenCitation={onOpenCitation}
            onOpenCitationInReader={onOpenCitationInReader}
            onOpenDrawer={onOpenDrawer}
          />
        ))
      )}

      {loading && !streaming && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '10px 14px', background: 'var(--bg-subtle)', borderRadius: 8, width: 'fit-content', border: '1px solid var(--border-subtle)' }}>
          <Loader2 size={14} className="animate-spin" style={{ color: 'var(--accent-blue, #2563eb)' }} />
          <span style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
            Generating grounded research response...
          </span>
        </div>
      )}

      <div ref={bottomRef} />
    </div>
  );
}
