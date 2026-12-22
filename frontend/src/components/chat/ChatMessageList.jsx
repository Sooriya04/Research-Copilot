import React, { useRef, useEffect, useLayoutEffect, useState } from 'react';
import { Loader2, AlertCircle, RotateCw, ArrowDown } from 'lucide-react';
import ChatMessage from './ChatMessage';
import EmptyState from './EmptyState';

export default function ChatMessageList({
  messages,
  activeThreadId = null,
  loading,
  streaming,
  loadingMessages = false,
  loadingOlder = false,
  hasMoreMessages = false,
  messagesError = null,
  copiedIndex,
  feedbackMap = {},
  scopeMode = 'single',
  scopeTitle = '',
  paperCount = 0,
  selectedPapers = [],
  onSendPrompt,
  onCopyMessage,
  onRegenerate,
  onEditSave,
  onFeedback,
  onLoadOlder,
  onRetryLoadMessages,
  onOpenCitation,
  onOpenCitationInReader,
  onOpenConfigModal,
  onNewChat,
  onOpenModelPicker,
  onRemoveFailingPaper,
  onOpenScopePopover,
}) {
  const containerRef = useRef(null);
  const bottomRef = useRef(null);
  const shouldStickToBottomRef = useRef(true);
  const prevScrollHeightRef = useRef(null);
  const prevFirstMsgIdRef = useRef(null);
  const [showScrollLatest, setShowScrollLatest] = useState(false);

  const handleScroll = () => {
    const el = containerRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = distanceFromBottom < 80;
    shouldStickToBottomRef.current = nearBottom;
    setShowScrollLatest(!nearBottom && messages.length > 0);

    if (
      el.scrollTop < 60 &&
      hasMoreMessages &&
      !loadingOlder &&
      !loadingMessages &&
      typeof onLoadOlder === 'function'
    ) {
      prevScrollHeightRef.current = el.scrollHeight;
      onLoadOlder();
    }
  };

  useLayoutEffect(() => {
    const el = containerRef.current;
    const firstId = messages[0]?.id ?? null;
    if (
      el &&
      prevScrollHeightRef.current != null &&
      prevFirstMsgIdRef.current !== null &&
      firstId !== prevFirstMsgIdRef.current
    ) {
      const delta = el.scrollHeight - prevScrollHeightRef.current;
      if (delta > 0) {
        el.scrollTop += delta;
      }
      prevScrollHeightRef.current = null;
    }
    prevFirstMsgIdRef.current = firstId;
  }, [messages]);

  useEffect(() => {
    if (shouldStickToBottomRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: 'auto' });
      setShowScrollLatest(false);
    }
  }, [messages, loading]);

  const scrollToBottom = () => {
    shouldStickToBottomRef.current = true;
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
    setShowScrollLatest(false);
  };

  const isEmpty = messages.length === 0;
  let lastAssistantIdx = -1;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (messages[i].role !== 'user') {
      lastAssistantIdx = i;
      break;
    }
  }

  return (
    <div className="rc-chat-scroll-wrap">
      <div ref={containerRef} onScroll={handleScroll} className="rc-chat-scroll">
        <div className="rc-chat-column">
          {loadingOlder && (
            <div className="rc-chat-loading" style={{ justifyContent: 'center', padding: '8px 0' }}>
              <Loader2 size={13} className="animate-spin" />
              <span>Loading older messages…</span>
            </div>
          )}

          {hasMoreMessages && !loadingOlder && !loadingMessages && typeof onLoadOlder === 'function' && (
            <div style={{ display: 'flex', justifyContent: 'center', padding: '6px 0' }}>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => {
                  if (containerRef.current) {
                    prevScrollHeightRef.current = containerRef.current.scrollHeight;
                  }
                  onLoadOlder();
                }}
                style={{ fontSize: 11.5 }}
              >
                Load older messages
              </button>
            </div>
          )}

          {messagesError && (
            <div className="rc-chat-error-banner" role="alert" style={{ marginBottom: 12, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <AlertCircle size={14} />
                <span>{messagesError}</span>
              </span>
              {onRetryLoadMessages && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={onRetryLoadMessages}
                >
                  <RotateCw size={11} />
                  <span>Retry</span>
                </button>
              )}
            </div>
          )}

          {loadingMessages && isEmpty ? (
            <div className="rc-chat-loading" style={{ justifyContent: 'center', padding: '48px 0' }}>
              <Loader2 size={16} className="animate-spin" />
              <span>Loading conversation…</span>
            </div>
          ) : isEmpty ? (
            <EmptyState
              scopeMode={scopeMode}
              scopeTitle={scopeTitle}
              paperCount={paperCount}
              loading={loading}
              onSelectPrompt={onSendPrompt}
            />
          ) : (
            messages.map((msg, idx) => (
              <ChatMessage
                key={msg.id || idx}
                msg={msg}
                isLastAssistant={idx === lastAssistantIdx}
                isCopied={copiedIndex === idx}
                isStreamingLast={streaming && idx === messages.length - 1}
                isBusy={loading}
                feedbackValue={feedbackMap[msg.id] || null}
                selectedPapers={selectedPapers}
                onCopy={() => onCopyMessage(msg.content, idx)}
                onRegenerate={idx === lastAssistantIdx && activeThreadId ? onRegenerate : undefined}
                onEditSave={msg.role === 'user' ? onEditSave : undefined}
                onFeedback={msg.role !== 'user' ? onFeedback : undefined}
                onOpenCitation={onOpenCitation}
                onOpenCitationInReader={onOpenCitationInReader}
                onOpenConfigModal={onOpenConfigModal}
                onNewChat={onNewChat}
                onOpenModelPicker={onOpenModelPicker}
                onRemoveFailingPaper={onRemoveFailingPaper}
                onOpenScopePopover={onOpenScopePopover}
              />
            ))
          )}

          <div ref={bottomRef} />
        </div>
      </div>

      {showScrollLatest && (
        <button
          type="button"
          className="rc-chat-scroll-latest"
          onClick={scrollToBottom}
          aria-label="Scroll to latest message"
        >
          <ArrowDown size={14} />
          <span>Scroll to latest</span>
        </button>
      )}
    </div>
  );
}
