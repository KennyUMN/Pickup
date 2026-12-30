"""SQLite FTS5 search index over Pickup's normalized threads in ~/.hop/threads/."""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from typing import Any

from .agents import NAMES, resolve
from .core import HOP_DIR, THREAD_DIR, ago, clip, iso_ms, now_ms, read_json, same_path
from .file_calls import absolute, extract_files

SEARCH_DB_PATH = os.path.join(HOP_DIR, 'search.db')
SCHEMA_VERSION = 5  # tui/search.ts must accept the same version

_WORD_RE = re.compile(r'^[A-Za-z0-9_]+$')
_WS_RE = re.compile(r'\s+')
_SINCE_REL_RE = re.compile(r'^(\d+)\s*([mhdw])$', re.I)
_SINCE_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_SINCE_ISO_RE = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]')
_SINCE_UNITS = {'m': 60_000, 'h': 3_600_000, 'd': 86_400_000, 'w': 604_800_000}
_SNIPPET_RADIUS = 60

_SCHEMA_SQL = """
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
CREATE INDEX idx_threads_updated ON threads(updated DESC);
CREATE TABLE thread_files (
    thread_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    reads INTEGER NOT NULL,
    edits INTEGER NOT NULL,
    last_ts INTEGER NOT NULL,
    edited_ts INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    PRIMARY KEY (thread_id, path)
) WITHOUT ROWID;
CREATE TRIGGER thread_files_ad AFTER DELETE ON threads BEGIN
    DELETE FROM thread_files WHERE thread_id = old.id;
END;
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
CREATE TRIGGER threads_ad AFTER DELETE ON threads BEGIN
    INSERT INTO threads_fts(threads_fts, rowid, base_title, cwd, msg_text, tool_text)
    VALUES ('delete', old.id, old.base_title, old.cwd, old.msg_text, old.tool_text);
END;
CREATE TRIGGER threads_au AFTER UPDATE ON threads BEGIN
    INSERT INTO threads_fts(threads_fts, rowid, base_title, cwd, msg_text, tool_text)
    VALUES ('delete', old.id, old.base_title, old.cwd, old.msg_text, old.tool_text);
    INSERT INTO threads_fts(rowid, base_title, cwd, msg_text, tool_text)
    VALUES (new.id, new.base_title, new.cwd, new.msg_text, new.tool_text);
END;
"""


def _remove_db_files(db_path: str) -> None:
    for suffix in ('', '-wal', '-shm'):
        target = db_path + suffix
        try:
            if os.path.exists(target):
                os.remove(target)
        except OSError:
            pass


def _init_connection(db_path: str, *, allow_recreate: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=DELETE')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA busy_timeout=5000')
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version != SCHEMA_VERSION:
        has_tables = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
        if has_tables and allow_recreate:
            conn.close()
            _remove_db_files(db_path)
            return _init_connection(db_path, allow_recreate=False)
        conn.executescript(_SCHEMA_SQL)
        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        conn.commit()
    return conn


def _is_corruption_error(err: BaseException) -> bool:
    msg = str(err).lower()
    return any(tok in msg for tok in ('not a database', 'malformed', 'corrupt', 'file is encrypted'))


def _connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = None
    try:
        conn = _init_connection(db_path)
        return conn
    except sqlite3.DatabaseError as e:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if not _is_corruption_error(e):
            raise
        _remove_db_files(db_path)
        return _init_connection(db_path, allow_recreate=False)


def _collapse(parts: list[str]) -> str:
    if not parts:
        return ''
    return _WS_RE.sub(' ', ' '.join(parts)).strip()


def _authors_of(th: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for e in th.get('elements') or []:
        if not isinstance(e, dict):
            continue
        author = e.get('author')
        if author and author not in seen:
            seen.append(str(author))
    if not seen:
        origin = str(th.get('origin') or '')
        if ':' in origin:
            tool = origin.split(':', 1)[0]
            if tool:
                seen.append(tool)
    return seen


def _title_of(base_title: str, authors: list[str]) -> str:
    if not authors:
        return base_title
    tag = '+'.join(NAMES.get(a, a) for a in authors)
    return f'{base_title} ({tag})'


def extract_row(th: dict[str, Any], mtime_ns: int) -> tuple[Any, ...]:
    """Flatten one thread JSON dict into the column tuple stored in `threads`."""
    tid = str(th['tid'])
    base_title = str(th.get('base_title') or 'Untitled')
    cwd = str(th.get('cwd') or '')
    updated = int(th.get('updated') or 0)
    elements = [e for e in (th.get('elements') or []) if isinstance(e, dict)]
    authors = _authors_of(th)
    title = _title_of(base_title, authors)

    msg_parts: list[str] = []
    tool_parts: list[str] = []
    for e in elements:
        text = e.get('text')
        if not isinstance(text, str) or not text:
            continue
        role = e.get('role')
        if role in ('user', 'assistant'):
            msg_parts.append(text)
        elif role == 'tool':
            # Skip raw tool output dumps (⎿ ...) so the index stays compact and focused on invocations.
            if text.lstrip().startswith('⎿'):
                continue
            tool_parts.append(text)

    return (
        tid,
        int(mtime_ns),
        base_title,
        title,
        cwd,
        updated,
        ','.join(authors),
        len(elements),
        _collapse(msg_parts),
        _collapse(tool_parts),
    )


def _scan_thread_files(thread_dir: str) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    if not os.path.isdir(thread_dir):
        return out
    try:
        with os.scandir(thread_dir) as it:
            for entry in it:
                if not entry.name.endswith('.json') or not entry.is_file():
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                tid = entry.name[:-5]
                out[tid] = (entry.path, st.st_mtime_ns)
    except OSError:
        return out
    return out


def sync_index(
    db_path: str | None = None,
    thread_dir: str | None = None,
    updated_threads: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, int]:
    """Incrementally sync `db_path` against `*.json` files in `thread_dir`."""
    db_path = db_path or SEARCH_DB_PATH
    thread_dir = thread_dir or THREAD_DIR
    disk = _scan_thread_files(thread_dir)

    conn = _connect(db_path)
    try:
        existing = {
            row['tid']: row['mtime_ns']
            for row in conn.execute('SELECT tid, mtime_ns FROM threads').fetchall()
        }
        removed = [tid for tid in existing if tid not in disk]
        changed = [
            tid for tid, (_, mtime_ns) in disk.items()
            if existing.get(tid) != mtime_ns
        ]

        upserted = 0
        with conn:
            for tid in removed:
                conn.execute('DELETE FROM threads WHERE tid = ?', (tid,))

            for tid in changed:
                path, mtime_ns = disk[tid]
                th = (updated_threads or {}).get(tid)
                if not isinstance(th, dict) or 'tid' not in th:
                    th = read_json(path, None)
                if not isinstance(th, dict) or 'tid' not in th:
                    continue
                row = extract_row(th, mtime_ns)
                row_tid = row[0]
                # Explicit DELETE + INSERT (never INSERT OR REPLACE) so FTS5 AFTER DELETE triggers fire.
                if tid in existing:
                    conn.execute('DELETE FROM threads WHERE tid = ?', (tid,))
                if row_tid != tid:
                    conn.execute('DELETE FROM threads WHERE tid = ?', (row_tid,))
                cur = conn.execute(
                    'INSERT INTO threads '
                    '(tid, mtime_ns, base_title, title, cwd, updated, authors, turn_count, msg_text, tool_text) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    row,
                )
                conn.executemany(
                    'INSERT INTO thread_files (thread_id, path, reads, edits, last_ts, edited_ts, prompt) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?)',
                    [(cur.lastrowid, f['path'], f['reads'], f['edits'], f['last_ts'], f['edited_ts'], f['prompt'])
                     for f in extract_files(th)],
                )
                upserted += 1

        total = conn.execute('SELECT COUNT(*) FROM threads').fetchone()[0]
        _remove_legacy_cache(db_path)
        return {'indexed': upserted, 'deleted': len(removed), 'total': int(total)}
    finally:
        conn.close()


def _remove_legacy_cache(db_path: str) -> None:
    db_dir = os.path.dirname(db_path)
    if not db_dir:
        return
    legacy = os.path.join(db_dir, 'search_cache.json')
    try:
        if os.path.exists(legacy):
            os.remove(legacy)
    except OSError:
        pass


def parse_since(value: str | int | None, *, now: int | None = None) -> int | None:
    """Parse a relative duration (7d, 24h, 2w, 30m), YYYY-MM-DD, ISO-8601, or epoch into epoch ms."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f'Invalid since value "{value}". Use 7d, 24h, 2w, or YYYY-MM-DD.')
    if isinstance(value, int):
        return value if value > 10 ** 11 else value * 1000
    s = str(value).strip()
    if not s:
        return None
    m = _SINCE_REL_RE.match(s)
    if m:
        ref = now if now is not None else now_ms()
        return ref - int(m.group(1)) * _SINCE_UNITS[m.group(2).lower()]
    if _SINCE_DATE_RE.match(s):
        ms = iso_ms(s + 'T00:00:00+00:00')
        if ms > 0:
            return ms
    elif _SINCE_ISO_RE.match(s):
        ms = iso_ms(s)
        if ms > 0:
            return ms
    raise ValueError(f'Invalid since value "{value}". Use 7d, 24h, 2w, or YYYY-MM-DD.')


def _query_tokens(raw_query: str) -> list[str]:
    tokens: list[str] = []
    for chunk in (raw_query or '').split():
        cleaned = chunk.strip('"').strip()
        if cleaned:
            tokens.append(cleaned)
    return tokens


def build_fts_query(
    raw_query: str,
    *,
    include_tools: bool = False,
    tools_only: bool = False,
) -> str | None:
    """Turn arbitrary user input into a safe FTS5 MATCH expression."""
    tokens = _query_tokens(raw_query)
    if not tokens:
        return None
    parts: list[str] = []
    last_idx = len(tokens) - 1
    for i, tok in enumerate(tokens):
        escaped = tok.replace('"', '""')
        if i == last_idx and len(tok) >= 2 and _WORD_RE.match(tok):
            parts.append(f'"{escaped}"*')
        else:
            parts.append(f'"{escaped}"')
    terms = ' '.join(parts)
    if tools_only:
        return f'{{tool_text}} : {terms}'
    if include_tools:
        return terms
    return f'{{base_title cwd msg_text}} : {terms}'


def _escape_like(text: str) -> str:
    return text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _excerpt(text: str, query: str, radius: int = _SNIPPET_RADIUS) -> str:
    if not text:
        return ''
    q = _WS_RE.sub(' ', (query or '').strip()).lower()
    idx = text.lower().find(q) if q else -1
    if idx < 0:
        return ''
    start = max(0, idx - radius)
    end = min(len(text), idx + len(q) + radius)
    prefix = '…' if start > 0 else ''
    suffix = '…' if end < len(text) else ''
    return f'{prefix}{text[start:end].strip()}{suffix}'


def _contains_any_token(text: str, tokens: list[str]) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(tok.lower() in low for tok in tokens)


def _format_hit(row: sqlite3.Row, snippet_text: str) -> dict[str, Any]:
    updated = int(row['updated'] or 0)
    authors = [a for a in (row['authors'] or '').split(',') if a]
    return {
        'tid': row['tid'],
        'title': row['title'],
        'base_title': row['base_title'],
        'cwd': row['cwd'],
        'updated': updated,
        'updated_ago': ago(updated) if updated else 'never',
        'authors': authors,
        'turn_count': int(row['turn_count'] or 0),
        'snippet': snippet_text,
    }


def _pick_snippet(
    row: sqlite3.Row,
    tokens: list[str],
    *,
    include_tools: bool,
    tools_only: bool,
) -> str:
    if tools_only:
        return row['tool_snip'] or row['title_snip'] or ''
    if include_tools and not _contains_any_token(row['msg_text'], tokens) and _contains_any_token(row['tool_text'], tokens):
        return row['tool_snip'] or row['msg_snip'] or ''
    if _contains_any_token(row['msg_text'], tokens):
        return row['msg_snip'] or ''
    return row['title_snip'] or row['msg_snip'] or ''


def search(
    query: str,
    *,
    db_path: str | None = None,
    thread_dir: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    since: str | int | None = None,
    include_tools: bool = False,
    tools_only: bool = False,
    limit: int = 15,
    ensure_fresh: bool = True,
) -> list[dict[str, Any]]:
    """Search indexed threads using FTS5 with BM25 ranking and a LIKE substring fallback."""
    db_path = db_path or SEARCH_DB_PATH
    thread_dir = thread_dir or THREAD_DIR
    agent_key = resolve(agent) if agent else None
    since_ms = parse_since(since)
    max_hits = max(1, int(limit))

    if ensure_fresh:
        sync_index(db_path=db_path, thread_dir=thread_dir)
    if not os.path.exists(db_path):
        return []

    fts_query = build_fts_query(query, include_tools=include_tools, tools_only=tools_only)
    if not fts_query:
        return []
    tokens = _query_tokens(query)

    conn = _connect(db_path)
    try:
        where = ['threads_fts MATCH ?']
        params: list[Any] = [fts_query]
        if agent_key:
            where.append("',' || t.authors || ',' LIKE ?")
            params.append(f'%,{agent_key},%')
        if since_ms is not None:
            where.append('t.updated >= ?')
            params.append(since_ms)

        sql = (
            'SELECT t.tid, t.base_title, t.title, t.cwd, t.updated, t.authors, t.turn_count, '
            't.msg_text, t.tool_text, '
            "snippet(threads_fts, 0, '[', ']', '…', 20) AS title_snip, "
            "snippet(threads_fts, 2, '[', ']', '…', 20) AS msg_snip, "
            "snippet(threads_fts, 3, '[', ']', '…', 20) AS tool_snip "
            'FROM threads_fts '
            'JOIN threads t ON t.id = threads_fts.rowid '
            f'WHERE {" AND ".join(where)} '
            'ORDER BY bm25(threads_fts, 10.0, 2.0, 1.0, 0.5) ASC, t.updated DESC'
        )
        rows = conn.execute(sql, params).fetchall()
        hits: list[dict[str, Any]] = []
        for row in rows:
            if cwd and not same_path(row['cwd'], cwd):
                continue
            snip = _pick_snippet(row, tokens, include_tools=include_tools, tools_only=tools_only)
            hits.append(_format_hit(row, snip))
            if len(hits) >= max_hits:
                return hits
        if hits:
            return hits

        return _like_fallback(
            conn,
            query,
            agent_key=agent_key,
            cwd=cwd,
            since_ms=since_ms,
            include_tools=include_tools,
            tools_only=tools_only,
            limit=max_hits,
        )
    finally:
        conn.close()


def _like_fallback(
    conn: sqlite3.Connection,
    query: str,
    *,
    agent_key: str | None,
    cwd: str | None,
    since_ms: int | None,
    include_tools: bool,
    tools_only: bool,
    limit: int,
) -> list[dict[str, Any]]:
    needle = _WS_RE.sub(' ', (query or '').strip()).lower()
    if not needle:
        return []
    pat = f'%{_escape_like(needle)}%'

    if tools_only:
        text_cond = "LOWER(tool_text) LIKE ? ESCAPE '\\'"
        params: list[Any] = [pat]
    elif include_tools:
        text_cond = (
            "(LOWER(base_title) LIKE ? ESCAPE '\\' OR LOWER(cwd) LIKE ? ESCAPE '\\' "
            "OR LOWER(msg_text) LIKE ? ESCAPE '\\' OR LOWER(tool_text) LIKE ? ESCAPE '\\')"
        )
        params = [pat, pat, pat, pat]
    else:
        text_cond = (
            "(LOWER(base_title) LIKE ? ESCAPE '\\' OR LOWER(cwd) LIKE ? ESCAPE '\\' "
            "OR LOWER(msg_text) LIKE ? ESCAPE '\\')"
        )
        params = [pat, pat, pat]

    where = [text_cond]
    if agent_key:
        where.append("',' || authors || ',' LIKE ?")
        params.append(f'%,{agent_key},%')
    if since_ms is not None:
        where.append('updated >= ?')
        params.append(since_ms)

    sql = (
        'SELECT tid, base_title, title, cwd, updated, authors, turn_count, msg_text, tool_text '
        'FROM threads '
        f'WHERE {" AND ".join(where)} '
        'ORDER BY updated DESC'
    )
    hits: list[dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        if cwd and not same_path(row['cwd'], cwd):
            continue
        if tools_only:
            snip = _excerpt(row['tool_text'], needle)
        else:
            snip = _excerpt(row['msg_text'], needle)
            if not snip and include_tools:
                snip = _excerpt(row['tool_text'], needle)
            if not snip:
                snip = _excerpt(row['base_title'], needle) or row['base_title']
        hits.append(_format_hit(row, snip))
        if len(hits) >= limit:
            break
    return hits


def list_recent(
    *,
    db_path: str | None = None,
    thread_dir: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    since: str | int | None = None,
    limit: int = 15,
    ensure_fresh: bool = True,
) -> list[dict[str, Any]]:
    """Return the most recently updated threads from the SQLite index."""
    db_path = db_path or SEARCH_DB_PATH
    thread_dir = thread_dir or THREAD_DIR
    agent_key = resolve(agent) if agent else None
    since_ms = parse_since(since)
    max_hits = max(1, int(limit))

    if ensure_fresh:
        sync_index(db_path=db_path, thread_dir=thread_dir)
    if not os.path.exists(db_path):
        return []

    conn = _connect(db_path)
    try:
        where: list[str] = []
        params: list[Any] = []
        if agent_key:
            where.append("',' || authors || ',' LIKE ?")
            params.append(f'%,{agent_key},%')
        if since_ms is not None:
            where.append('updated >= ?')
            params.append(since_ms)
        where_sql = f'WHERE {" AND ".join(where)}' if where else ''
        sql = (
            'SELECT tid, base_title, title, cwd, updated, authors, turn_count '
            f'FROM threads {where_sql} ORDER BY updated DESC'
        )
        out: list[dict[str, Any]] = []
        for row in conn.execute(sql, params).fetchall():
            if cwd and not same_path(row['cwd'], cwd):
                continue
            out.append(_format_hit(row, ''))
            if len(out) >= max_hits:
                break
        return out
    finally:
        conn.close()


def trace_file(
    path: str,
    *,
    db_path: str | None = None,
    thread_dir: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    since: str | int | None = None,
    edits_only: bool = False,
    limit: int = 15,
    ensure_fresh: bool = True,
) -> list[dict[str, Any]]:
    """Threads whose tool calls read or edited `path`, latest touch first (with `edits_only`, latest edit).

    A relative path is resolved against `cwd` (default: the current folder). When that names no
    existing file and no thread touched it, any file whose path ends with `path` matches.
    """
    db_path = db_path or SEARCH_DB_PATH
    thread_dir = thread_dir or THREAD_DIR
    target = absolute(path, cwd or os.getcwd())
    if not target:
        raise ValueError(f'Not a file path: "{path}"')

    touched = 'f.edited_ts' if edits_only else 'f.last_ts'
    where, params = [], []
    if agent:
        where.append("',' || t.authors || ',' LIKE ?")
        params.append(f'%,{resolve(agent)},%')
    since_ms = parse_since(since)
    if since_ms is not None:
        where.append(f'{touched} >= ?')
        params.append(since_ms)
    if edits_only:
        where.append('f.edits > 0')

    if ensure_fresh:
        sync_index(db_path=db_path, thread_dir=thread_dir)
    if not os.path.exists(db_path):
        return []

    nocase = ' COLLATE NOCASE' if sys.platform in ('darwin', 'win32') else ''
    conn = _connect(db_path)
    try:
        def matching(cond: str, values: list[Any]) -> list[sqlite3.Row]:
            return conn.execute(
                'SELECT t.tid, t.base_title, t.title, t.cwd, t.updated, t.authors, t.turn_count, '
                f'f.path, f.reads, f.edits, {touched} AS touched, f.prompt '
                'FROM thread_files f JOIN threads t ON t.id = f.thread_id '
                f'WHERE {" AND ".join([cond, *where])} ORDER BY touched DESC LIMIT ?',
                [*values, *params, max(1, int(limit))],
            ).fetchall()

        exact = f'f.path{nocase} IN (?, ?)'
        names = [target, os.path.realpath(target)]
        rows = matching(exact, names)
        known = rows or os.path.exists(target) or conn.execute(
            f'SELECT 1 FROM thread_files f WHERE {exact} LIMIT 1', names).fetchone()
        if not known and not os.path.isabs(os.path.expanduser(path)):
            suffix = os.sep + os.path.normpath(path.strip())
            rows = matching(f'substr(f.path, -length(?)){nocase} = ?', [suffix, suffix])
        return [
            {**_format_hit(row, row['prompt']), 'path': row['path'], 'reads': row['reads'], 'edits': row['edits'],
             'touched': row['touched'], 'touched_ago': ago(row['touched']) if row['touched'] else 'never'}
            for row in rows
        ]
    finally:
        conn.close()


def _find_thread(tid_or_query: str, thread_dir: str) -> dict[str, Any] | None:
    if not tid_or_query or not os.path.isdir(thread_dir):
        return None
    has_sep = os.sep in tid_or_query or (os.altsep and os.altsep in tid_or_query) or '/' in tid_or_query or '\\' in tid_or_query
    if not has_sep and '..' not in tid_or_query:
        exact = os.path.join(thread_dir, f'{tid_or_query}.json')
        real_dir = os.path.realpath(thread_dir)
        real_exact = os.path.realpath(exact)
        if os.path.dirname(real_exact) == real_dir and os.path.isfile(real_exact):
            th = read_json(real_exact, None)
            if isinstance(th, dict) and 'tid' in th:
                return th

    q = tid_or_query.lower()
    prefix_hits: list[dict[str, Any]] = []
    title_hits: list[dict[str, Any]] = []
    try:
        with os.scandir(thread_dir) as it:
            for entry in it:
                if not entry.name.endswith('.json') or not entry.is_file():
                    continue
                tid = entry.name[:-5]
                if tid.lower().startswith(q):
                    th = read_json(entry.path, None)
                    if isinstance(th, dict) and 'tid' in th:
                        prefix_hits.append(th)
    except OSError:
        return None
    if prefix_hits:
        return max(prefix_hits, key=lambda t: int(t.get('updated') or 0))

    try:
        with os.scandir(thread_dir) as it:
            for entry in it:
                if not entry.name.endswith('.json') or not entry.is_file():
                    continue
                th = read_json(entry.path, None)
                if isinstance(th, dict) and 'tid' in th:
                    if q in str(th.get('base_title') or '').lower():
                        title_hits.append(th)
    except OSError:
        return None
    if title_hits:
        return max(title_hits, key=lambda t: int(t.get('updated') or 0))
    return None


def read_thread(
    tid_or_query: str,
    *,
    thread_dir: str | None = None,
    last: int = 20,
    include_tools: bool = False,
    max_chars: int = 20000,
) -> dict[str, Any] | None:
    """Load a thread and return a bounded slice of its messages."""
    if last < 0:
        raise ValueError('last must be >= 0')
    thread_dir = thread_dir or THREAD_DIR
    th = _find_thread(tid_or_query, thread_dir)
    if not th:
        return None

    raw_elements = [e for e in (th.get('elements') or []) if isinstance(e, dict)]
    indexed = [
        (i, e) for i, e in enumerate(raw_elements)
        if include_tools or e.get('role') != 'tool'
    ]
    selected = indexed[-last:] if last and last > 0 else indexed
    truncated = len(selected) < len(indexed)

    budget = max(0, int(max_chars)) if max_chars else 0
    kept: list[dict[str, Any]] = []
    used = 0
    for i, e in reversed(selected):
        text = str(e.get('text') or '')
        if budget:
            remaining = budget - used
            if remaining <= 0:
                truncated = True
                break
            if len(text) > remaining:
                if kept:
                    truncated = True
                    break
                text = clip(text, remaining)
                truncated = True
            used += len(text)
        kept.append({
            'index': i,
            'role': e.get('role') or '',
            'author': e.get('author') or '',
            'kind': e.get('kind') or 'msg',
            'ts': int(e.get('ts') or 0),
            'text': text,
        })
    kept.reverse()

    authors = _authors_of(th)
    base_title = str(th.get('base_title') or 'Untitled')
    updated = int(th.get('updated') or 0)
    return {
        'tid': th['tid'],
        'title': _title_of(base_title, authors),
        'base_title': base_title,
        'cwd': str(th.get('cwd') or ''),
        'updated': updated,
        'updated_ago': ago(updated) if updated else 'never',
        'authors': authors,
        'total_elements': len(raw_elements),
        'returned_elements': len(kept),
        'truncated': truncated,
        'messages': kept,
    }
