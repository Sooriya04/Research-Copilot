import React, { useState, useEffect, memo } from 'react';
import {
  Copy,
  Check,
  RefreshCw,
  ThumbsUp,
  ThumbsDown,
  Pencil,
  ChevronDown,
  ChevronUp,
  Globe,
  FileText,
  AlertCircle,
  Settings,
} from 'lucide-react';
import MarkdownRenderer from '../common/MarkdownRenderer';
import { formatAutoModeTag } from './streamClient';
import {
  normalizePapersList,
  getPaperTintIndex,
  groupCitationsByPaper,
  resolveCitationTarget,
  truncateTitle,
  formatPaperStatesNotice,
  isAbstractEvidence,
} from './citationHelpers';
import { getRetrievalModeTag } from './embedderStatus';
import {
  formatUsageLatency,
  formatUsageTooltip,
  formatParamsNotes,
  getLengthGuardState,
} from './genParams';

function isRealMessageId(id) {
  return typeof id === 'number' || /^\d+$/.test(String(id || ''));
}

function formatErrorCopy(errObj) {
  if (!errObj) return 'Request failed.';
  const code = errObj.code || 'provider_error';
  const provider = errObj.provider || 'provider';
  if (code === 'busy') {
    return 'Another response is still generating in this chat';
  }
  if (code === 'bad_key') {
    return `API key rejected for ${provider}`;
  }
  if (code === 'rate_limited') {
    return 'Rate limited — please wait a moment and retry';
  }
  if (code === 'timeout') {
    return 'Request timed out';
  }
  if (code === 'context_too_large') {
    return (
      errObj.message ||
      'This conversation is too long for the selected model. Start a new chat or pick a model with a larger context.'
    );
  }
  return errObj.message || 'Provider request failed';
}

function ChatMessage({
  msg,
  isLastAssistant,
  isCopied,
  isStreamingLast,
  isBusy = false,
  feedbackValue,
  selectedPapers = [],
  onCopy,
  onRegenerate,
  onEditSave,
  onFeedback,
  onOpenCitation,
  onOpenCitationInReader,
  onOpenConfigModal,
  onNewChat,
  onOpenModelPicker,
  onRemoveFailingPaper,
  onOpenScopePopover,
}) {
  const isUser = msg.role === 'user';
  const [editing, setEditing] = useState(false);
  const [draftText, setDraftText] = useState(msg.content || '');
  const [sourcesExpanded, setSourcesExpanded] = useState(false);

  // Debounce markdown re-renders during streaming with requestAnimationFrame
  const [renderedContent, setRenderedContent] = useState(msg.content || '');
  useEffect(() => {
    if (!isStreamingLast) {
      setRenderedContent(msg.content || '');
      return undefined;
    }
    const rafId = requestAnimationFrame(() => {
      setRenderedContent(msg.content || '');
    });
    return () => cancelAnimationFrame(rafId);
  }, [msg.content, isStreamingLast]);

  const citations = Array.isArray(msg.citations) ? msg.citations : [];
  const webSources = Array.isArray(msg.web_sources) ? msg.web_sources : [];
  const papers = normalizePapersList(msg.papers);
  const skippedPapers = Array.isArray(msg.skipped_papers) ? msg.skipped_papers : [];
  const paperStatesNotice = formatPaperStatesNotice(msg.paper_states, citations);
  const retrievalTag = getRetrievalModeTag(msg.retrievalMode, msg.lexicalReason);
  const isMultiPaper = papers.length >= 2 || new Set(citations.map((c) => c.paper_id).filter(Boolean)).size >= 2;
  const totalSources = citations.length + webSources.length;

  const formattedTime = msg.timestamp
    ? new Date(msg.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    : '';

  const handleInlinePaperClick = (chip) => {
    const target = resolveCitationTarget(
      chip,
      citations,
      papers,
      msg.paper_id || null,
      msg.paper_referenced || null
    );
    if (target.openIn === 'drawer' || !onOpenCitationInReader || !target.paperId) {
      onOpenCitation?.(target.citation);
    } else {
      onOpenCitationInReader(target.citation);
    }
  };

  const skippedTooltip = skippedPapers
    .map((sp) => {
      const pid = sp?.paper_id || sp?.paperId || '';
      const found = (selectedPapers || []).find(
        (p) => (p?.id || p?.paper_id || p?.paperId) === pid
      );
      const title = found?.title || pid || 'Unknown paper';
      return sp?.reason ? `${title}: ${sp.reason}` : title;
    })
    .join('\n');

  const handleInlineWebClick = ({ domain, index }) => {
    let target = null;
    if (index != null && webSources[index - 1]) {
      target = webSources[index - 1];
    } else if (domain) {
      target = webSources.find((w) =>
        String(w.domain || w.url || '').toLowerCase().includes(domain.toLowerCase())
      );
    }
    if (target?.url && /^https?:\/\//i.test(target.url)) {
      window.open(target.url, '_blank', 'noopener,noreferrer');
    } else if (domain) {
      const url = domain.startsWith('http') ? domain : `https://${domain}`;
      window.open(url, '_blank', 'noopener,noreferrer');
    }
  };

  const hasRealId = isRealMessageId(msg.id);
  const editGuard = getLengthGuardState(draftText, 16000, 20000);

  if (isUser) {
    return (
      <div className="rc-chat-msg user" title={formattedTime || undefined}>
        {editing ? (
          <div className="rc-chat-user-edit">
            <textarea
              className="rc-chat-user-edit-input"
              value={draftText}
              onChange={(e) => setDraftText(e.target.value)}
              rows={Math.min(8, Math.max(2, draftText.split('\n').length))}
              autoFocus
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  setEditing(false);
                  setDraftText(msg.content || '');
                } else if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                  e.preventDefault();
                  if (draftText.trim() && !editGuard.overLimit && onEditSave && !isBusy) {
                    setEditing(false);
                    onEditSave(msg, draftText.trim());
                  }
                }
              }}
            />
            <div className="rc-chat-user-edit-actions">
              {editGuard.showCounter && (
                <span className={`rc-chat-char-counter ${editGuard.atLimit ? 'warn' : ''}`}>
                  {editGuard.label}
                </span>
              )}
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => {
                  setEditing(false);
                  setDraftText(msg.content || '');
                }}
              >
                Cancel
              </button>
              <button
                type="button"
                className="btn btn-primary btn-sm"
                disabled={!draftText.trim() || editGuard.overLimit || isBusy}
                title={editGuard.overLimit ? 'Message exceeds 20,000 character limit' : undefined}
                onClick={() => {
                  setEditing(false);
                  if (draftText.trim() && !editGuard.overLimit && onEditSave) {
                    onEditSave(msg, draftText.trim());
                  }
                }}
              >
                Save & Resend
              </button>
            </div>
          </div>
        ) : (
          <div className="rc-chat-user-bubble-wrap">
            <div className="rc-chat-user-bubble">{msg.content}</div>
            <div className="rc-chat-msg-actions user">
              <button
                type="button"
                className="rc-chat-msg-action"
                onClick={onCopy}
                aria-label="Copy message"
                title="Copy"
              >
                {isCopied ? <Check size={12} /> : <Copy size={12} />}
              </button>
              {onEditSave && (
                <button
                  type="button"
                  className="rc-chat-msg-action"
                  disabled={isBusy || !hasRealId}
                  onClick={() => {
                    setDraftText(msg.content || '');
                    setEditing(true);
                  }}
                  aria-label="Edit message"
                  title={!hasRealId ? 'Saving message…' : 'Edit'}
                >
                  <Pencil size={12} />
                </button>
              )}
            </div>
          </div>
        )}
      </div>
    );
  }

  const waitingFirstToken = isStreamingLast && !renderedContent;
  const latencyLabel = msg.usage ? formatUsageLatency(msg.usage.latency_ms) : '';
  const usageLabel = msg.usage
    ? msg.model && latencyLabel
      ? `${msg.model} · ${latencyLabel}`
      : msg.model || latencyLabel
    : '';
  const usageTooltip = msg.usage
    ? formatUsageTooltip({ provider: msg.provider, usage: msg.usage, params: msg.params })
    : '';
  const paramsNotes = formatParamsNotes(msg.params, msg.provider);

  const autoModeText =
    msg.modeUsed && (!msg.mode || msg.mode === 'auto')
      ? formatAutoModeTag(msg.modeUsed, msg.routerReason)
      : '';

  return (
    <div
      className={`rc-chat-msg assistant ${isLastAssistant ? 'is-last' : ''}`}
      title={formattedTime || undefined}
      aria-live={isStreamingLast ? 'polite' : undefined}
    >
      {(autoModeText || retrievalTag) && (
        <div
          className="rc-chat-mode-row"
          style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'nowrap', maxWidth: '100%' }}
        >
          {autoModeText && (
            <div
              className="rc-chat-mode-tag"
              title={autoModeText}
              style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis', maxWidth: '100%' }}
            >
              {autoModeText}
            </div>
          )}
          {retrievalTag && (
            <span
              className="rc-chat-retrieval-tag"
              title={retrievalTag.tooltip}
              tabIndex={0}
            >
              {retrievalTag.label}
            </span>
          )}
        </div>
      )}

      {skippedPapers.length > 0 && (
        <div className="rc-chat-skipped-note" title={skippedTooltip}>
          Couldn&apos;t read {skippedPapers.length} {skippedPapers.length === 1 ? 'paper' : 'papers'}
        </div>
      )}

      {msg.trimmingMessage && (
        <div className="rc-chat-trimming-note">{msg.trimmingMessage}</div>
      )}

      {papers.length >= 2 && (
        <div className="rc-chat-papers-legend" role="list" aria-label="Cited papers">
          {papers.map((p) => {
            const tint = getPaperTintIndex(p.index);
            return (
              <button
                key={p.paperId || p.index}
                type="button"
                role="listitem"
                className={`rc-chat-paper-pill rc-cite-tint-${tint}`}
                title={p.title}
                onClick={() =>
                  onOpenCitationInReader && p.paperId
                    ? onOpenCitationInReader({ paper_id: p.paperId, paper_title: p.title, page: 1 })
                    : onOpenCitation?.({ paper_id: p.paperId, paper_title: p.title, page: 1 })
                }
              >
                <span className="rc-chat-paper-pill-idx">P{p.index}</span>
                <span className="rc-chat-paper-pill-title">{truncateTitle(p.title, 32)}</span>
              </button>
            );
          })}
        </div>
      )}

      {paperStatesNotice && (
        <div className="rc-chat-skipped-note" title={paperStatesNotice.tooltip}>
          {paperStatesNotice.text}
        </div>
      )}

      {waitingFirstToken ? (
        <div className="rc-chat-status-line">
          {msg.statusMessage ? (
            <span>{msg.statusMessage}</span>
          ) : (
            <span className="rc-chat-pulsing-dots" aria-label="Thinking">
              <span />
              <span />
              <span />
            </span>
          )}
        </div>
      ) : (
        renderedContent && (
          <div
            className={`rc-chat-ai-body ${isStreamingLast ? 'streaming' : ''}`}
            style={msg.isRegenerating ? { opacity: 0.5, transition: 'opacity 150ms ease' } : undefined}
          >
            <MarkdownRenderer
              content={renderedContent}
              papers={papers}
              citations={citations}
              onPaperCitationClick={handleInlinePaperClick}
              onWebCitationClick={handleInlineWebClick}
            />
            {isStreamingLast && <span className="rc-chat-cursor" aria-hidden="true" />}
          </div>
        )
      )}

      {(msg.isStopped || msg.is_partial) && !isStreamingLast && (
        <div className="rc-chat-stopped-tag">Stopped</div>
      )}

      {msg.errorInfo && (
        <div className="rc-chat-inline-error" role="alert">
          <AlertCircle size={15} className="rc-chat-inline-error-icon" />
          <div className="rc-chat-inline-error-body">
            <span>{formatErrorCopy(msg.errorInfo)}</span>
          </div>
          {msg.errorInfo.code === 'bad_key' && onOpenConfigModal ? (
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={onOpenConfigModal}
            >
              <Settings size={12} />
              <span>Configure providers</span>
            </button>
          ) : msg.errorInfo.code === 'paper_not_found' ? (
            <div className="rc-chat-error-actions">
              {onRemoveFailingPaper && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => onRemoveFailingPaper(msg)}
                >
                  <span>Remove paper from scope</span>
                </button>
              )}
              {onOpenScopePopover && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={onOpenScopePopover}
                >
                  <span>Choose another paper</span>
                </button>
              )}
            </div>
          ) : msg.errorInfo.code === 'context_too_large' ? (
            <div className="rc-chat-error-actions">
              {onNewChat && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={onNewChat}
                >
                  <span>Start new chat</span>
                </button>
              )}
              {onOpenModelPicker && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={onOpenModelPicker}
                >
                  <span>Change model</span>
                </button>
              )}
            </div>
          ) : (
            msg.errorInfo.code !== 'busy' &&
            msg.errorInfo.code !== 'invalid_request' &&
            msg.errorInfo.retryable !== false &&
            onRegenerate && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={isBusy}
                onClick={onRegenerate}
              >
                <RefreshCw size={12} />
                <span>Retry</span>
              </button>
            )
          )}
        </div>
      )}

      {!isStreamingLast && !msg.isRegenerating && (renderedContent || totalSources > 0) && (
        <div className="rc-chat-msg-actions assistant">
          <button
            type="button"
            className="rc-chat-msg-action"
            onClick={onCopy}
            aria-label="Copy response"
            title="Copy"
          >
            {isCopied ? <Check size={13} /> : <Copy size={13} />}
          </button>

          {onRegenerate && (
            <button
              type="button"
              className="rc-chat-msg-action"
              disabled={isBusy}
              onClick={onRegenerate}
              aria-label="Regenerate response"
              title="Regenerate"
            >
              <RefreshCw size={13} />
            </button>
          )}

          {onFeedback && (
            <>
              <button
                type="button"
                className={`rc-chat-msg-action ${feedbackValue === 'up' ? 'active' : ''}`}
                disabled={!hasRealId}
                onClick={() => onFeedback(msg, 'up')}
                aria-label="Helpful"
                aria-pressed={feedbackValue === 'up'}
                title={!hasRealId ? 'Saving message…' : 'Good response'}
              >
                <ThumbsUp size={13} />
              </button>
              <button
                type="button"
                className={`rc-chat-msg-action ${feedbackValue === 'down' ? 'active' : ''}`}
                disabled={!hasRealId}
                onClick={() => onFeedback(msg, 'down')}
                aria-label="Not helpful"
                aria-pressed={feedbackValue === 'down'}
                title={!hasRealId ? 'Saving message…' : 'Poor response'}
              >
                <ThumbsDown size={13} />
              </button>
            </>
          )}

          {totalSources > 0 && (
            <button
              type="button"
              className={`rc-chat-sources-toggle ${sourcesExpanded ? 'open' : ''}`}
              onClick={() => setSourcesExpanded((v) => !v)}
              aria-expanded={sourcesExpanded}
            >
              <span>{totalSources} {totalSources === 1 ? 'source' : 'sources'}</span>
              {sourcesExpanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
            </button>
          )}

          {usageLabel && (
            <span className="rc-chat-usage-meta" title={usageTooltip || undefined}>
              {usageLabel}
            </span>
          )}
        </div>
      )}

      {!isStreamingLast && (paramsNotes.clampedText || paramsNotes.ignoredText) && (
        <div className="rc-chat-params-note">
          {[paramsNotes.clampedText, paramsNotes.ignoredText].filter(Boolean).join(' · ')}
        </div>
      )}

      {sourcesExpanded && totalSources > 0 && (
        <div className="rc-chat-sources-list">
          {isMultiPaper ? (
            <>
              {groupCitationsByPaper(citations, papers).map((grp) => (
                <div key={grp.key} className="rc-chat-sources-group">
                  <div className={`rc-chat-sources-group-header rc-cite-tint-${grp.tintIndex}`}>
                    <span className="rc-chat-paper-pill-idx">P{grp.paperIndex}</span>
                    <span className="rc-chat-sources-group-title" title={grp.title}>
                      {grp.title}
                    </span>
                    <span className="rc-chat-sources-group-count">{grp.items.length}</span>
                  </div>
                  {grp.items.map((c, idx) => (
                    <button
                      key={c.id || c.chunk_id || idx}
                      type="button"
                      className="rc-chat-source-row"
                      onClick={() =>
                        onOpenCitationInReader && (c.paper_id || grp.paperId || msg.paper_id)
                          ? onOpenCitationInReader({ ...c, paper_id: c.paper_id || grp.paperId })
                          : onOpenCitation?.(c)
                      }
                    >
                      <div className="rc-chat-source-head">
                        <FileText size={12} />
                        <span className="rc-chat-source-title">
                          p.{c.page || 1}{c.section ? ` · ${c.section}` : ''}
                        </span>
                        {isAbstractEvidence(c.evidence_level) && (
                          <span className="rc-chat-source-abs-pill">Abstract</span>
                        )}
                      </div>
                      {c.excerpt && <div className="rc-chat-source-excerpt">{c.excerpt}</div>}
                    </button>
                  ))}
                </div>
              ))}

              {webSources.length > 0 && (
                <div className="rc-chat-sources-group">
                  <div className="rc-chat-sources-group-header web">
                    <Globe size={12} />
                    <span className="rc-chat-sources-group-title">Web sources</span>
                    <span className="rc-chat-sources-group-count">{webSources.length}</span>
                  </div>
                  {webSources.map((w, idx) => (
                    <a
                      key={w.url || idx}
                      href={/^https?:\/\//i.test(w.url || '') ? w.url : '#'}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="rc-chat-source-row web"
                    >
                      <div className="rc-chat-source-head">
                        <Globe size={12} />
                        <span className="rc-chat-source-title">{w.title || w.domain || w.url}</span>
                        {w.domain && <span className="rc-chat-source-loc">{w.domain}</span>}
                      </div>
                    </a>
                  ))}
                </div>
              )}
            </>
          ) : (
            <>
              {citations.map((c, idx) => (
                <button
                  key={c.id || c.chunk_id || idx}
                  type="button"
                  className="rc-chat-source-row"
                  onClick={() =>
                    !isAbstractEvidence(c.evidence_level) &&
                    onOpenCitationInReader &&
                    (c.paper_id || msg.paper_id)
                      ? onOpenCitationInReader(c)
                      : onOpenCitation?.(c)
                  }
                >
                  <div className="rc-chat-source-head">
                    <FileText size={12} />
                    <span className="rc-chat-source-title">
                      {c.paper_title || msg.paper_referenced || 'Paper'}
                    </span>
                    {isAbstractEvidence(c.evidence_level) && (
                      <span className="rc-chat-source-abs-pill">Abstract</span>
                    )}
                    <span className="rc-chat-source-loc">
                      p.{c.page || 1}{c.section ? ` · ${c.section}` : ''}
                    </span>
                  </div>
                  {c.excerpt && <div className="rc-chat-source-excerpt">{c.excerpt}</div>}
                </button>
              ))}

              {webSources.map((w, idx) => (
                <a
                  key={w.url || idx}
                  href={/^https?:\/\//i.test(w.url || '') ? w.url : '#'}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="rc-chat-source-row web"
                >
                  <div className="rc-chat-source-head">
                    <Globe size={12} />
                    <span className="rc-chat-source-title">{w.title || w.domain || w.url}</span>
                    {w.domain && <span className="rc-chat-source-loc">{w.domain}</span>}
                  </div>
                </a>
              ))}
            </>
          )}
        </div>
      )}
    </div>
  );
}

export default memo(ChatMessage);
