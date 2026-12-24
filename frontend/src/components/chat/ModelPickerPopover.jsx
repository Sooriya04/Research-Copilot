import React, { useState, useEffect, useRef, useMemo } from 'react';
import { Search, Check, Settings, ChevronDown, ChevronRight } from 'lucide-react';
import { fetchProviderModelsMap } from './streamClient';
import {
  MIN_TEMPERATURE,
  MAX_TEMPERATURE,
  MIN_MAX_TOKENS,
  MAX_MAX_TOKENS,
  clampTemperature,
  clampMaxTokens,
  isParamSupported,
  getModelContextWindow,
  formatContextWindowDisplay,
} from './genParams';

export default function ModelPickerPopover({
  providers,
  selectedProviderId,
  selectedModel,
  genParams = { temperature: null, max_tokens: null },
  onChangeGenParams,
  onSelectModel,
  onOpenConfigModal,
  onClose,
}) {
  const [query, setQuery] = useState('');
  const [modelsMap, setModelsMap] = useState({});
  const [loadingModels, setLoadingModels] = useState(true);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [maxTokDraft, setMaxTokDraft] = useState(
    genParams?.max_tokens != null ? String(genParams.max_tokens) : ''
  );
  const [maxTokHint, setMaxTokHint] = useState('');
  const ref = useRef(null);
  const searchRef = useRef(null);

  useEffect(() => {
    setMaxTokDraft(genParams?.max_tokens != null ? String(genParams.max_tokens) : '');
    setMaxTokHint('');
  }, [genParams?.max_tokens, selectedProviderId, selectedModel]);

  const tempUnsupported = !isParamSupported(selectedProviderId, 'temperature');
  const maxTokUnsupported = !isParamSupported(selectedProviderId, 'max_tokens');
  const selectedCtx = getModelContextWindow(selectedProviderId, selectedModel);
  const selectedCtxDisplay = selectedCtx
    ? formatContextWindowDisplay(selectedCtx.contextWindow, selectedCtx.windowSource)
    : null;
  const providerDisplayName = selectedProviderId || 'This provider';

  useEffect(() => {
    let active = true;
    setLoadingModels(true);
    fetchProviderModelsMap(providers)
      .then((map) => {
        if (active) setModelsMap(map);
      })
      .finally(() => {
        if (active) setLoadingModels(false);
      });
    return () => {
      active = false;
    };
  }, [providers]);

  useEffect(() => {
    searchRef.current?.focus();
    const handleOutside = (e) => {
      if (ref.current && !ref.current.contains(e.target)) {
        onClose();
      }
    };
    const handleEsc = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [onClose]);

  const filteredGroups = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (providers || [])
      .map((p) => {
        const models = modelsMap[p.provider_id] || (p.model ? [p.model] : []);
        const matchingModels = q
          ? models.filter(
              (m) =>
                m.toLowerCase().includes(q) ||
                p.provider_id.toLowerCase().includes(q)
            )
          : models;
        const providerMatches = !q || p.provider_id.toLowerCase().includes(q);
        if (!providerMatches && matchingModels.length === 0) return null;
        return {
          ...p,
          models: matchingModels,
        };
      })
      .filter(Boolean);
  }, [providers, modelsMap, query]);

  return (
    <>
      <div className="rc-chat-sheet-backdrop" onClick={onClose} />
      <div
        ref={ref}
        className="rc-chat-popover rc-chat-model-popover"
        role="dialog"
        aria-label="Select model and provider"
      >
        <div className="rc-chat-model-search">
          <Search size={13} className="rc-chat-model-search-icon" />
          <input
            ref={searchRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search models or providers…"
            aria-label="Search models"
          />
        </div>

        <div className="rc-chat-model-groups" role="listbox" aria-label="Models">
          {loadingModels && (providers || []).length > 0 && (
            <div className="rc-chat-model-skeleton" aria-hidden="true">
              <div className="rc-chat-skeleton-line" />
              <div className="rc-chat-skeleton-line short" />
            </div>
          )}

          {filteredGroups.length === 0 ? (
            <div className="rc-chat-model-empty">No matching models</div>
          ) : (
            filteredGroups.map((group) => {
              const configured = Boolean(group.has_key);
              return (
                <div
                  key={group.provider_id}
                  className={`rc-chat-model-group ${configured ? '' : 'unconfigured'}`}
                >
                  <div className="rc-chat-model-group-head">
                    <span className="rc-chat-model-group-name">
                      <span
                        className={`rc-chat-status-dot ${configured ? 'green' : 'grey'}`}
                        aria-hidden="true"
                      />
                      <span>{group.provider_id}</span>
                    </span>
                    {!configured && (
                      <button
                        type="button"
                        className="rc-chat-setup-link"
                        onClick={() => {
                          onClose();
                          onOpenConfigModal();
                        }}
                      >
                        Set up
                      </button>
                    )}
                  </div>

                  {group.models.length > 0 ? (
                    group.models.map((modelName) => {
                      const isSelected =
                        group.provider_id === selectedProviderId &&
                        modelName === selectedModel;
                      const ctx = getModelContextWindow(group.provider_id, modelName);
                      const ctxDisplay = ctx
                        ? formatContextWindowDisplay(ctx.contextWindow, ctx.windowSource)
                        : null;
                      return (
                        <button
                          key={`${group.provider_id}:${modelName}`}
                          type="button"
                          role="option"
                          aria-selected={isSelected}
                          disabled={!configured}
                          className={`rc-chat-model-option ${isSelected ? 'selected' : ''}`}
                          onClick={() => {
                            onSelectModel(group.provider_id, modelName);
                            onClose();
                          }}
                        >
                          <span className="rc-chat-model-option-name">{modelName}</span>
                          {ctxDisplay?.label && (
                            <span
                              className="rc-chat-model-ctx"
                              title={ctxDisplay.tooltip}
                              style={{
                                marginLeft: 'auto',
                                paddingLeft: '8px',
                                fontSize: '11px',
                                color: 'var(--text-muted, #888)',
                                opacity: ctxDisplay.isAssumed ? 0.65 : 0.9,
                                fontStyle: ctxDisplay.isAssumed ? 'italic' : 'normal',
                                flexShrink: 0,
                              }}
                            >
                              {ctxDisplay.label}
                            </span>
                          )}
                          {isSelected && <Check size={13} className="rc-chat-model-check" />}
                        </button>
                      );
                    })
                  ) : (
                    <div className="rc-chat-model-none">No default model</div>
                  )}
                </div>
              );
            })
          )}
        </div>

        <div className="rc-chat-advanced-wrap">
          <button
            type="button"
            className="rc-chat-advanced-toggle"
            onClick={() => setAdvancedOpen((v) => !v)}
            aria-expanded={advancedOpen}
          >
            {advancedOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
            <span>Advanced</span>
            {(genParams?.temperature != null || genParams?.max_tokens != null) && (
              <span className="rc-chat-advanced-dot" aria-hidden="true" />
            )}
          </button>

          {advancedOpen && (
            <div className="rc-chat-advanced-body">
              <div className={`rc-chat-param-row ${tempUnsupported ? 'disabled' : ''}`}>
                <div className="rc-chat-param-head">
                  <label htmlFor="rc-chat-temp-slider">Temperature</label>
                  <div className="rc-chat-param-meta">
                    <span>
                      {genParams?.temperature != null ? genParams.temperature.toFixed(1) : 'Default'}
                    </span>
                    {genParams?.temperature != null && !tempUnsupported && (
                      <button
                        type="button"
                        className="rc-chat-param-reset"
                        onClick={() => onChangeGenParams?.({ ...genParams, temperature: null })}
                      >
                        Reset
                      </button>
                    )}
                  </div>
                </div>
                <input
                  id="rc-chat-temp-slider"
                  type="range"
                  min={MIN_TEMPERATURE}
                  max={MAX_TEMPERATURE}
                  step="0.1"
                  disabled={tempUnsupported}
                  value={genParams?.temperature ?? 0.7}
                  onChange={(e) => {
                    const nextTemp = clampTemperature(e.target.value);
                    onChangeGenParams?.({ ...genParams, temperature: nextTemp });
                  }}
                />
                {tempUnsupported && (
                  <div className="rc-chat-param-hint">{providerDisplayName} ignores this setting</div>
                )}
              </div>

              <div className={`rc-chat-param-row ${maxTokUnsupported ? 'disabled' : ''}`}>
                <div className="rc-chat-param-head">
                  <label htmlFor="rc-chat-max-tokens-input">Max output tokens</label>
                  {genParams?.max_tokens != null && !maxTokUnsupported && (
                    <button
                      type="button"
                      className="rc-chat-param-reset"
                      onClick={() => {
                        setMaxTokDraft('');
                        setMaxTokHint('');
                        onChangeGenParams?.({ ...genParams, max_tokens: null });
                      }}
                    >
                      Reset
                    </button>
                  )}
                </div>
                <input
                  id="rc-chat-max-tokens-input"
                  type="number"
                  min={MIN_MAX_TOKENS}
                  max={MAX_MAX_TOKENS}
                  placeholder="Default"
                  disabled={maxTokUnsupported}
                  className="rc-chat-param-number"
                  value={maxTokDraft}
                  onChange={(e) => {
                    setMaxTokDraft(e.target.value);
                    setMaxTokHint('');
                  }}
                  onBlur={() => {
                    const { value, clamped } = clampMaxTokens(maxTokDraft);
                    setMaxTokDraft(value != null ? String(value) : '');
                    if (clamped) {
                      setMaxTokHint(`Clamped to ${MIN_MAX_TOKENS}–${MAX_MAX_TOKENS}`);
                    }
                    onChangeGenParams?.({ ...genParams, max_tokens: value });
                  }}
                />
                {maxTokUnsupported ? (
                  <div className="rc-chat-param-hint">{providerDisplayName} ignores this setting</div>
                ) : (
                  <>
                    {selectedCtxDisplay?.base && (
                      <div className="rc-chat-param-hint">
                        Model context: {selectedCtxDisplay.base}. Output is limited to fit the conversation.
                      </div>
                    )}
                    {maxTokHint && <div className="rc-chat-param-hint">{maxTokHint}</div>}
                  </>
                )}
              </div>
            </div>
          )}
        </div>

        <div className="rc-chat-model-footer">
          <button
            type="button"
            className="rc-chat-model-config-btn"
            onClick={() => {
              onClose();
              onOpenConfigModal();
            }}
          >
            <Settings size={13} />
            <span>Configure providers</span>
          </button>
        </div>
      </div>
    </>
  );
}
