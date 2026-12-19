import React from 'react';
import { Copy, Check, RefreshCw } from 'lucide-react';
import MarkdownRenderer from '../common/MarkdownRenderer';
import { CitationChip, WebCitationChip } from '../reader/EvidenceDrawer';

export default function ChatMessage({
  msg,
  isCopied,
  isStreamingLast,
  onCopy,
  onRetry,
  onOpenCitation,
  onOpenCitationInReader,
  onOpenDrawer,
}) {
  const isUser = msg.role === 'user';
  const hasCitations = Array.isArray(msg.citations) && msg.citations.length > 0;
  const hasWebSources = Array.isArray(msg.web_sources) && msg.web_sources.length > 0;

  return (
    <div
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
            <MarkdownRenderer content={msg.content || (isStreamingLast ? '…' : '')} />

            {(hasCitations || hasWebSources) && (
              <div style={{ marginTop: 10, paddingTop: 8, borderTop: '1px solid var(--border-subtle)', display: 'flex', flexWrap: 'wrap', gap: 5, alignItems: 'center' }}>
                {hasCitations &&
                  msg.citations.map((c) => (
                    <CitationChip
                      key={c.id}
                      citation={c}
                      onOpenEvidence={onOpenCitation}
                      onOpenPaper={onOpenCitationInReader}
                    />
                  ))}
                {hasWebSources &&
                  msg.web_sources.map((src, sIdx) => (
                    <WebCitationChip key={src.url || sIdx} source={src} />
                  ))}
                {hasCitations && (
                  <button
                    type="button"
                    onClick={() => onOpenDrawer(msg.citations)}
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

            <div style={{ marginTop: 8, display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
              {msg.isError && onRetry && (
                <button
                  type="button"
                  onClick={onRetry}
                  style={{
                    background: 'none',
                    border: 'none',
                    color: 'var(--accent-blue, #2563eb)',
                    fontSize: 11,
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 4,
                    fontWeight: 600,
                  }}
                >
                  <RefreshCw size={11} />
                  <span>Retry</span>
                </button>
              )}
              <button
                type="button"
                onClick={onCopy}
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
                {isCopied ? <Check size={12} style={{ color: 'var(--accent-emerald)' }} /> : <Copy size={12} />}
                <span>{isCopied ? 'Copied' : 'Copy'}</span>
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
