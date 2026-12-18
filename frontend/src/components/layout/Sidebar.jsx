import React from 'react';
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
} from 'lucide-react';
import { useApp } from '../../context/AppContext';
import { PRIMARY_NAV_ITEMS, isNavItemActive } from './navConfig';

const NAV_ICONS = {
  home: Home,
  discover: Compass,
  library: Library,
  chat: MessageSquare,
  analysis: FlaskConical,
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
          /* When closed: ONLY sidebar icon is visible */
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

            return (
              <NavLink
                key={item.key}
                to={item.to}
                end={item.end}
                className={`nav-item ${active ? 'active' : ''}`}
                title={item.label}
                onClick={() => mobileSidebarOpen && setMobileSidebarOpen(false)}
              >
                <div className="nav-item-left">
                  <Icon size={15} strokeWidth={1.8} className="nav-item-icon" />
                  <span className="nav-item-label">{item.label}</span>
                </div>
              </NavLink>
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
