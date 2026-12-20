import React, { useState, useEffect, useRef, useMemo } from 'react';
import { Search, Check, Settings } from 'lucide-react';
import { fetchProviderModelsMap } from './streamClient';

export default function ModelPickerPopover({
  providers,
  selectedProviderId,
  selectedModel,
  onSelectModel,
  onOpenConfigModal,
  onClose,
}) {
  const [query, setQuery] = useState('');
  const [modelsMap, setModelsMap] = useState({});
  const [loadingModels, setLoadingModels] = useState(true);
  const ref = useRef(null);
  const searchRef = useRef(null);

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
