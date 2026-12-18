import React, { useState, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Search,
  BookOpen,
  Workflow,
  FolderKanban,
  Upload,
  FileText,
  MessageSquare,
  Lightbulb,
  Columns3,
  Network,
  BarChart3,
  FileEdit,
  Settings,
} from 'lucide-react';
import { useApp } from '../../context/AppContext';
import { COMMAND_PALETTE_ITEMS } from '../layout/navConfig';

const CMD_ICONS = {
  search: Search,
  'search-results': BookOpen,
  litgraph: Workflow,
  workspaces: FolderKanban,
  create: Upload,
  'pdf-inspector': FileText,
  chat: MessageSquare,
  novelty: Lightbulb,
  compare: Columns3,
  'knowledge-graph': Network,
  'experiment-studio': BarChart3,
  manuscript: FileEdit,
  settings: Settings,
};

export default function CommandPaletteModal() {
  const { isCmdPaletteOpen, closeCmdPalette } = useApp();
  const [query, setQuery] = useState('');
  const navigate = useNavigate();

  const filteredItems = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return COMMAND_PALETTE_ITEMS;
    return COMMAND_PALETTE_ITEMS.filter(
      (item) =>
        item.label.toLowerCase().includes(q) ||
        item.keywords.toLowerCase().includes(q) ||
        item.to.toLowerCase().includes(q)
    );
  }, [query]);

  if (!isCmdPaletteOpen) return null;

  const jumpTo = (path) => {
    setQuery('');
    closeCmdPalette();
    navigate(path);
  };

  const handleKeyDown = (e) => {
    if (e.key === 'Enter') {
      const q = query.trim();
      if (filteredItems.length === 1) {
        jumpTo(filteredItems[0].to);
      } else if (q) {
        setQuery('');
        closeCmdPalette();
        navigate(`/search?q=${encodeURIComponent(q)}`);
      }
    }
  };

  return (
    <div
      className="modal-overlay"
      id="cmd-palette-overlay"
      style={{ display: 'flex' }}
      onClick={(e) => {
        if (e.target.id === 'cmd-palette-overlay') closeCmdPalette();
      }}
    >
      <div className="cmd-palette-card">
        <div className="cmd-input-row">
          <Search size={16} style={{ color: 'var(--text-muted)' }} />
          <input
            type="text"
            id="cmd-palette-input"
            placeholder="Type a paper title, DOI, topic, or command..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            autoFocus
          />
          <span className="kbd-badge" onClick={closeCmdPalette} style={{ cursor: 'pointer' }}>
            ESC
          </span>
        </div>
        <div className="cmd-results-list" style={{ maxHeight: '55vh', overflowY: 'auto' }}>
          {filteredItems.map((item) => {
            const Icon = CMD_ICONS[item.key] || Search;
            return (
              <div key={item.key} className="cmd-item" onClick={() => jumpTo(item.to)}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Icon size={15} style={{ color: 'var(--text-muted)' }} />
                  <span>{item.label}</span>
                </div>
                <span className="kbd-badge">Jump</span>
              </div>
            );
          })}
          {filteredItems.length === 0 && query.trim() && (
            <div
              className="cmd-item"
              onClick={() => jumpTo(`/search?q=${encodeURIComponent(query.trim())}`)}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Search size={15} style={{ color: 'var(--text-muted)' }} />
                <span>Search literature for &ldquo;{query.trim()}&rdquo;</span>
              </div>
              <span className="kbd-badge">Enter</span>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
