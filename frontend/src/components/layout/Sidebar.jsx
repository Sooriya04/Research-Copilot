import React, { useState, useEffect } from 'react';
import { NavLink, useLocation, useNavigate } from 'react-router-dom';
import {
  Home,
  Compass,
  Library,
  MessageSquare,
  FlaskConical,
  Settings,
  Sparkles,
  PanelLeft,
  ChevronDown,
  ChevronRight,
  Search,
  BookOpen,
  Workflow,
  FolderKanban,
  Upload,
  FileText,
  Lightbulb,
  Columns3,
  Network,
  BarChart3,
  FileEdit,
} from 'lucide-react';
import { useApp } from '../../context/AppContext';
import {
  PRIMARY_NAV_ITEMS,
  isNavItemActive,
  isChildNavActive,
  getExpandedParentKeys,
} from './navConfig';

const NAV_ICONS = {
  home: Home,
  discover: Compass,
  library: Library,
  chat: MessageSquare,
  analysis: FlaskConical,
};

const CHILD_ICONS = {
  search: Search,
  'search-results': BookOpen,
  litgraph: Workflow,
  workspaces: FolderKanban,
  create: Upload,
  'pdf-inspector': FileText,
  novelty: Lightbulb,
  'research-ideas': Sparkles,
  compare: Columns3,
  'knowledge-graph': Network,
  'experiment-studio': BarChart3,
  manuscript: FileEdit,
};

export default function Sidebar() {
  const location = useLocation();
  const navigate = useNavigate();
  const {
    systemConnected,
    sidebarCollapsed,
    toggleSidebar,
    mobileSidebarOpen,
    setMobileSidebarOpen,
  } = useApp();

  const [expandedKeys, setExpandedKeys] = useState(() => {
    const initial = new Set(getExpandedParentKeys(location.pathname));
    return initial;
  });

  // Automatically expand the parent group when navigating to a child route
  useEffect(() => {
    const activeParents = getExpandedParentKeys(location.pathname);
    if (activeParents.length === 0) return;
    setExpandedKeys((prev) => {
      const hasAll = activeParents.every((k) => prev.has(k));
      if (hasAll) return prev;
      const next = new Set(prev);
      activeParents.forEach((k) => next.add(k));
      return next;
    });
  }, [location.pathname]);

  const toggleGroup = (key) => {
    setExpandedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  return (
    <aside
      className={`sidebar ${sidebarCollapsed ? 'collapsed' : ''} ${mobileSidebarOpen ? 'mobile-open' : ''}`}
      id="main-sidebar"
    >
      {/* ── Brand Header with inside toggle bar ── */}
      <div className="sidebar-brand-header">
        {!sidebarCollapsed ? (
          <>
            <div
              className="sidebar-brand-content"
              onClick={() => navigate('/')}
              title="Research Copilot Home"
            >
              <div className="sidebar-brand-logo">
                <Sparkles size={13} style={{ color: '#fff' }} />
              </div>
              <div className="sidebar-brand-text">
                <h2 className="sidebar-brand-title">Research Copilot</h2>
                <span className="sidebar-brand-subtitle">AI Research Engineer</span>
              </div>
            </div>
            <button
              type="button"
              className="sidebar-toggle-icon-btn"
              onClick={toggleSidebar}
              title="Collapse sidebar"
              aria-label="Collapse sidebar"
            >
              <PanelLeft size={16} strokeWidth={1.8} />
            </button>
          </>
        ) : (
          <button
            type="button"
            className="sidebar-toggle-icon-btn collapsed-toggle"
            onClick={toggleSidebar}
            title="Expand sidebar"
            aria-label="Expand sidebar"
          >
            <PanelLeft size={17} strokeWidth={1.8} />
          </button>
        )}
      </div>

      {/* ── Scrollable Navigation Body ── */}
      <nav className="sidebar-nav" aria-label="Primary navigation">
        <div className="sidebar-nav-group">
          {PRIMARY_NAV_ITEMS.map((item) => {
            const Icon = NAV_ICONS[item.key] || Home;
            const active = isNavItemActive(item, location.pathname);
            const hasChildren = Array.isArray(item.children) && item.children.length > 0;
            const isExpanded = hasChildren && expandedKeys.has(item.key);

            return (
              <div key={item.key} className="sidebar-item-block">
                <div style={{ display: 'flex', alignItems: 'center', gap: 2 }}>
                  <NavLink
                    to={item.to}
                    end={item.end}
                    className={`nav-item ${active ? 'active' : ''}`}
                    title={item.label}
                    style={{ flex: 1, minWidth: 0 }}
                    onClick={() => {
                      if (hasChildren && !sidebarCollapsed) {
                        setExpandedKeys((prev) => {
                          const next = new Set(prev);
                          next.add(item.key);
                          return next;
                        });
                      }
                      if (mobileSidebarOpen) setMobileSidebarOpen(false);
                    }}
                  >
                    <div className="nav-item-left">
                      <Icon size={15} strokeWidth={1.8} className="nav-item-icon" />
                      <span className="nav-item-label">{item.label}</span>
                    </div>
                  </NavLink>

                  {hasChildren && !sidebarCollapsed && (
                    <button
                      type="button"
                      onClick={() => toggleGroup(item.key)}
                      aria-label={`${isExpanded ? 'Collapse' : 'Expand'} ${item.label}`}
                      aria-expanded={isExpanded}
                      title={`${isExpanded ? 'Collapse' : 'Expand'} ${item.label}`}
                      style={{
                        background: 'transparent',
                        border: 'none',
                        color: 'var(--text-muted)',
                        cursor: 'pointer',
                        padding: '6px 5px',
                        borderRadius: 'var(--radius-sm, 6px)',
                        display: 'inline-flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        flexShrink: 0,
                      }}
                    >
                      {isExpanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                    </button>
                  )}
                </div>

                {hasChildren && isExpanded && !sidebarCollapsed && (
                  <div
                    role="group"
                    aria-label={`${item.label} sub-navigation`}
                    style={{
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 1,
                      marginLeft: 14,
                      paddingLeft: 10,
                      borderLeft: '1px solid var(--border-subtle)',
                      marginTop: 2,
                      marginBottom: 4,
                    }}
                  >
                    {item.children.map((child) => {
                      const ChildIcon = CHILD_ICONS[child.key] || FileText;
                      const childActive = isChildNavActive(child, location.pathname);
                      return (
                        <NavLink
                          key={child.key}
                          to={child.to}
                          className={`nav-item ${childActive ? 'active' : ''}`}
                          title={child.label}
                          onClick={() => mobileSidebarOpen && setMobileSidebarOpen(false)}
                          style={{
                            padding: '5px 8px',
                            fontSize: 12,
                            minHeight: 28,
                            color: childActive ? 'var(--text-primary)' : 'var(--text-secondary)',
                          }}
                        >
                          <div className="nav-item-left" style={{ gap: 8 }}>
                            <ChildIcon size={13} strokeWidth={1.75} className="nav-item-icon" />
                            <span className="nav-item-label">{child.label}</span>
                          </div>
                        </NavLink>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </nav>

      {/* ── Sidebar Footer / Bottom Section ── */}
      <div className="sidebar-footer">
        <NavLink
          to="/settings"
          className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          title="Settings"
          onClick={() => mobileSidebarOpen && setMobileSidebarOpen(false)}
        >
          <div className="nav-item-left">
            <Settings size={15} strokeWidth={1.8} className="nav-item-icon" />
            <span className="nav-item-label">Settings</span>
          </div>
        </NavLink>

        {/* Database and API connection status */}
        <div
          className="sidebar-status-container"
          title={systemConnected ? 'Database & API Connected (SQLite)' : 'API Connecting...'}
        >
          <div className="system-status-indicator">
            <span
              className={`status-dot ${systemConnected ? 'connected' : 'disconnected'}`}
            />
            {!sidebarCollapsed && (
              <span className="system-status-text">
                {systemConnected ? 'SQLite & API Connected' : 'API Connecting...'}
              </span>
            )}
          </div>
        </div>
      </div>
    </aside>
  );
}
