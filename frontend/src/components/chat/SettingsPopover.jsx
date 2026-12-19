import React, { useRef, useEffect } from 'react';
import { Settings, Brain, X } from 'lucide-react';

export default function SettingsPopover({
  researchMode,
  researchModes,
  onChangeMode,
  providers,
  selectedProviderId,
  onChangeProvider,
  workspaceMemoriesCount,
  onOpenConfigModal,
  onClose,
}) {
  const ref = useRef(null);

  useEffect(() => {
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

  return (
    <>
      <div className="rc-chat-sheet-backdrop" onClick={onClose} />
      <div className="rc-chat-popover rc-chat-settings-popover" ref={ref} role="dialog" aria-label="Chat settings">
        <div className="rc-chat-popover-head">
          <span>Chat settings</span>
          <button
            type="button"
            className="rc-chat-icon-btn sm"
            onClick={onClose}
            aria-label="Close chat settings"
          >
            <X size={14} />
          </button>
        </div>

        <div className="rc-chat-popover-section">
          <div className="rc-chat-popover-label">Mode</div>
          <div className="rc-chat-segmented">
            {researchModes.map((m) => (
              <button
                key={m.value}
                type="button"
                className={`rc-chat-seg-btn ${researchMode === m.value ? 'active' : ''}`}
                onClick={() => onChangeMode(m.value)}
              >
                {m.label}
              </button>
            ))}
          </div>
        </div>

        <div className="rc-chat-popover-section">
          <label className="rc-chat-popover-label" htmlFor="rc-chat-provider-select">
            Model / Provider
          </label>
          {providers.length > 0 ? (
            <select
              id="rc-chat-provider-select"
              className="rc-chat-select"
              value={selectedProviderId}
              onChange={(e) => onChangeProvider(e.target.value)}
            >
              {providers.map((p) => (
                <option key={p.provider_id} value={p.provider_id}>
                  {p.provider_id}{p.has_key ? '' : ' (no key)'}
                </option>
              ))}
            </select>
          ) : (
            <div className="rc-chat-popover-meta">Using default configured provider</div>
          )}
        </div>

        {workspaceMemoriesCount > 0 && (
          <div className="rc-chat-popover-section">
            <div className="rc-chat-popover-meta" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <Brain size={13} />
              <span>{workspaceMemoriesCount} workspace memories active</span>
            </div>
          </div>
        )}

        <div className="rc-chat-popover-section">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={onOpenConfigModal}
            style={{ width: '100%', display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 6, fontSize: 12 }}
          >
            <Settings size={13} />
            <span>Configure providers</span>
          </button>
        </div>
      </div>
    </>
  );
}
