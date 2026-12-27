import React from 'react';
import os from 'node:os';
import { TextAttributes } from '@opentui/core';
import type { ThreadItem } from '../types.ts';

export interface InspectorSummary {
  cwdShort: string;
  participantsLine: string;
  turnsLine: string;
  mirrors: string[];
  firstPrompt: string;
  lastUser: string;
  lastReply: string;
}

function collapse(text: string, maxChars: number): string {
  const clean = text.replace(/\s+/g, ' ').trim();
  if (!clean) return '';
  if (clean.length <= maxChars) return clean;
  return clean.slice(0, Math.max(1, maxChars - 1)) + '…';
}

function shortenHome(cwd: string): string {
  try {
    const home = os.homedir();
    if (home && cwd.startsWith(home)) {
      return '~' + cwd.slice(home.length);
    }
  } catch {
    // ignore
  }
  return cwd;
}

export function buildInspectorSummary(thread: ThreadItem, maxLineChars = 60): InspectorSummary {
  const participants = thread.participants.length > 0 ? thread.participants.join(' + ') : thread.recentAgentName;
  const turnsLine = `${thread.turnCount} turns (${thread.userTurns} user · ${thread.assistantTurns} assistant)`;

  const mirrors = Object.values(thread.copies || {}).map((cp) => {
    const kind = cp.owned ? 'mirror' : 'original';
    const lag = cp.behind ? ' · behind' : '';
    return `${cp.agentName} (${kind}${lag})`;
  });

  const clipLen = Math.max(24, maxLineChars * 2);
  const firstPrompt = collapse(thread.firstUserPrompt, clipLen);
  const lastUserRaw = collapse(thread.lastUserPrompt, clipLen);
  const lastUser = lastUserRaw && lastUserRaw !== firstPrompt ? lastUserRaw : '';
  const lastReply = collapse(thread.lastAssistantReply, clipLen);

  return {
    cwdShort: collapse(shortenHome(thread.cwd), Math.max(20, maxLineChars)),
    participantsLine: collapse(participants, Math.max(20, maxLineChars)),
    turnsLine,
    mirrors,
    firstPrompt,
    lastUser,
    lastReply,
  };
}

interface InspectorProps {
  thread: ThreadItem | null;
  paneWidth: number;
  compact?: boolean;
}

export function Inspector({ thread, paneWidth, compact = false }: InspectorProps) {
  const innerW = Math.max(24, paneWidth - 4);

  if (!thread) {
    return (
      <box
        flexDirection="column"
        width={compact ? '100%' : paneWidth}
        borderStyle="single"
        borderColor="#333333"
        paddingLeft={1}
        paddingRight={1}
        flexShrink={0}
      >
        <text attributes={TextAttributes.DIM} fg="#737373">
          No thread selected
        </text>
      </box>
    );
  }

  const info = buildInspectorSummary(thread, innerW);
  const mirrorsText = info.mirrors.length > 0 ? info.mirrors.join(', ') : 'none';

  return (
    <box
      flexDirection="column"
      width={compact ? '100%' : paneWidth}
      borderStyle="single"
      borderColor="#333333"
      paddingLeft={1}
      paddingRight={1}
      marginLeft={compact ? 0 : 1}
      marginTop={compact ? 1 : 0}
      flexShrink={0}
    >
      <text attributes={TextAttributes.BOLD} fg="#FFFFFF">
        {collapse(thread.baseTitle, innerW)}
      </text>
      <text attributes={TextAttributes.DIM} fg="#737373">
        {info.cwdShort}
      </text>
      <text fg="#D4D4D4">
        {`Agents: ${info.participantsLine}`}
      </text>
      <text attributes={TextAttributes.DIM} fg="#A3A3A3">
        {`${info.turnsLine} · ${thread.updatedAgo}`}
      </text>
      <text attributes={TextAttributes.DIM} fg="#A3A3A3">
        {collapse(`Mirrors: ${mirrorsText}`, innerW)}
      </text>
      {info.firstPrompt && (
        <text fg="#E5E5E5" marginTop={compact ? 0 : 1}>
          {collapse(`Prompt: ${info.firstPrompt}`, compact ? innerW : innerW * 2)}
        </text>
      )}
      {!compact && info.lastUser && (
        <text fg="#D4D4D4" marginTop={1}>
          {collapse(`Last user: ${info.lastUser}`, innerW * 2)}
        </text>
      )}
      {info.lastReply && (
        <text attributes={TextAttributes.DIM} fg="#A3A3A3" marginTop={compact ? 0 : 1}>
          {collapse(`Last reply: ${info.lastReply}`, compact ? innerW : innerW * 2)}
        </text>
      )}
    </box>
  );
}
