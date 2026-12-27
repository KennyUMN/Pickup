import { describe, expect, test } from 'bun:test';
import { applyLimits, defaultAgentIndex } from './data.ts';
import type { AgentInfo, AgentKey } from './types.ts';

const NOW = 1_800_000_000_000;
const HOUR = 3_600_000;

function agent(key: AgentKey, installed: boolean): AgentInfo {
  return {
    key, name: key, shortName: key, cliName: key, installed, writable: true, copyable: true,
    color: '', badgeBg: '', shortcut: '', description: '',
  };
}

const agents = [agent('cc', true), agent('codex', true), agent('agy', true), agent('pi', false)];

describe('applyLimits', () => {
  test('sorts capped agents after free installed ones and renumbers shortcuts', () => {
    const out = applyLimits(agents, { cc: { hit: NOW - 1000, resets: NOW + HOUR, ok: 0 } }, NOW);
    expect(out.map((a) => a.key)).toEqual(['codex', 'agy', 'cc', 'pi']);
    expect(out.map((a) => a.shortcut)).toEqual(['1', '2', '3', '4']);
    expect(out[2].limitedUntil).toBe(NOW + HOUR);
  });

  test('ignores expired limits and limits followed by a reply', () => {
    const out = applyLimits(agents, {
      cc: { hit: NOW - 2 * HOUR, resets: NOW - 1, ok: 0 },
      codex: { hit: NOW - 1000, resets: NOW + HOUR, ok: NOW - 500 },
    }, NOW);
    expect(out.every((a) => a.limitedUntil === undefined)).toBe(true);
  });

  test('does not mutate the detected agents', () => {
    applyLimits(agents, { cc: { hit: NOW - 1000, resets: NOW + HOUR, ok: 0 } }, NOW);
    expect(agents[0].shortcut).toBe('');
    expect(agents[0].limitedUntil).toBeUndefined();
  });

  test('orders agents within each tier by fallbackOrder', () => {
    const out = applyLimits(
      agents,
      { agy: { hit: NOW - 1000, resets: NOW + HOUR, ok: 0 } },
      NOW,
      ['agy', 'codex', 'cc']
    );
    // agy is capped so it still drops below free installed agents; free agents follow fallbackOrder
    expect(out.map((a) => a.key)).toEqual(['codex', 'cc', 'agy', 'pi']);
    expect(out.map((a) => a.shortcut)).toEqual(['1', '2', '3', '4']);
  });
});

describe('defaultAgentIndex', () => {
  const out = applyLimits(agents, { cc: { hit: NOW - 1000, resets: NOW + HOUR, ok: 0 } }, NOW);

  test('skips a capped recent agent for the first free one', () => {
    expect(out[defaultAgentIndex(out, 'cc')].key).toBe('codex');
  });

  test('keeps a free recent agent', () => {
    expect(out[defaultAgentIndex(out, 'agy')].key).toBe('agy');
  });
});
