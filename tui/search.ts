import { Database } from 'bun:sqlite';
import fs from 'node:fs';
import path from 'node:path';
import { HOP_DIR, THREADS_DIR } from './data.ts';

/**
 * Message text of every thread, for searching inside conversations. Prefers the SQLite FTS5
 * archive at search.db maintained by `hop sync`; falls back to search_cache.json when absent.
 */
export const SEARCH_DB_FILE = path.join(HOP_DIR, 'search.db');
export const SEARCH_CACHE_FILE = path.join(HOP_DIR, 'search_cache.json');
const SEARCH_DB_VERSION = 5;
const SEARCH_CACHE_VERSION = 1;
const SNIPPET_RADIUS = 40;
const WORD_RE = /^[A-Za-z0-9_]+$/;

function buildFtsQuery(rawQuery: string): string | null {
  const tokens = rawQuery
    .trim()
    .split(/\s+/)
    .map((chunk) => chunk.replace(/^"+|"+$/g, '').trim())
    .filter(Boolean);
  if (tokens.length === 0) return null;
  const parts = tokens.map((tok, i) => {
    const escaped = tok.replace(/"/g, '""');
    if (i === tokens.length - 1 && tok.length >= 2 && WORD_RE.test(tok)) {
      return `"${escaped}"*`;
    }
    return `"${escaped}"`;
  });
  return `{base_title cwd msg_text} : ${parts.join(' ')}`;
}

function escapeLike(text: string): string {
  return text.replace(/\\/g, '\\\\').replace(/%/g, '\\%').replace(/_/g, '\\_');
}

function containsAnyToken(text: string, tokens: string[]): boolean {
  if (!text) return false;
  const lower = text.toLowerCase();
  return tokens.some((tok) => lower.includes(tok));
}

/**
 * Query the SQLite FTS5 archive (`tid -> excerpt`). Returns null when the DB does not exist,
 * uses another schema version, or cannot be read, so the caller can fall back to `loadBodies`.
 */
export function querySearchDb(query: string, dbFile = SEARCH_DB_FILE): Map<string, string> | null {
  if (!fs.existsSync(dbFile)) return null;
  const trimmed = query.trim();
  if (!trimmed) return new Map();
  const ftsQuery = buildFtsQuery(trimmed);
  if (!ftsQuery) return new Map();

  let db: Database | null = null;
  try {
    db = new Database(dbFile, { readonly: true });
    const ver = db.query('PRAGMA user_version').get() as { user_version?: number } | null;
    if (ver?.user_version !== SEARCH_DB_VERSION) return null;

    const tokens = trimmed
      .toLowerCase()
      .split(/\s+/)
      .map((t) => t.replace(/^"+|"+$/g, ''))
      .filter(Boolean);

    const rows = db
      .query(
        `SELECT t.tid, t.msg_text,
                snippet(threads_fts, 2, '', '', '…', 18) AS msg_snip
         FROM threads_fts
         JOIN threads t ON t.id = threads_fts.rowid
         WHERE threads_fts MATCH ?
         ORDER BY bm25(threads_fts, 10.0, 2.0, 1.0, 0.5) ASC, t.updated DESC`
      )
      .all(ftsQuery) as { tid: string; msg_text: string; msg_snip: string }[];

    const matches = new Map<string, string>();
    for (const row of rows) {
      const snip = containsAnyToken(row.msg_text, tokens) ? (row.msg_snip || '') : '';
      matches.set(row.tid, snip);
    }
    if (matches.size > 0) {
      removeLegacyCache(dbFile);
      return matches;
    }

    const needle = trimmed.toLowerCase().replace(/\s+/g, ' ');
    const pat = `%${escapeLike(needle)}%`;
    const fallbackRows = db
      .query(
        `SELECT tid, msg_text
         FROM threads
         WHERE LOWER(base_title) LIKE ? ESCAPE '\\'
            OR LOWER(cwd) LIKE ? ESCAPE '\\'
            OR LOWER(msg_text) LIKE ? ESCAPE '\\'
         ORDER BY updated DESC`
      )
      .all(pat, pat, pat) as { tid: string; msg_text: string }[];

    for (const row of fallbackRows) {
      matches.set(row.tid, snippet((row.msg_text || '').toLowerCase(), needle));
    }
    removeLegacyCache(dbFile);
    return matches;
  } catch {
    return null;
  } finally {
    try {
      db?.close();
    } catch {
      // Ignore close errors.
    }
  }
}

function removeLegacyCache(dbFile: string): void {
  const legacy = path.join(path.dirname(dbFile), 'search_cache.json');
  try {
    if (fs.existsSync(legacy)) fs.unlinkSync(legacy);
  } catch {
    // Best-effort cleanup only.
  }
}

export interface HighlightPart {
  text: string;
  match: boolean;
}

/** Split `text` into matched and unmatched segments for case-insensitive query highlighting. */
export function highlightParts(text: string, query: string): HighlightPart[] {
  if (!text) return [];
  const rawTokens = query
    .trim()
    .split(/\s+/)
    .map((t) => t.replace(/^"+|"+$/g, '').trim())
    .filter(Boolean);
  if (rawTokens.length === 0) return [{ text, match: false }];

  const unique = Array.from(new Set(rawTokens)).sort((a, b) => b.length - a.length);
  const escaped = unique.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  const re = new RegExp(`(${escaped.join('|')})`, 'gi');

  const parts: HighlightPart[] = [];
  let last = 0;
  for (const m of text.matchAll(re)) {
    const idx = m.index ?? 0;
    if (idx > last) parts.push({ text: text.slice(last, idx), match: false });
    parts.push({ text: m[0], match: true });
    last = idx + m[0].length;
  }
  if (last < text.length) parts.push({ text: text.slice(last), match: false });
  return parts.length > 0 ? parts : [{ text, match: false }];
}

interface SearchCache {
  version: number;
  entries: Record<string, { mtime: number; tid: string; text: string }>;
}

export function bodyText(data: any): string {
  const elements: any[] = Array.isArray(data?.elements) ? data.elements : [];
  return elements
    .filter((el) => el && (el.role === 'user' || el.role === 'assistant') && typeof el.text === 'string')
    .map((el) => el.text)
    .join(' ')
    .replace(/\s+/g, ' ')
    .toLowerCase();
}

function readCache(cacheFile: string): SearchCache {
  try {
    const parsed = JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
    if (parsed?.version === SEARCH_CACHE_VERSION && parsed.entries && typeof parsed.entries === 'object') {
      return parsed;
    }
  } catch {
    // A missing or corrupt cache is rebuilt from the thread files.
  }
  return { version: SEARCH_CACHE_VERSION, entries: {} };
}

/** tid -> searchable message text for every thread file in `threadsDir`. */
export function loadBodies(threadsDir = THREADS_DIR, cacheFile = SEARCH_CACHE_FILE): Map<string, string> {
  const bodies = new Map<string, string>();
  if (!fs.existsSync(threadsDir)) return bodies;

  const old = readCache(cacheFile);
  const fresh: SearchCache = { version: SEARCH_CACHE_VERSION, entries: {} };
  let dirty = false;

  for (const file of fs.readdirSync(threadsDir).filter((f) => f.endsWith('.json'))) {
    try {
      const fullPath = path.join(threadsDir, file);
      const mtime = fs.statSync(fullPath).mtimeMs;
      let entry = old.entries[file];
      if (!entry || entry.mtime !== mtime) {
        const data = JSON.parse(fs.readFileSync(fullPath, 'utf8'));
        entry = { mtime, tid: data.tid || path.basename(file, '.json'), text: bodyText(data) };
        dirty = true;
      }
      fresh.entries[file] = entry;
      bodies.set(entry.tid, entry.text);
    } catch {
      // Unreadable thread files are skipped, as in loadAllThreads.
    }
  }

  if (dirty || Object.keys(old.entries).length !== Object.keys(fresh.entries).length) {
    try {
      fs.writeFileSync(cacheFile, JSON.stringify(fresh), 'utf8');
    } catch {
      // The index still works for this session without the cache file.
    }
  }
  return bodies;
}

/** A short excerpt of `text` around the first match of `query`, or '' when there is none. */
export function snippet(text: string, query: string): string {
  const q = query.trim().toLowerCase().replace(/\s+/g, ' ');
  const idx = q ? text.indexOf(q) : -1;
  if (idx < 0) return '';
  const start = Math.max(0, idx - SNIPPET_RADIUS);
  const end = Math.min(text.length, idx + q.length + SNIPPET_RADIUS);
  return `${start > 0 ? '…' : ''}${text.slice(start, end).trim()}${end < text.length ? '…' : ''}`;
}
