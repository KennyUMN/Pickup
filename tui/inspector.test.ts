import { describe, expect, test } from 'bun:test';
import { buildInspectorSummary } from './components/Inspector.tsx';
import type { ThreadItem } from './types.ts';

function makeThread(overrides: Partial<ThreadItem> = {}): ThreadItem {
  return {
    tid: 't1',
    title: 'Fix login (Claude+Codex)',
    baseTitle: 'Fix login',
    tag: 'Claude+Codex',
    recentAgent: 'cc',
    recentAgentName: 'Claude',
    recentAgentColor: '#F59E0B',
    cwd: '/tmp/project',
    folderName: 'project',
    updated: 1_800_000_000_000,
    updatedAgo: '5m ago',
    turnCount: 6,
    userTurns: 3,
    assistantTurns: 3,
    firstUserPrompt: 'Fix the flaky OAuth login callback',
    lastUserPrompt: 'Can you also add a regression test?',
    lastAssistantReply: 'Added test_oauth_callback and verified it passes.',
    copies: {
      cc: {
        tool: 'cc',
        agentName: 'Claude',
        sid: 's1',
        owned: false,
        upto: 6,
        behind: false,
        resumeCmd: 'claude --resume s1',
      },
      codex: {
        tool: 'codex',
        agentName: 'Codex',
        sid: 's2',
        owned: true,
        upto: 4,
        behind: true,
        resumeCmd: 'codex resume s2',
      },
    },
    participants: ['Claude', 'Codex'],
    ...overrides,
  };
}

describe('buildInspectorSummary', () => {
  test('formats participants, turn counts, mirror lag, and distinct prompts', () => {
    const summary = buildInspectorSummary(makeThread(), 60);
    expect(summary.participantsLine).toBe('Claude + Codex');
    expect(summary.turnsLine).toBe('6 turns (3 user · 3 assistant)');
    expect(summary.mirrors).toEqual(['Claude (original)', 'Codex (mirror · behind)']);
    expect(summary.firstPrompt).toBe('Fix the flaky OAuth login callback');
    expect(summary.lastUser).toBe('Can you also add a regression test?');
    expect(summary.lastReply).toBe('Added test_oauth_callback and verified it passes.');
  });

  test('omits duplicate lastUser when thread has a single user prompt', () => {
    const summary = buildInspectorSummary(
      makeThread({
        firstUserPrompt: 'Only prompt',
        lastUserPrompt: 'Only prompt',
      }),
      60
    );
    expect(summary.firstPrompt).toBe('Only prompt');
    expect(summary.lastUser).toBe('');
  });

  test('collapses whitespace and truncates long snippets', () => {
    const summary = buildInspectorSummary(
      makeThread({
        lastAssistantReply: 'line one\n\n   line two   ' + 'x'.repeat(200),
      }),
      20
    );
    expect(summary.lastReply.includes('\n')).toBe(false);
    expect(summary.lastReply.endsWith('…')).toBe(true);
    expect(summary.lastReply.length).toBeLessThanOrEqual(40);
  });
});
