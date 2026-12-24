import React, { useState, useRef, useEffect } from 'react';
import {
  Plus,
  Upload,
  Library,
  ChevronDown,
  ArrowUp,
  Square,
  Check,
  Sparkles,
  FileText,
  Globe,
  Cpu,
} from 'lucide-react';
import ModelPickerPopover from './ModelPickerPopover';
import {
  formatCustomParamsTooltip,
  getLengthGuardState,
  getModelContextWindow,
  formatContextWindowDisplay,
} from './genParams';

const MODE_ITEMS = [
  {
    value: 'auto',
    label: 'Auto',
    description: 'Picks paper or web search for you',
    Icon: Sparkles,
  },
  {
    value: 'paper',
    label: 'Paper',
    description: 'Answers only from the selected paper(s)',
    Icon: FileText,
  },
  {
    value: 'research',
    label: 'Research',
    description: 'Paper + web search for newer work',
    Icon: Globe,
  },
];

function getScopePlaceholder(scopeMode, paperCount) {
  if (scopeMode === 'library') return 'Ask across your library...';
  if (scopeMode === 'selected' && paperCount > 1) {
    return `Ask about these ${paperCount} papers...`;
  }
  if (paperCount >= 1) return 'Ask about this paper...';
  return 'Ask a research question...';
}

export default function ChatComposer({
  input,
  loading,
  streaming,
  uploadingPdf,
  scopeMode = 'single',
  paperCount = 0,
  researchMode = 'auto',
  providers = [],
  selectedProviderId = '',
  selectedModel = '',
  genParams = { temperature: null, max_tokens: null },
  onChangeGenParams,
  composerTextareaRef = null,
  openModelSignal = 0,
  onInputChange,
  onSend,
  onStop,
  onUploadPdfClick,
  onAddFromLibraryClick,
  onChangeMode,
  onSelectModel,
  onOpenConfigModal,
}) {
  const [focused, setFocused] = useState(false);
  const [plusOpen, setPlusOpen] = useState(false);
  const [modeOpen, setModeOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);

  const textareaRef = useRef(null);
  const plusRef = useRef(null);
  const modeRef = useRef(null);

  const setTextareaEl = (el) => {
    textareaRef.current = el;
    if (composerTextareaRef) {
      composerTextareaRef.current = el;
    }
  };

  useEffect(() => {
    if (openModelSignal > 0) {
      setModelOpen(true);
      setPlusOpen(false);
      setModeOpen(false);
    }
  }, [openModelSignal]);

  // Auto-grow textarea from 1 to 8 lines (~192px) then scroll
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 192)}px`;
  }, [input]);

  // Close + / Mode menus on outside click or Escape
  useEffect(() => {
    if (!plusOpen && !modeOpen) return undefined;
    const handleOutside = (e) => {
      if (plusOpen && plusRef.current && !plusRef.current.contains(e.target)) {
        setPlusOpen(false);
      }
      if (modeOpen && modeRef.current && !modeRef.current.contains(e.target)) {
        setModeOpen(false);
      }
    };
    const handleEsc = (e) => {
      if (e.key === 'Escape') {
        setPlusOpen(false);
        setModeOpen(false);
      }
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [plusOpen, modeOpen]);

  const activeModeObj = MODE_ITEMS.find((m) => m.value === researchMode) || MODE_ITEMS[0];
  const activeProviderObj = providers.find((p) => p.provider_id === selectedProviderId);
  const providerConfigured =
    providers.length === 0 || Boolean(activeProviderObj?.has_key);
  const lengthGuard = getLengthGuardState(input, 40000, 50000);
  const canSend = Boolean(input.trim()) && providerConfigured && !lengthGuard.overLimit;
  const customParamsTip = formatCustomParamsTooltip(genParams);
  const currentCtx = getModelContextWindow(selectedProviderId, selectedModel);
  const currentCtxTip = currentCtx
    ? formatContextWindowDisplay(currentCtx.contextWindow, currentCtx.windowSource).tooltip
    : '';
  const modelPillTooltip = [modelPillText, currentCtxTip, customParamsTip].filter(Boolean).join('\n');
  const hasCustomParams = Boolean(customParamsTip);
  const modelPillText = selectedProviderId
    ? `${selectedProviderId} · ${selectedModel || 'default'}`
    : 'Select model';

  const handleMenuKeyDown = (e, containerRef) => {
    const items = Array.from(containerRef.current?.querySelectorAll('[role="menuitem"]') || []);
    if (items.length === 0) return;
    const idx = items.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      items[(idx + 1) % items.length]?.focus();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      items[(idx - 1 + items.length) % items.length]?.focus();
    }
  };

  return (
    <div className="rc-chat-composer-wrap">
      <div className="rc-chat-composer-column">
        <div className={`rc-chat-composer ${focused ? 'focused' : ''}`}>
          {/* Row 1: Auto-growing textarea */}
          <textarea
            ref={setTextareaEl}
            rows={1}
            className="rc-chat-textarea"
            value={input}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            onChange={(e) => onInputChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.nativeEvent?.isComposing || e.keyCode === 229) return;
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                if (!loading && canSend) {
                  onSend();
                }
              }
            }}
            placeholder={getScopePlaceholder(scopeMode, paperCount)}
            aria-label="Message Research Copilot"
          />

          {/* Row 2: Toolbar */}
          <div className="rc-chat-composer-toolbar">
            <div className="rc-chat-composer-left">
              {/* + Attach menu */}
              <div className="rc-chat-popover-anchor" ref={plusRef}>
                <button
                  type="button"
                  className={`rc-chat-icon-btn sm ${plusOpen ? 'active' : ''}`}
                  onClick={() => {
                    setPlusOpen((v) => !v);
                    setModeOpen(false);
                    setModelOpen(false);
                  }}
                  disabled={uploadingPdf}
                  title={uploadingPdf ? 'Parsing PDF…' : 'Add context'}
                  aria-label="Add paper or upload PDF"
                  aria-expanded={plusOpen}
                  aria-haspopup="menu"
                >
                  <Plus size={16} />
                </button>

                {plusOpen && (
                  <div
                    className="rc-chat-popover rc-chat-menu-popover up"
                    role="menu"
                    aria-label="Attach options"
                    onKeyDown={(e) => handleMenuKeyDown(e, plusRef)}
                  >
                    <button
                      type="button"
                      role="menuitem"
                      className="rc-chat-menu-item"
                      onClick={() => {
                        setPlusOpen(false);
                        onUploadPdfClick();
                      }}
                    >
                      <Upload size={14} />
                      <span>Upload PDF</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="rc-chat-menu-item"
                      onClick={() => {
                        setPlusOpen(false);
                        onAddFromLibraryClick();
                      }}
                    >
                      <Library size={14} />
                      <span>Add paper from library</span>
                    </button>
                  </div>
                )}
              </div>

              {/* Mode pill dropdown */}
              <div className="rc-chat-popover-anchor" ref={modeRef}>
                <button
                  type="button"
                  className={`rc-chat-pill-btn ${modeOpen ? 'active' : ''}`}
                  onClick={() => {
                    setModeOpen((v) => !v);
                    setPlusOpen(false);
                    setModelOpen(false);
                  }}
                  aria-expanded={modeOpen}
                  aria-haspopup="menu"
                  aria-label={`Research mode: ${activeModeObj.label}`}
                  title={activeModeObj.description}
                >
                  <activeModeObj.Icon size={13} />
                  <span className="rc-chat-pill-text">{activeModeObj.label}</span>
                  <ChevronDown size={12} />
                </button>

                {modeOpen && (
                  <div
                    className="rc-chat-popover rc-chat-mode-popover up"
                    role="menu"
                    aria-label="Select mode"
                    onKeyDown={(e) => handleMenuKeyDown(e, modeRef)}
                  >
                    {MODE_ITEMS.map((item) => {
                      const active = item.value === researchMode;
                      return (
                        <button
                          key={item.value}
                          type="button"
                          role="menuitem"
                          className={`rc-chat-mode-item ${active ? 'active' : ''}`}
                          onClick={() => {
                            onChangeMode(item.value);
                            setModeOpen(false);
                          }}
                        >
                          <div className="rc-chat-mode-item-head">
                            <span className="rc-chat-mode-item-title">
                              <item.Icon size={13} />
                              <span>{item.label}</span>
                            </span>
                            {active && <Check size={13} />}
                          </div>
                          <div className="rc-chat-mode-item-desc">{item.description}</div>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>

            <div className="rc-chat-composer-right">
              {/* Model pill */}
              <div className="rc-chat-popover-anchor">
                <button
                  type="button"
                  className={`rc-chat-pill-btn model ${modelOpen ? 'active' : ''}`}
                  onClick={() => {
                    setModelOpen((v) => !v);
                    setPlusOpen(false);
                    setModeOpen(false);
                  }}
                  aria-expanded={modelOpen}
                  aria-label={`Model: ${modelPillText}`}
                  title={modelPillTooltip}
                >
                  <Cpu size={13} className="rc-chat-pill-icon-mobile" />
                  <span className="rc-chat-pill-text rc-chat-model-pill-label">
                    {modelPillText}
                  </span>
                  {hasCustomParams && (
                    <span
                      className="rc-chat-advanced-dot"
                      title={customParamsTip}
                      aria-label={customParamsTip}
                    />
                  )}
                  <ChevronDown size={12} />
                </button>

                {modelOpen && (
                  <ModelPickerPopover
                    providers={providers}
                    selectedProviderId={selectedProviderId}
                    selectedModel={selectedModel}
                    genParams={genParams}
                    onChangeGenParams={onChangeGenParams}
                    onSelectModel={onSelectModel}
                    onOpenConfigModal={onOpenConfigModal}
                    onClose={() => setModelOpen(false)}
                  />
                )}
              </div>

              {/* Send / Stop button */}
              {loading ? (
                <button
                  type="button"
                  className="rc-chat-send-btn stop"
                  onClick={onStop}
                  title={streaming ? 'Stop generating' : 'Cancel request'}
                  aria-label={streaming ? 'Stop generating' : 'Cancel request'}
                >
                  <Square size={12} fill="currentColor" />
                </button>
              ) : (
                <button
                  type="button"
                  className="rc-chat-send-btn"
                  onClick={onSend}
                  disabled={!canSend}
                  title={
                    lengthGuard.overLimit
                      ? 'Message exceeds 50,000 character limit'
                      : !providerConfigured
                      ? `Provider "${selectedProviderId}" is not configured`
                      : 'Send message'
                  }
                  aria-label="Send message"
                >
                  <ArrowUp size={16} />
                </button>
              )}
            </div>
          </div>
        </div>

        <div className="rc-chat-composer-meta-row">
          <div className={`rc-chat-composer-hint ${focused ? 'visible' : ''}`}>
            Enter to send · Shift+Enter for newline
          </div>
          {lengthGuard.showCounter && (
            <div
              className={`rc-chat-char-counter ${lengthGuard.atLimit ? 'warn' : ''}`}
              role="status"
            >
              {lengthGuard.label}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
