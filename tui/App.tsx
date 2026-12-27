import React, { useState, useMemo, useCallback, useEffect, useRef } from 'react';
import os from 'node:os';
import path from 'node:path';
import { useKeyboard, useTerminalDimensions } from '@opentui/react';
import type { AgentInfo, AgentKey, ThreadItem, ViewMode } from './types.ts';
import {
  applyLimits,
  defaultAgentIndex,
  detectAgents,
  filterThreads,
  loadAllThreads,
  loadFallbackOrder,
  loadLimits,
  MIN_BODY_QUERY,
  runSync,
} from './data.ts';
import { loadBodies, querySearchDb, snippet } from './search.ts';
import { Header } from './components/Header.tsx';
import { ChatList } from './components/ChatList.tsx';
import { AgentPicker } from './components/AgentPicker.tsx';
import { Inspector } from './components/Inspector.tsx';

interface AppProps {
  currentCwd: string;
  initialQuery?: string;
  onLaunch: (thread: ThreadItem, agentKey: AgentKey) => void;
  onExit: () => void;
}

export function App({ currentCwd, initialQuery = '', onLaunch, onExit }: AppProps) {
  const [allThreads, setAllThreads] = useState<ThreadItem[]>(() => loadAllThreads());
  const detectedAgents = useMemo<AgentInfo[]>(() => detectAgents(), []);
  const fallbackOrder = useMemo<AgentKey[]>(() => loadFallbackOrder(), []);
  const [limits, setLimits] = useState(() => loadLimits());
  // Limits from a sync that lands while the picker is open wait until it closes,
  // so the highlighted row and 1-9 shortcuts never shift under the user.
  const [shownLimits, setShownLimits] = useState(limits);
  const agents = useMemo<AgentInfo[]>(
    () => applyLimits(detectedAgents, shownLimits, Date.now(), fallbackOrder),
    [detectedAgents, shownLimits, fallbackOrder]
  );

  // Counts
  const inFolderCount = useMemo(() => {
    return filterThreads(allThreads, '', false, currentCwd).length;
  }, [allThreads, currentCwd]);

  const globalCount = allThreads.length;

  const isHomeDir = useMemo(() => {
    if (!currentCwd || currentCwd === '~') return true;
    try {
      const home = os.homedir().toLowerCase();
      const norm = path.resolve(currentCwd).toLowerCase();
      return norm === home;
    } catch {
      return false;
    }
  }, [currentCwd]);

  const [scopeAll, setScopeAll] = useState<boolean>(inFolderCount === 0 || isHomeDir);
  const [searchQuery, setSearchQuery] = useState<string>(initialQuery);
  const [selectedIndex, setSelectedIndex] = useState<number>(0);
  const [view, setView] = useState<ViewMode>('list');
  useEffect(() => {
    if (view === 'list') setShownLimits(limits);
  }, [view, limits]);
  const [agentPickerIndex, setAgentPickerIndex] = useState<number>(0);
  const [pickerError, setPickerError] = useState<string>('');
  const [statusMessage, setStatusMessage] = useState<string>('');
  const [isSyncing, setIsSyncing] = useState<boolean>(false);
  const isSyncingRef = useRef<boolean>(false);

  const dimensions = useTerminalDimensions();
  const height = dimensions.height || 24;
  const width = dimensions.width || 80;
  const [inspectorOverride, setInspectorOverride] = useState<boolean | null>(null);
  const showInspector = inspectorOverride ?? width >= 110;
  const wideInspector = showInspector && width >= 110;
  const inspectorWidth = wideInspector ? Math.min(48, Math.max(32, Math.floor((width - 4) * 0.36))) : width - 4;

  // Message text index: prefers SQLite FTS5 search.db, falls back to search_cache.json.
  const [syncEpoch, setSyncEpoch] = useState<number>(0);
  const [bodies, setBodies] = useState<Map<string, string> | null>(null);
  const indexingRef = useRef<boolean>(false);
  const wantBodies = searchQuery.trim().length >= MIN_BODY_QUERY;
  const ftsMatches = useMemo(() => {
    if (!wantBodies) return null;
    return querySearchDb(searchQuery);
  }, [wantBodies, searchQuery, syncEpoch]);
  useEffect(() => {
    if (!wantBodies || ftsMatches !== null || bodies || indexingRef.current) return;
    indexingRef.current = true;
    // Yield one frame so the typed character renders before the synchronous index load.
    setTimeout(() => {
      setBodies(loadBodies());
      indexingRef.current = false;
    }, 0);
  }, [wantBodies, ftsMatches, bodies]);

  // Filtered list
  const filteredThreads = useMemo(() => {
    return filterThreads(allThreads, searchQuery, scopeAll, currentCwd, bodies, ftsMatches);
  }, [allThreads, searchQuery, scopeAll, currentCwd, bodies, ftsMatches]);

  const selectedThread: ThreadItem | null =
    filteredThreads.length > 0 && selectedIndex >= 0
      ? filteredThreads[Math.max(0, Math.min(selectedIndex, filteredThreads.length - 1))]
      : null;

  const selectedSnippet = useMemo(() => {
    if (!wantBodies || !selectedThread) return '';
    if (ftsMatches !== null) return ftsMatches.get(selectedThread.tid) ?? '';
    if (!bodies) return '';
    return snippet(bodies.get(selectedThread.tid) ?? '', searchQuery);
  }, [wantBodies, ftsMatches, bodies, selectedThread, searchQuery]);

  // Background sync
  const handleSync = useCallback(async () => {
    if (isSyncingRef.current) return;
    isSyncingRef.current = true;
    setIsSyncing(true);
    setStatusMessage('Syncing...');
    try {
      await runSync();
      const updated = loadAllThreads();
      setAllThreads(updated);
      setLimits(loadLimits());
      setBodies(null);
      setSyncEpoch((n) => n + 1);
      setStatusMessage('Synced');
    } catch {
      setStatusMessage('Sync failed');
    } finally {
      isSyncingRef.current = false;
      setIsSyncing(false);
      setTimeout(() => setStatusMessage(''), 2500);
    }
  }, []);

  // Auto-sync on startup
  useEffect(() => {
    handleSync();
  }, [handleSync]);

  const doLaunch = useCallback(
    (thread: ThreadItem, agentKey: AgentKey) => {
      onLaunch(thread, agentKey);
    },
    [onLaunch]
  );

  // Keyboard controls
  useKeyboard((key) => {
    if (key.ctrl && key.name === 'c') {
      onExit();
      return;
    }

    if (view === 'list') {
      if (key.name === 'escape') {
        if (searchQuery) {
          setSearchQuery('');
          setSelectedIndex(0);
        } else {
          onExit();
        }
        return;
      }

      if (key.name === 'up' || (key.ctrl && key.name === 'p')) {
        setSelectedIndex((i) => Math.max(0, i - 1));
        return;
      }

      if (key.name === 'down' || (key.ctrl && key.name === 'n')) {
        setSelectedIndex((i) => Math.max(0, Math.min(filteredThreads.length - 1, i + 1)));
        return;
      }

      if (key.name === 'pageup') {
        setSelectedIndex((i) => Math.max(0, i - 10));
        return;
      }

      if (key.name === 'pagedown') {
        setSelectedIndex((i) => Math.max(0, Math.min(filteredThreads.length - 1, i + 10)));
        return;
      }

      if (key.name === 'home') {
        setSelectedIndex(0);
        return;
      }

      if (key.name === 'end') {
        setSelectedIndex(Math.max(0, filteredThreads.length - 1));
        return;
      }

      if (key.name === 'tab') {
        setScopeAll((prev) => !prev);
        setSelectedIndex(0);
        return;
      }

      if (key.name === 'return') {
        if (selectedThread) {
          setAgentPickerIndex(defaultAgentIndex(agents, selectedThread.recentAgent));
          setPickerError('');
          setView('agent-picker');
        }
        return;
      }

      if (key.name === 'backspace') {
        setSearchQuery((q) => q.slice(0, -1));
        setSelectedIndex(0);
        return;
      }

      // Manual sync hotkey
      if (key.ctrl && key.name === 's') {
        handleSync();
        return;
      }

      // Toggle live inspector pane
      if (key.ctrl && key.name === 'o') {
        setInspectorOverride((prev) => !(prev ?? width >= 110));
        return;
      }

      // Printable characters
      if (key.sequence && key.sequence.length === 1 && !key.ctrl && !key.meta) {
        setSearchQuery((q) => q + key.sequence);
        setSelectedIndex(0);
        return;
      }
    } else if (view === 'agent-picker') {
      if (key.name === 'escape' || key.name === 'left' || key.name === 'backspace') {
        setView('list');
        setPickerError('');
        return;
      }

      if (key.name === 'up' || (key.ctrl && key.name === 'p')) {
        setAgentPickerIndex((i) => Math.max(0, i - 1));
        setPickerError('');
        return;
      }

      if (key.name === 'down' || (key.ctrl && key.name === 'n')) {
        setAgentPickerIndex((i) => Math.min(agents.length - 1, i + 1));
        setPickerError('');
        return;
      }

      // Quick pick numbers 1-9
      if (key.sequence && /^[1-9]$/.test(key.sequence)) {
        const num = parseInt(key.sequence, 10);
        if (num >= 1 && num <= agents.length) {
          const chosen = agents[num - 1];
          if (!chosen.installed) {
            setPickerError(`${chosen.name} is not installed`);
            return;
          }
          if (selectedThread) {
            doLaunch(selectedThread, chosen.key);
          }
        }
        return;
      }

      if (key.name === 'return') {
        const chosen = agents[agentPickerIndex];
        if (chosen && !chosen.installed) {
          setPickerError(`${chosen.name} is not installed`);
          return;
        }
        if (selectedThread && chosen) {
          doLaunch(selectedThread, chosen.key);
        }
        return;
      }
    }
  });

  const folderName = currentCwd.split(/[\\/]/).filter(Boolean).pop() || currentCwd;
  // Rows left after the border (2), padding (2) and the header (up to 8 lines).
  const compactInspectorRows = showInspector && !wideInspector ? 9 : 0;
  const maxVisibleChats = Math.max(4, height - 12 - compactInspectorRows);
  const listWidth = wideInspector ? Math.max(50, width - inspectorWidth - 2) : width;

  return (
    <box
      flexDirection="column"
      width="100%"
      height="100%"
      borderStyle="rounded"
      borderColor="#404040"
      padding={1}
    >
      {view === 'list' ? (
        <>
          <Header
            searchQuery={searchQuery}
            scopeAll={scopeAll}
            inFolderCount={inFolderCount}
            globalCount={globalCount}
            isSyncing={isSyncing}
            folderName={folderName}
            showInspector={showInspector}
            onToggleScope={() => {
              setScopeAll((prev) => !prev);
              setSelectedIndex(0);
            }}
            onTriggerSync={handleSync}
            onToggleInspector={() => setInspectorOverride((prev) => !(prev ?? width >= 110))}
          />
          <box flexDirection={wideInspector ? 'row' : 'column'} flexGrow={1} width="100%">
            <ChatList
              threads={filteredThreads}
              selectedIndex={selectedIndex}
              selectedSnippet={selectedSnippet}
              searchQuery={searchQuery}
              maxVisible={wantBodies ? maxVisibleChats - 1 : maxVisibleChats}
              scopeAll={scopeAll}
              termWidth={listWidth}
              onSelect={(idx) => setSelectedIndex(idx)}
              onChoose={(th) => {
                setAgentPickerIndex(defaultAgentIndex(agents, th.recentAgent));
                setPickerError('');
                setView('agent-picker');
              }}
            />
            {showInspector && (
              <Inspector
                thread={selectedThread}
                paneWidth={inspectorWidth}
                compact={!wideInspector}
              />
            )}
          </box>
        </>
      ) : (
        selectedThread && (
          <AgentPicker
            thread={selectedThread}
            agents={agents}
            selectedIndex={agentPickerIndex}
            errorMessage={pickerError}
            onSelect={(agentKey) => {
              const chosen = agents.find((a) => a.key === agentKey);
              if (chosen && !chosen.installed) {
                setPickerError(`${chosen.name} is not installed`);
                return;
              }
              doLaunch(selectedThread, agentKey);
            }}
          />
        )
      )}
    </box>
  );
}
