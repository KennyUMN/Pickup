import { Database } from 'bun:sqlite';
import { afterEach, beforeEach, describe, expect, test } from 'bun:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { filterThreads } from './data.ts';
import { bodyText, highlightParts, loadBodies, querySearchDb, snippet } from './search.ts';
import type { ThreadItem } from './types.ts';

let dir = '';
let threadsDir = '';
let cacheFile = '';

function writeThread(tid: string, elements: { role: string; text: string }[], mtime?: Date) {
  const file = path.join(threadsDir, `${tid}.json`);
  fs.writeFileSync(file, JSON.stringify({ tid, elements }));
  if (mtime) fs.utimesSync(file, mtime, mtime);
}

function item(tid: string, title: string): ThreadItem {
  return {
    tid, title, baseTitle: title, tag: '', recentAgent: 'cc', recentAgentName: 'Claude', recentAgentColor: '',
    cwd: '/work', folderName: 'work', updated: 0, updatedAgo: '', turnCount: 0, userTurns: 0,
    assistantTurns: 0, firstUserPrompt: '', lastUserPrompt: '', lastAssistantReply: '', copies: {}, participants: [],
  };
}

beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hop-search-'));
  threadsDir = path.join(dir, 'threads');
  cacheFile = path.join(dir, 'search_cache.json');
  fs.mkdirSync(threadsDir);
});

afterEach(() => fs.rmSync(dir, { recursive: true, force: true }));

describe('bodyText', () => {
  test('keeps user and assistant text, drops tool output, folds case and whitespace', () => {
    const text = bodyText({
      elements: [
        { role: 'user', text: 'Why is the\nWebhook failing?' },
        { role: 'tool', text: '▸ run_command: curl secret-output' },
        { role: 'assistant', text: 'The  TLS cert expired.' },
      ],
    });
    expect(text).toBe('why is the webhook failing? the tls cert expired.');
  });
});

describe('loadBodies', () => {
  test('indexes every thread and refreshes only changed files', () => {
    writeThread('a', [{ role: 'user', text: 'alpha topic' }], new Date(1_000_000));
    writeThread('b', [{ role: 'user', text: 'beta topic' }], new Date(1_000_000));
    expect(loadBodies(threadsDir, cacheFile).get('a')).toBe('alpha topic');

    writeThread('a', [{ role: 'user', text: 'alpha changed' }], new Date(2_000_000));
    const bodies = loadBodies(threadsDir, cacheFile);
    expect(bodies.get('a')).toBe('alpha changed');
    expect(bodies.get('b')).toBe('beta topic');
  });

  test('serves unchanged threads from the cache and forgets deleted ones', () => {
    writeThread('a', [{ role: 'user', text: 'alpha topic' }], new Date(1_000_000));
    writeThread('b', [{ role: 'user', text: 'beta topic' }], new Date(1_000_000));
    loadBodies(threadsDir, cacheFile);

    const cache = JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
    cache.entries['a.json'].text = 'from cache';
    fs.writeFileSync(cacheFile, JSON.stringify(cache));
    fs.rmSync(path.join(threadsDir, 'b.json'));

    const bodies = loadBodies(threadsDir, cacheFile);
    expect(bodies.get('a')).toBe('from cache');
    expect(bodies.has('b')).toBe(false);
    expect(Object.keys(JSON.parse(fs.readFileSync(cacheFile, 'utf8')).entries)).toEqual(['a.json']);
  });

  test('rebuilds from the thread files when the cache is corrupt', () => {
    writeThread('a', [{ role: 'user', text: 'alpha topic' }]);
    fs.writeFileSync(cacheFile, '{not json');
    expect(loadBodies(threadsDir, cacheFile).get('a')).toBe('alpha topic');
  });
});

describe('filterThreads with message text', () => {
  const threads = [item('t1', 'Fix login'), item('t2', 'Deploy webhook'), item('t3', 'Refactor auth')];
  const bodies = new Map([
    ['t1', 'the webhook secret was wrong'],
    ['t2', 'deploy it'],
    ['t3', 'nothing relevant'],
  ]);

  test('title matches come before matches inside messages', () => {
    const found = filterThreads(threads, 'webhook', true, '/work', bodies).map((t) => t.tid);
    expect(found).toEqual(['t2', 't1']);
  });

  test('short queries do not search message text', () => {
    expect(filterThreads(threads, 'it', true, '/work', bodies).map((t) => t.tid)).toEqual([]);
  });

  test('queries with extra spaces still match collapsed message text', () => {
    expect(filterThreads(threads, 'secret   was', true, '/work', bodies).map((t) => t.tid)).toEqual(['t1']);
  });

  test('without an index only titles and prompts are searched', () => {
    expect(filterThreads(threads, 'secret', true, '/work').map((t) => t.tid)).toEqual([]);
  });
});

describe('snippet', () => {
  test('shows context around the first match', () => {
    const text = 'a'.repeat(100) + ' the webhook secret was wrong ' + 'b'.repeat(100);
    const s = snippet(text, 'Webhook');
    expect(s.startsWith('…')).toBe(true);
    expect(s.endsWith('…')).toBe(true);
    expect(s).toContain('the webhook secret');
  });

  test('is empty when nothing matches', () => {
    expect(snippet('some text', 'absent')).toBe('');
  });
});

function buildTestSearchDb(dbFile: string, rows: { tid: string; title: string; cwd: string; updated: number; msg: string; tool?: string }[]) {
  const db = new Database(dbFile);
  try {
    db.exec(`
      PRAGMA journal_mode = DELETE;
      CREATE TABLE threads (
        id INTEGER PRIMARY KEY,
        tid TEXT NOT NULL UNIQUE,
        mtime_ns INTEGER NOT NULL,
        base_title TEXT NOT NULL,
        title TEXT NOT NULL,
        cwd TEXT NOT NULL,
        updated INTEGER NOT NULL,
        authors TEXT NOT NULL,
        turn_count INTEGER NOT NULL,
        msg_text TEXT NOT NULL,
        tool_text TEXT NOT NULL
      );
      CREATE VIRTUAL TABLE threads_fts USING fts5(
        base_title,
        cwd,
        msg_text,
        tool_text,
        content='threads',
        content_rowid='id',
        tokenize='unicode61'
      );
      CREATE TRIGGER threads_ai AFTER INSERT ON threads BEGIN
        INSERT INTO threads_fts(rowid, base_title, cwd, msg_text, tool_text)
        VALUES (new.id, new.base_title, new.cwd, new.msg_text, new.tool_text);
      END;
      PRAGMA user_version = 2;
    `);
    const insT = db.query(
      'INSERT INTO threads (tid, mtime_ns, base_title, title, cwd, updated, authors, turn_count, msg_text, tool_text) VALUES (?, 0, ?, ?, ?, ?, ?, 1, ?, ?)'
    );
    for (const r of rows) {
      insT.run(r.tid, r.title, r.title, r.cwd, r.updated, 'cc', r.msg, r.tool ?? '');
    }
  } finally {
    db.close();
  }
}

describe('querySearchDb', () => {
  test('returns null when db is missing or corrupt and keeps legacy cache', () => {
    const dbFile = path.join(dir, 'search.db');
    const legacy = path.join(dir, 'search_cache.json');
    fs.writeFileSync(legacy, '{}');
    expect(querySearchDb('webhook', dbFile)).toBeNull();
    expect(fs.existsSync(legacy)).toBe(true);
    fs.writeFileSync(dbFile, 'not a database');
    expect(querySearchDb('webhook', dbFile)).toBeNull();
    expect(fs.existsSync(legacy)).toBe(true);
  });

  test('removes legacy search_cache.json after querying a valid v2 search.db', () => {
    const dbFile = path.join(dir, 'search.db');
    const legacy = path.join(dir, 'search_cache.json');
    fs.writeFileSync(legacy, '{}');
    buildTestSearchDb(dbFile, [
      { tid: 't1', title: 'Fix login', cwd: '/work', updated: 2000, msg: 'the webhook secret' },
    ]);
    expect(querySearchDb('webhook', dbFile)?.has('t1')).toBe(true);
    expect(fs.existsSync(legacy)).toBe(false);
  });

  test('supports prefix match, punctuation safety, tool exclusion, and LIKE fallback', () => {
    const dbFile = path.join(dir, 'search.db');
    buildTestSearchDb(dbFile, [
      { tid: 't1', title: 'Fix login', cwd: '/work', updated: 2000, msg: 'the webhook secret in src/cli.py failed', tool: 'pytest secret_tool_only' },
      { tid: 't2', title: 'Deploy', cwd: '/work', updated: 1000, msg: 'foo-bar check done' },
    ]);

    const prefix = querySearchDb('webh', dbFile);
    expect(prefix?.has('t1')).toBe(true);
    expect(prefix?.get('t1')).toContain('webhook');

    expect(querySearchDb('secret_tool_only', dbFile)?.size).toBe(0);
    expect(querySearchDb('src/cli.py', dbFile)?.has('t1')).toBe(true);
    expect(querySearchDb('foo-bar', dbFile)?.has('t2')).toBe(true);
    expect(querySearchDb('"unclosed', dbFile)).not.toBeNull();

    // Mid-word substring falls back to LIKE.
    const sub = querySearchDb('hook', dbFile);
    expect(sub?.has('t1')).toBe(true);

    // DELETE journal mode allows readonly opens cleanly without sidecar files.
    expect(fs.existsSync(dbFile + '-wal')).toBe(false);
    expect(fs.existsSync(dbFile + '-shm')).toBe(false);
  });

  test('filterThreads prefers ftsMatches over bodies', () => {
    const threads = [item('t1', 'Fix login'), item('t2', 'Deploy webhook')];
    const fts = new Map([['t1', 'webhook snippet']]);
    const found = filterThreads(threads, 'webhook', true, '/work', null, fts).map((t) => t.tid);
    expect(found).toEqual(['t1', 't2'].reverse());
  });
});

describe('highlightParts', () => {
  test('highlights multiple tokens case-insensitively and handles regex metacharacters', () => {
    const parts = highlightParts('Check C++ code in src/cli.py for c++', 'c++ src/cli.py');
    expect(parts.filter((p) => p.match).map((p) => p.text)).toEqual(['C++', 'src/cli.py', 'c++']);
    expect(parts.map((p) => p.text).join('')).toBe('Check C++ code in src/cli.py for c++');
  });

  test('returns unmatched text when query is empty or absent', () => {
    expect(highlightParts('hello world', '')).toEqual([{ text: 'hello world', match: false }]);
    expect(highlightParts('hello world', 'missing')).toEqual([{ text: 'hello world', match: false }]);
  });
});
