import React, { createContext, useContext, useState, useEffect, useRef, useCallback, useMemo } from 'react';
import {
  MAX_SELECTED_PAPERS,
  addPaperToSelection,
  removePaperFromSelection,
  togglePaperInSelection,
  getPaperIdentity,
  createCitationTarget,
} from '../utils/researchState';
import { ensureIngestion } from '../components/chat/ingestStatus';
import { warmupScheduler, isWorkspaceDeactivated } from '../utils/workspaceWarmup';

const AppContext = createContext(null);

const getWsKey = (wsId, key) => (wsId ? `rc_ws_${wsId}_${key}` : `rc_${key}`);

const readStoredJson = (key, fallback = null) => {
  try {
    const saved = localStorage.getItem(key);
    return saved ? JSON.parse(saved) : fallback;
  } catch {
    return fallback;
  }
};

const readStoredActiveWorkspace = () => {
  try {
    if (localStorage.getItem('rc_workspace_deactivated') === 'true') {
      return null;
    }
    return readStoredJson('rc_active_workspace', null);
  } catch {
    return null;
  }
};

// Safe storage utilities to prevent "DOMException: The quota has been exceeded" crashes
export const safeStorageSet = (key, value) => {
  try {
    localStorage.setItem(key, value);
  } catch (err) {
    console.warn(`[Storage] Quota exceeded while writing '${key}'. Auto-pruning bloated caches...`);
    try {
      const keysToPurge = [];
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && (
          k.includes('_search_results') ||
          k.includes('_reader_paper') ||
          k.includes('_litgraph_data')
        )) {
          if (k !== key) {
            keysToPurge.push(k);
          }
        }
      }
      keysToPurge.forEach((k) => {
        try { localStorage.removeItem(k); } catch {}
      });
      localStorage.setItem(key, value);
    } catch {
      console.warn(`[Storage] Pruning insufficient for '${key}'. Skipping persistence.`);
    }
  }
};

export const safeStorageRemove = (key) => {
  try {
    localStorage.removeItem(key);
  } catch {}
};

// Compact large paper payloads before storing in 5MB-limited localStorage
const compactPaperForStorage = (p) => {
  if (!p) return null;
  return {
    id: p.id,
    title: p.title,
    authors: (p.authors || []).slice(0, 5),
    year: p.year,
    doi: p.doi,
    arxiv_id: p.arxiv_id,
    openalex_id: p.openalex_id,
    abstract: p.abstract ? String(p.abstract).slice(0, 300) : '',
    citation_count: p.citation_count || 0,
    primary_source: p.primary_source || 'unknown',
    url: p.url,
    pdf_url: p.pdf_url,
    topics: (p.topics || []).slice(0, 5),
  };
};

// Compact LitGraph data before storing in localStorage
const compactLitGraphForStorage = (data) => {
  if (!data) return null;
  return {
    target: data.target,
    nodes: (data.nodes || []).slice(0, 45).map((n) => ({
      id: n.id,
      title: n.title,
      authors: (n.authors || []).slice(0, 3),
      year: n.year,
      citationCount: n.citationCount || 0,
      radius: n.radius,
      isSeed: n.isSeed,
      url: n.url,
      doi: n.doi,
    })),
    links: (data.links || []).slice(0, 150).map((l) => ({
      source: typeof l.source === 'object' ? l.source.id : l.source,
      target: typeof l.target === 'object' ? l.target.id : l.target,
      weight: l.weight,
    })),
  };
};

export function AppProvider({ children }) {
  // Read active workspace once on initial mount instead of re-parsing JSON per state hook
  const initialWsRef = useRef(undefined);
  if (initialWsRef.current === undefined) {
    initialWsRef.current = readStoredActiveWorkspace();
  }
  const initialWsId = initialWsRef.current?.id || null;

  const [theme, setTheme] = useState(() => localStorage.getItem('rc_theme') || 'light');
  const [sessionId, setSessionId] = useState(() => localStorage.getItem('rc_session_id') || `sess-${Math.random().toString(36).substring(2, 9)}`);
  const [isCmdPaletteOpen, setIsCmdPaletteOpen] = useState(false);
  const [selectedPaper, setSelectedPaper] = useState(null);
  const [systemConnected, setSystemConnected] = useState(true);

  // Responsive Sidebar States
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => {
    try {
      if (new URLSearchParams(window.location.search).get('collapsed') === 'true') {
        return true;
      }
      return localStorage.getItem('rc_sidebar_collapsed') === 'true';
    } catch {
      return false;
    }
  });
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);

  const toggleSidebar = useCallback(() => {
    setSidebarCollapsed((prev) => {
      const next = !prev;
      try {
        localStorage.setItem('rc_sidebar_collapsed', String(next));
      } catch {}
      return next;
    });
  }, []);

  // Workspace Management State
  const [workspaces, setWorkspaces] = useState([]);
  const [activeWorkspace, setActiveWorkspace] = useState(() => initialWsRef.current);
  const [isWorkspaceModalOpen, setIsWorkspaceModalOpen] = useState(false);
  const [workspaceModalInitialTitle, setWorkspaceModalInitialTitle] = useState('');
  const [isImportModalOpen, setIsImportModalOpen] = useState(false);

  // Active Workspace ID reference for state scoping
  const activeWsId = activeWorkspace?.id || null;

  // Workspace-Scoped States
  const [searchQuery, setSearchQuery] = useState(() => {
    try {
      return localStorage.getItem(getWsKey(initialWsId, 'search_query')) || (initialWsRef.current?.title || '');
    } catch {
      return '';
    }
  });

  const [searchResults, setSearchResults] = useState(() => readStoredJson(getWsKey(initialWsId, 'search_results'), []));

  const [sourceCounts, setSourceCounts] = useState(() => readStoredJson(getWsKey(initialWsId, 'source_counts'), {}));

  const DEFAULT_SOURCES = useMemo(() => ['arxiv', 'openalex', 'semanticscholar'], []);

  const [selectedSources, setSelectedSources] = useState(() => {
    try {
      const saved = localStorage.getItem('rc_sources');
      if (saved) {
        const parsed = JSON.parse(saved);
        // If user had the old noisy sources saved, reset to the clean default
        const noisySources = ['crossref', 'europepmc', 'pubmed', 'huggingface', 'paperswithcode'];
        const hasNoisy = parsed.some(s => noisySources.includes(s));
        if (hasNoisy) {
          localStorage.removeItem('rc_sources');
          return ['arxiv', 'openalex', 'semanticscholar'];
        }
        return parsed;
      }
      return ['arxiv', 'openalex', 'semanticscholar'];
    } catch {
      return ['arxiv', 'openalex', 'semanticscholar'];
    }
  });

  const [selectedPapers, setSelectedPapers] = useState(() => readStoredJson(getWsKey(initialWsId, 'comparison_papers'), []));

  const [pendingCitationTarget, setPendingCitationTarget] = useState(null);

  const [activeReaderPaper, setActiveReaderPaperState] = useState(() => readStoredJson(getWsKey(initialWsId, 'reader_paper'), null));

  const [addedToGraphPaperIds, setAddedToGraphPaperIds] = useState(() => readStoredJson(getWsKey(initialWsId, 'added_graph_papers'), []));

  const [litGraphData, setLitGraphData] = useState(() => readStoredJson(getWsKey(initialWsId, 'litgraph_data'), null));

  const [litGraphTarget, setLitGraphTarget] = useState(() => {
    try {
      return localStorage.getItem(getWsKey(initialWsId, 'litgraph_target')) || '';
    } catch {
      return '';
    }
  });

  // Proactive cleanup on mount to recover quota if browser storage is already full from previous crashes
  useEffect(() => {
    try {
      let totalLength = 0;
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        const v = localStorage.getItem(k);
        if (v) totalLength += v.length;
      }
      if (totalLength > 2000000) {
        console.info('[Storage] High localStorage usage detected. Auto-cleaning legacy cache blobs...');
        for (let i = localStorage.length - 1; i >= 0; i--) {
          const k = localStorage.key(i);
          if (k && (k.includes('_reader_paper') || k.includes('_litgraph_data') || k.includes('_search_results'))) {
            localStorage.removeItem(k);
          }
        }
      }
    } catch (e) {
      console.warn('[Storage] Startup cleanup notice:', e);
    }
  }, []);

  // Long-Term Workspace Research Memory & Hypotheses Ledger
  const [workspaceMemories, setWorkspaceMemories] = useState([]);
  const activeWorkspaceIdRef = useRef(activeWorkspace?.id || null);
  const memoriesControllerRef = useRef(null);
  const memoriesReqIdRef = useRef(0);
  const litGraphControllerRef = useRef(null);
  const litGraphReqIdRef = useRef(0);
  const searchControllerRef = useRef(null);
  const searchReqIdRef = useRef(0);

  useEffect(() => {
    activeWorkspaceIdRef.current = activeWorkspace?.id || null;
  }, [activeWorkspace]);

  const prefetchLitGraph = useCallback((queryText, wsId) => {
    if (!queryText) return;
    if (litGraphControllerRef.current) {
      litGraphControllerRef.current.abort();
    }
    const controller = new AbortController();
    litGraphControllerRef.current = controller;
    const reqId = ++litGraphReqIdRef.current;

    fetch(`/api/v1/litgraph/query?q=${encodeURIComponent(queryText)}`, { signal: controller.signal })
      .then(async (lRes) => {
        if (!lRes.ok) return;
        const lData = await lRes.json();
        if (reqId !== litGraphReqIdRef.current || activeWorkspaceIdRef.current !== wsId) return;
        if (lData.nodes) {
          const minR = 5, maxR = 24;
          lData.nodes = lData.nodes.map((n) => {
            const count = n.citationCount || 0;
            const r = count > 0 ? Math.max(minR, Math.min(maxR, Math.sqrt(Math.log10(count + 1) * 80))) : minR;
            return { ...n, radius: r };
          });
        }
        setLitGraphData(lData);
        setLitGraphTarget(queryText);
        safeStorageSet(getWsKey(wsId, 'litgraph_data'), JSON.stringify(compactLitGraphForStorage(lData)));
        safeStorageSet(getWsKey(wsId, 'litgraph_target'), queryText);
      })
      .catch((err) => {
        if (err?.name !== 'AbortError') {
          console.debug('Parallel LitGraph fetch error:', err);
        }
      });
  }, []);

  const fetchWorkspaceMemories = useCallback(async (wsId) => {
    if (memoriesControllerRef.current) {
      memoriesControllerRef.current.abort();
    }
    if (!wsId) {
      memoriesReqIdRef.current += 1;
      setWorkspaceMemories([]);
      return [];
    }
    const controller = new AbortController();
    memoriesControllerRef.current = controller;
    const reqId = ++memoriesReqIdRef.current;

    try {
      const res = await fetch(`/api/v1/workbench/workspaces/${wsId}/memories`, { signal: controller.signal });
      if (res.ok) {
        const data = await res.json();
        if (reqId === memoriesReqIdRef.current && activeWorkspaceIdRef.current === wsId) {
          setWorkspaceMemories(data);
        }
        return data;
      }
    } catch (e) {
      if (e?.name !== 'AbortError') {
        console.error('[AppContext] Failed to fetch workspace memories:', e);
      }
    }
    return [];
  }, []);

  const addWorkspaceMemory = useCallback(async (wsId, memoryData) => {
    if (!wsId) return null;
    try {
      const res = await fetch(`/api/v1/workbench/workspaces/${wsId}/memories`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(memoryData),
      });
      if (res.ok) {
        const created = await res.json();
        setWorkspaceMemories((prev) => [created, ...prev]);
        return created;
      }
    } catch (e) {
      console.error('[AppContext] Failed to add workspace memory:', e);
    }
    return null;
  }, []);

  const deleteWorkspaceMemory = useCallback(async (wsId, memId) => {
    if (!wsId || !memId) return;
    try {
      await fetch(`/api/v1/workbench/workspaces/${wsId}/memories/${memId}`, { method: 'DELETE' });
      setWorkspaceMemories((prev) => prev.filter((m) => m.id !== memId));
    } catch (e) {
      console.error('[AppContext] Failed to delete workspace memory:', e);
    }
  }, []);

  useEffect(() => {
    if (activeWsId) {
      fetchWorkspaceMemories(activeWsId);
    } else {
      setWorkspaceMemories([]);
    }
  }, [activeWsId, fetchWorkspaceMemories]);

  // Notify backend of active workspace so it can warm paper indexes (debounced & deduped)
  useEffect(() => {
    if (!activeWsId || isWorkspaceDeactivated()) return;
    warmupScheduler.schedule(activeWsId);
  }, [activeWsId]);

  // Helper to load scoped state for a workspace
  const loadWorkspaceState = useCallback((wsId, defaultTitle = '') => {
    try {
      const q = localStorage.getItem(getWsKey(wsId, 'search_query')) ?? (defaultTitle || '');
      setSearchQuery(q);
      setSearchResults(readStoredJson(getWsKey(wsId, 'search_results'), []));
      setSourceCounts(readStoredJson(getWsKey(wsId, 'source_counts'), {}));
      setAddedToGraphPaperIds(readStoredJson(getWsKey(wsId, 'added_graph_papers'), []));
      setActiveReaderPaperState(readStoredJson(getWsKey(wsId, 'reader_paper'), null));
      setSelectedPapers(readStoredJson(getWsKey(wsId, 'comparison_papers'), []));
      setLitGraphData(readStoredJson(getWsKey(wsId, 'litgraph_data'), null));
      setLitGraphTarget(localStorage.getItem(getWsKey(wsId, 'litgraph_target')) || '');
    } catch (e) {
      console.error('Error loading workspace state:', e);
    }
  }, []);

  // Fetch workspaces on initial mount
  const fetchWorkspaces = useCallback(async () => {
    try {
      const res = await fetch('/api/v1/workbench/workspaces');
      if (res.ok) {
        const list = await res.json();
        setWorkspaces(list);
        // Check if user explicitly deactivated workspaces
        const isDeactivated = localStorage.getItem('rc_workspace_deactivated') === 'true';
        if (isDeactivated) {
          setActiveWorkspace(null);
          return;
        }

        const storedId = localStorage.getItem('rc_active_workspace_id');
        if (storedId && list.length > 0) {
          const found = list.find((w) => w.id === storedId);
          if (found) {
            setActiveWorkspace(found);
            localStorage.setItem('rc_active_workspace', JSON.stringify(found));
            loadWorkspaceState(found.id, found.title);
            return;
          }
        }

        // If no stored ID or workspace not found, clear stale localStorage and do not force-activate list[0]
        safeStorageRemove('rc_active_workspace');
        safeStorageRemove('rc_active_workspace_id');
        setActiveWorkspace(null);
      }
    } catch (err) {
      console.error('Failed to fetch workspaces:', err);
    }
  }, [loadWorkspaceState]);

  useEffect(() => {
    fetchWorkspaces();
  }, [fetchWorkspaces]);

  // Persist scoped workspace state independently so unrelated edits don't re-serialize everything
  useEffect(() => {
    if (!activeWsId) return;
    const timer = setTimeout(() => {
      safeStorageSet(getWsKey(activeWsId, 'search_query'), searchQuery || '');
    }, 250);
    return () => clearTimeout(timer);
  }, [activeWsId, searchQuery]);

  useEffect(() => {
    if (!activeWsId) return;
    const compactResults = (searchResults || []).slice(0, 30).map(compactPaperForStorage);
    safeStorageSet(getWsKey(activeWsId, 'search_results'), JSON.stringify(compactResults));
  }, [activeWsId, searchResults]);

  useEffect(() => {
    if (!activeWsId) return;
    safeStorageSet(getWsKey(activeWsId, 'source_counts'), JSON.stringify(sourceCounts || {}));
  }, [activeWsId, sourceCounts]);

  useEffect(() => {
    if (!activeWsId) return;
    safeStorageSet(getWsKey(activeWsId, 'added_graph_papers'), JSON.stringify(addedToGraphPaperIds || []));
  }, [activeWsId, addedToGraphPaperIds]);

  useEffect(() => {
    if (!activeWsId) return;
    safeStorageSet(getWsKey(activeWsId, 'comparison_papers'), JSON.stringify(selectedPapers || []));
  }, [activeWsId, selectedPapers]);

  useEffect(() => {
    if (!activeWsId) return;
    if (activeReaderPaper) {
      safeStorageSet(getWsKey(activeWsId, 'reader_paper'), JSON.stringify(compactPaperForStorage(activeReaderPaper)));
    } else {
      safeStorageRemove(getWsKey(activeWsId, 'reader_paper'));
    }
  }, [activeWsId, activeReaderPaper]);

  useEffect(() => {
    const key = getWsKey(activeWsId, 'litgraph_data');
    if (litGraphData) {
      safeStorageSet(key, JSON.stringify(compactLitGraphForStorage(litGraphData)));
    } else {
      safeStorageRemove(key);
    }
  }, [activeWsId, litGraphData]);

  useEffect(() => {
    const key = getWsKey(activeWsId, 'litgraph_target');
    if (litGraphTarget) {
      safeStorageSet(key, litGraphTarget);
    } else {
      safeStorageRemove(key);
    }
  }, [activeWsId, litGraphTarget]);

  const openCmdPalette = useCallback(() => setIsCmdPaletteOpen(true), []);
  const closeCmdPalette = useCallback(() => setIsCmdPaletteOpen(false), []);
  const openPaperModal = useCallback((paper) => setSelectedPaper(paper), []);
  const closePaperModal = useCallback(() => setSelectedPaper(null), []);
  const setActiveReaderPaper = useCallback((paper) => setActiveReaderPaperState(paper), []);
  const toggleTheme = useCallback(() => setTheme((prev) => (prev === 'light' ? 'dark' : 'light')), []);
  const openWorkspaceModal = useCallback((initialTitle = '') => {
    setWorkspaceModalInitialTitle(typeof initialTitle === 'string' ? initialTitle : '');
    setIsWorkspaceModalOpen(true);
  }, []);
  const closeWorkspaceModal = useCallback(() => {
    setIsWorkspaceModalOpen(false);
    setWorkspaceModalInitialTitle('');
  }, []);
  const openImportModal = useCallback(() => setIsImportModalOpen(true), []);
  const closeImportModal = useCallback(() => setIsImportModalOpen(false), []);
  const addSelectedPaper = useCallback((paper) => {
    setSelectedPapers((prev) => {
      const { next, status } = addPaperToSelection(prev, paper, MAX_SELECTED_PAPERS);
      if (status === 'limit_reached') {
        alert(`Maximum ${MAX_SELECTED_PAPERS} papers can be selected simultaneously.`);
      } else if (status === 'added' && paper) {
        ensureIngestion([paper], { workspaceId: activeWorkspaceIdRef.current });
      }
      return next;
    });
  }, []);
  const removeSelectedPaper = useCallback((paperOrId) => {
    setSelectedPapers((prev) => removePaperFromSelection(prev, paperOrId));
  }, []);
  const togglePaperSelection = useCallback((paper) => {
    setSelectedPapers((prev) => {
      const { next, status } = togglePaperInSelection(prev, paper, MAX_SELECTED_PAPERS);
      if (status === 'limit_reached') {
        alert(`Maximum ${MAX_SELECTED_PAPERS} papers can be selected simultaneously.`);
      } else if (status === 'added' && paper) {
        ensureIngestion([paper], { workspaceId: activeWorkspaceIdRef.current });
      }
      return next;
    });
  }, []);
  const clearSelectedPapers = useCallback(() => setSelectedPapers([]), []);
  const isPaperSelected = useCallback(
    (paperOrId) => {
      const id = getPaperIdentity(paperOrId);
      return Boolean(id) && selectedPapers.some((p) => getPaperIdentity(p) === id);
    },
    [selectedPapers]
  );

  const navigateToCitation = useCallback((target) => {
    const normalized = createCitationTarget(target);
    if (normalized) {
      setPendingCitationTarget(normalized);
    }
    return normalized;
  }, []);
  const clearPendingCitationTarget = useCallback(() => setPendingCitationTarget(null), []);
  const createNewSession = useCallback((newQuery = '') => {
    const newId = `sess-${Math.random().toString(36).substring(2, 9)}`;
    setSessionId(newId);
    setSearchQuery(newQuery);
    setSearchResults([]);
    setSourceCounts({});
  }, []);

  const searchQueryRef = useRef(searchQuery);
  const selectedSourcesRef = useRef(selectedSources);
  const workspacesRef = useRef(workspaces);
  useEffect(() => {
    searchQueryRef.current = searchQuery;
  }, [searchQuery]);
  useEffect(() => {
    selectedSourcesRef.current = selectedSources;
  }, [selectedSources]);
  useEffect(() => {
    workspacesRef.current = workspaces;
  }, [workspaces]);

  const loadWorkspaceStateRef = useRef(loadWorkspaceState);
  useEffect(() => {
    loadWorkspaceStateRef.current = loadWorkspaceState;
  }, [loadWorkspaceState]);

  const createWorkspace = useCallback(async (title, description = '') => {
    try {
      const res = await fetch('/api/v1/workbench/workspaces', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title, description }),
      });
      if (res.ok) {
        const newWs = await res.json();
        setWorkspaces((prev) => [newWs, ...prev.filter((w) => w.id !== newWs.id)]);
        safeStorageSet('rc_active_workspace', JSON.stringify(newWs));
        safeStorageSet('rc_active_workspace_id', newWs.id);
        safeStorageRemove('rc_workspace_deactivated');

        // Initialize clean state for this fresh workspace
        const initialQuery = title.trim();
        setSearchQuery(initialQuery);
        setSearchResults([]);
        setSourceCounts({});
        setAddedToGraphPaperIds([]);
        setActiveReaderPaperState(null);
        setSelectedPapers([]);

        safeStorageSet(getWsKey(newWs.id, 'search_query'), initialQuery);
        safeStorageSet(getWsKey(newWs.id, 'search_results'), '[]');
        safeStorageSet(getWsKey(newWs.id, 'source_counts'), '{}');
        safeStorageSet(getWsKey(newWs.id, 'added_graph_papers'), '[]');
        safeStorageSet(getWsKey(newWs.id, 'comparison_papers'), '[]');
        safeStorageRemove(getWsKey(newWs.id, 'reader_paper'));

        // Pre-fetch LitGraph in parallel for the newly created workspace topic and store it
        if (initialQuery) {
          activeWorkspaceIdRef.current = newWs.id;
          prefetchLitGraph(initialQuery, newWs.id);
        }

        closeWorkspaceModal();
        return newWs;
      }
    } catch (err) {
      console.error('Failed to create workspace:', err);
    }
    return null;
  }, [closeWorkspaceModal]);

  const switchWorkspace = useCallback((wsId) => {
    const found = workspacesRef.current.find((w) => w.id === wsId);
    if (found) {
      setActiveWorkspace(found);
      safeStorageSet('rc_active_workspace', JSON.stringify(found));
      safeStorageSet('rc_active_workspace_id', found.id);
      safeStorageRemove('rc_workspace_deactivated');
      loadWorkspaceState(found.id, found.title);
    }
  }, [loadWorkspaceState]);

  const updateWorkspaceInState = useCallback((updatedWs) => {
    if (!updatedWs?.id) return;
    setWorkspaces((prev) => prev.map((w) => (w.id === updatedWs.id ? updatedWs : w)));
    if (activeWorkspaceIdRef.current === updatedWs.id) {
      setActiveWorkspace(updatedWs);
      safeStorageSet('rc_active_workspace', JSON.stringify(updatedWs));
    }
  }, []);

  const deactivateWorkspace = useCallback(() => {
    setActiveWorkspace(null);
    safeStorageRemove('rc_active_workspace');
    safeStorageRemove('rc_active_workspace_id');
    safeStorageSet('rc_workspace_deactivated', 'true');
    setSearchQuery('');
    setSearchResults([]);
    setSourceCounts({});
    setAddedToGraphPaperIds([]);
    setActiveReaderPaperState(null);
    setSelectedPapers([]);
    setLitGraphData(null);
    setLitGraphTarget('');
  }, []);

  const deleteWorkspace = useCallback(async (wsId) => {
    try {
      await fetch(`/api/v1/workbench/workspaces/${wsId}`, { method: 'DELETE' });
      setWorkspaces((prev) => prev.filter((w) => w.id !== wsId));
      [
        'search_query',
        'search_results',
        'source_counts',
        'added_graph_papers',
        'comparison_papers',
        'reader_paper',
        'litgraph_data',
        'litgraph_target',
      ].forEach((suffix) => safeStorageRemove(getWsKey(wsId, suffix)));
      safeStorageRemove(`rc_chat_threads_${wsId}`);
      safeStorageRemove(`rc_chat_history_${wsId}`);

      if (activeWorkspaceIdRef.current === wsId) {
        setActiveWorkspace(null);
        safeStorageRemove('rc_active_workspace');
        safeStorageRemove('rc_active_workspace_id');
        safeStorageSet('rc_workspace_deactivated', 'true');
        setSearchQuery('');
        setSearchResults([]);
        setSourceCounts({});
        setAddedToGraphPaperIds([]);
        setActiveReaderPaperState(null);
        setSelectedPapers([]);
        setLitGraphData(null);
        setLitGraphTarget('');
      }
    } catch (err) {
      console.error('Failed to delete workspace:', err);
    }
  }, []);

  // Save selected sources
  useEffect(() => {
    localStorage.setItem('rc_sources', JSON.stringify(selectedSources));
  }, [selectedSources]);

  // Apply theme to document.body
  useEffect(() => {
    if (theme === 'dark') {
      document.body.classList.remove('light-theme');
      document.body.classList.add('dark-theme');
    } else {
      document.body.classList.remove('dark-theme');
      document.body.classList.add('light-theme');
    }
    localStorage.setItem('rc_theme', theme);
  }, [theme]);

  // Check system health
  useEffect(() => {
    const checkHealth = async () => {
      try {
        const res = await fetch('/api/v1/health');
        if (res.ok) {
          setSystemConnected(true);
        } else {
          setSystemConnected(false);
        }
      } catch (err) {
        setSystemConnected(false);
      }
    };
    checkHealth();
    const interval = setInterval(checkHealth, 30000);
    return () => clearInterval(interval);
  }, []);

  // Global Keyboard shortcuts
  useEffect(() => {
    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        setIsCmdPaletteOpen(false);
        setSelectedPaper(null);
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setIsCmdPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, []);

  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState(null);

  const performSearch = useCallback(async (queryText, limitNum = 10, sourcesToUse = null) => {
    const q = (queryText || searchQueryRef.current).trim();
    if (!q) return [];

    if (searchControllerRef.current) {
      searchControllerRef.current.abort();
    }
    const controller = new AbortController();
    searchControllerRef.current = controller;
    const reqId = ++searchReqIdRef.current;

    setSearchLoading(true);
    setSearchError(null);
    setSearchQuery(q);
    setSearchResults([]);
    setSourceCounts({});

    const currentWsId = activeWorkspaceIdRef.current || null;

    // Parallel search in LitGraph to pre-fetch and store information
    prefetchLitGraph(q, currentWsId);

    try {
      const res = await fetch('/api/v1/search/unified', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: controller.signal,
        body: JSON.stringify({
          query: q,
          sources: sourcesToUse || selectedSourcesRef.current,
          limit_per_source: Number(limitNum),
          workspace_id: currentWsId,
        }),
      });

      const isStale = reqId !== searchReqIdRef.current || activeWorkspaceIdRef.current !== currentWsId;
      if (isStale) return [];

      if (res.ok) {
        const data = await res.json();
        if (reqId !== searchReqIdRef.current || activeWorkspaceIdRef.current !== currentWsId) return [];
        const papers = data.papers || [];
        setSearchResults(papers);
        setSourceCounts(data.source_breakdown || {});
        return papers;
      } else {
        const err = await res.text();
        if (reqId === searchReqIdRef.current && activeWorkspaceIdRef.current === currentWsId) {
          setSearchError(`Search query error: ${err}`);
        }
        return [];
      }
    } catch (err) {
      if (err?.name !== 'AbortError' && reqId === searchReqIdRef.current && activeWorkspaceIdRef.current === currentWsId) {
        setSearchError(`Network error connecting to backend: ${err.message}`);
      }
      return [];
    } finally {
      if (reqId === searchReqIdRef.current) {
        setSearchLoading(false);
      }
    }
  }, []);

  const contextValue = useMemo(
    () => ({
      theme,
      toggleTheme,
      sessionId,
      setSessionId,
      createNewSession,
      workspaces,
      activeWorkspace,
      isWorkspaceModalOpen,
      workspaceModalInitialTitle,
      openWorkspaceModal,
      closeWorkspaceModal,
      isImportModalOpen,
      openImportModal,
      closeImportModal,
      createWorkspace,
      switchWorkspace,
      updateWorkspaceInState,
      deactivateWorkspace,
      deleteWorkspace,
      fetchWorkspaces,
      searchQuery,
      setSearchQuery,
      searchResults,
      setSearchResults,
      sourceCounts,
      setSourceCounts,
      selectedSources,
      setSelectedSources,
      addedToGraphPaperIds,
      setAddedToGraphPaperIds,
      isCmdPaletteOpen,
      openCmdPalette,
      closeCmdPalette,
      selectedPaper,
      openPaperModal,
      closePaperModal,
      systemConnected,
      selectedPapers,
      addSelectedPaper,
      removeSelectedPaper,
      togglePaperSelection,
      clearSelectedPapers,
      isPaperSelected,
      comparisonPapers: selectedPapers,
      addComparisonPaper: addSelectedPaper,
      removeComparisonPaper: removeSelectedPaper,
      clearComparisonPapers: clearSelectedPapers,
      pendingCitationTarget,
      setPendingCitationTarget,
      navigateToCitation,
      clearPendingCitationTarget,
      activeReaderPaper,
      setActiveReaderPaper,
      searchLoading,
      setSearchLoading,
      searchError,
      setSearchError,
      performSearch,
      litGraphData,
      setLitGraphData,
      litGraphTarget,
      setLitGraphTarget,
      workspaceMemories,
      fetchWorkspaceMemories,
      addWorkspaceMemory,
      deleteWorkspaceMemory,
      sidebarCollapsed,
      setSidebarCollapsed,
      toggleSidebar,
      mobileSidebarOpen,
      setMobileSidebarOpen,
    }),
    [
      theme,
      toggleTheme,
      sessionId,
      createNewSession,
      workspaces,
      activeWorkspace,
      isWorkspaceModalOpen,
      workspaceModalInitialTitle,
      openWorkspaceModal,
      closeWorkspaceModal,
      isImportModalOpen,
      openImportModal,
      closeImportModal,
      createWorkspace,
      switchWorkspace,
      updateWorkspaceInState,
      deactivateWorkspace,
      deleteWorkspace,
      fetchWorkspaces,
      searchQuery,
      searchResults,
      sourceCounts,
      selectedSources,
      addedToGraphPaperIds,
      isCmdPaletteOpen,
      openCmdPalette,
      closeCmdPalette,
      selectedPaper,
      openPaperModal,
      closePaperModal,
      systemConnected,
      selectedPapers,
      addSelectedPaper,
      removeSelectedPaper,
      togglePaperSelection,
      clearSelectedPapers,
      isPaperSelected,
      pendingCitationTarget,
      navigateToCitation,
      clearPendingCitationTarget,
      activeReaderPaper,
      setActiveReaderPaper,
      searchLoading,
      searchError,
      performSearch,
      litGraphData,
      litGraphTarget,
      workspaceMemories,
      fetchWorkspaceMemories,
      addWorkspaceMemory,
      deleteWorkspaceMemory,
      sidebarCollapsed,
      toggleSidebar,
      mobileSidebarOpen,
    ]
  );

  return (
    <AppContext.Provider value={contextValue}>
      {children}
    </AppContext.Provider>
  );
}

export function useApp() {
  const context = useContext(AppContext);
  if (!context) {
    throw new Error('useApp must be used within an AppProvider');
  }
  return context;
}
