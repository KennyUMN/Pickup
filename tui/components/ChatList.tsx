import React from 'react';
import { TextAttributes } from '@opentui/core';
import { highlightParts } from '../search.ts';
import type { ThreadItem } from '../types.ts';

interface ChatListProps {
  threads: ThreadItem[];
  selectedIndex: number;
  /** Excerpt around the search match inside the selected chat, shown under its row. */
  selectedSnippet?: string;
  searchQuery?: string;
  maxVisible?: number;
  scopeAll: boolean;
  termWidth?: number;
  onSelect?: (index: number) => void;
  onChoose?: (thread: ThreadItem) => void;
}

export function ChatList({
  threads,
  selectedIndex,
  selectedSnippet = '',
  searchQuery = '',
  maxVisible = 15,
  scopeAll,
  termWidth = 80,
  onSelect,
  onChoose,
}: ChatListProps) {
  if (threads.length === 0) {
    return (
      <box flexDirection="column" padding={2} alignItems="center" justifyContent="center" flexGrow={1}>
        <text fg="#FFFFFF" attributes={TextAttributes.BOLD}>
          No conversations found
        </text>
        <text attributes={TextAttributes.DIM} fg="#737373" marginTop={1}>
          Press Tab to switch scope, or Backspace to clear search
        </text>
      </box>
    );
  }

  // Calculate scrolling window
  const safeSelected = Math.max(0, Math.min(selectedIndex, threads.length - 1));
  let startIdx = 0;
  if (threads.length > maxVisible) {
    const half = Math.floor(maxVisible / 2);
    if (safeSelected <= half) {
      startIdx = 0;
    } else if (safeSelected >= threads.length - half) {
      startIdx = threads.length - maxVisible;
    } else {
      startIdx = safeSelected - half;
    }
  }
  const visibleThreads = threads.slice(startIdx, startIdx + maxVisible);

  // Column calculations
  const maxLineW = Math.max(50, termWidth - 4);
  const agentColW = 10;
  const timeColW = 10;
  const folderColW = scopeAll ? 16 : 0;
  const titleColW = Math.max(20, maxLineW - 2 - agentColW - timeColW - folderColW);

  return (
    <box flexDirection="column" flexGrow={1}>
      {visibleThreads.map((thread, idx) => {
        const actualIndex = startIdx + idx;
        const isSelected = actualIndex === safeSelected;

        const prefix = isSelected ? '> ' : '  ';

        // Truncate title
        let title = thread.baseTitle;
        if (title.length > titleColW - 1) {
          title = title.slice(0, titleColW - 2) + '…';
        }
        const titleStr = title.padEnd(titleColW);

        const agentStr = thread.recentAgentName.padEnd(agentColW);
        const folderStr = scopeAll
          ? (thread.folderName.length > folderColW - 1
              ? thread.folderName.slice(0, folderColW - 2) + '…'
              : thread.folderName
            ).padEnd(folderColW)
          : '';
        const timeStr = thread.updatedAgo.padStart(timeColW);

        let line = `${prefix}${titleStr}${agentStr}${folderStr}${timeStr}`;
        if (line.length > maxLineW) {
          line = line.slice(0, maxLineW);
        }

        const excerpt = isSelected && selectedSnippet
          ? selectedSnippet.slice(0, Math.max(1, maxLineW - 6))
          : '';
        const snippetParts = excerpt ? highlightParts(excerpt, searchQuery) : [];

        return (
          <box
            key={thread.tid}
            width="100%"
            flexDirection="column"
            flexShrink={0}
            backgroundColor={isSelected ? '#262626' : undefined}
            onMouseDown={() => {
              if (onSelect) onSelect(actualIndex);
              if (onChoose) onChoose(thread);
            }}
          >
            <text
              attributes={isSelected ? TextAttributes.BOLD : TextAttributes.NONE}
              fg={isSelected ? '#FFFFFF' : '#A3A3A3'}
            >
              {line}
            </text>
            {excerpt && (
              <text attributes={TextAttributes.DIM} fg="#A3A3A3">
                {'    ↳ '}
                {snippetParts.map((part, pIdx) =>
                  part.match ? (
                    <span key={pIdx} fg="#FBBF24" attributes={TextAttributes.BOLD}>
                      {part.text}
                    </span>
                  ) : (
                    part.text
                  )
                )}
              </text>
            )}
          </box>
        );
      })}
    </box>
  );
}
