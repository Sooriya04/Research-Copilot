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
    <div className={`rc-chat-msg ${isUser ? 'user' : 'assistant'}`}>
      <div className="rc-chat-msg-meta">
        <span>{isUser ? 'You' : 'Research Copilot'}</span>
        <span>·</span>
        <span>
          {new Date(msg.timestamp || Date.now()).toLocaleTimeString([], {
            hour: '2-digit',
            minute: '2-digit',
          })}
        </span>
      </div>

      <div
        className={`chat-bubble ${isUser ? 'chat-bubble-user' : 'chat-bubble-bot'} rc-chat-msg-body ${msg.isError ? 'error' : ''}`}
        style={
          isUser
            ? {
                background: isUser ? 'var(--accent-blue, #2563eb)' : undefined,
                color: '#ffffff',
              }
            : undefined
        }
      >
        {isUser ? (
          <div className="rc-chat-user-text">{msg.content}</div>
        ) : (
          <div>
            <MarkdownRenderer content={msg.content || (isStreamingLast ? '…' : '')} />

            {(hasCitations || hasWebSources) && (
              <div className="rc-chat-citations">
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
                    className="rc-chat-view-all-btn"
                    onClick={() => onOpenDrawer(msg.citations)}
                  >
                    View all ({msg.citations.length})
                  </button>
                )}
              </div>
            )}

            <div className="rc-chat-msg-actions">
              {msg.isError && onRetry && (
                <button type="button" className="rc-chat-msg-action retry" onClick={onRetry}>
                  <RefreshCw size={11} />
                  <span>Retry</span>
                </button>
              )}
              <button type="button" className="rc-chat-msg-action" onClick={onCopy}>
                {isCopied ? (
                  <Check size={12} style={{ color: 'var(--accent-emerald)' }} />
                ) : (
                  <Copy size={12} />
                )}
                <span>{isCopied ? 'Copied' : 'Copy'}</span>
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
