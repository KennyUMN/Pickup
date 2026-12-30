"""Tests for SQLite FTS5 search archive, CLI search/show/clean, and stdio MCP server."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from samethread import mcp_server, search_db

SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_PATH = os.path.join(SRC_DIR, 'src')


def _make_thread(tid, title, cwd, updated, elements, origin='cc:s1'):
    return {
        'tid': tid,
        'origin': origin,
        'base_title': title,
        'cwd': cwd,
        'created': updated - 1000,
        'updated': updated,
        'head': origin,
        'elements': elements,
        'copies': {},
        'suppressed': [],
    }


def _el(eid, role, text, author='cc', ts=1790000000000, kind='msg'):
    return {'id': eid, 'role': role, 'text': text, 'ts': ts, 'kind': kind, 'author': author}


def _write_thread(thread_dir, th, mtime=None):
    os.makedirs(thread_dir, exist_ok=True)
    path = os.path.join(thread_dir, f'{th["tid"]}.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(th, f)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class SearchDbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='hop-search-db-')
        self.thread_dir = os.path.join(self.tmp, 'threads')
        self.db_path = os.path.join(self.tmp, 'search.db')
        os.makedirs(self.thread_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_incremental_sync_updates_changed_and_prunes_deleted(self):
        t1 = _make_thread('aaa111', 'Fix webhook', '/work/app', 1000, [
            _el('1', 'user', 'The webhook signature fails', author='cc'),
        ])
        t2 = _make_thread('bbb222', 'Database migration', '/work/api', 2000, [
            _el('1', 'user', 'Run alembic upgrade head', author='codex'),
        ], origin='codex:s2')
        _write_thread(self.thread_dir, t1, mtime=100.0)
        _write_thread(self.thread_dir, t2, mtime=100.0)

        first = search_db.sync_index(db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertEqual(first, {'indexed': 2, 'deleted': 0, 'total': 2})

        second = search_db.sync_index(db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertEqual(second, {'indexed': 0, 'deleted': 0, 'total': 2})

        t1_updated = _make_thread('aaa111', 'Fix webhook', '/work/app', 3000, [
            _el('1', 'user', 'Updated payload verification logic', author='cc'),
        ])
        _write_thread(self.thread_dir, t1_updated, mtime=200.0)
        os.remove(os.path.join(self.thread_dir, 'bbb222.json'))

        third = search_db.sync_index(db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertEqual(third, {'indexed': 1, 'deleted': 1, 'total': 1})

        self.assertEqual(len(search_db.search('payload', db_path=self.db_path, thread_dir=self.thread_dir)), 1)
        self.assertEqual(search_db.search('alembic', db_path=self.db_path, thread_dir=self.thread_dir), [])

    def test_corrupt_db_is_rebuilt_cleanly(self):
        t1 = _make_thread('ccc333', 'Auth check', '/work/app', 1000, [
            _el('1', 'user', 'Verify JWT issuer claim', author='agy'),
        ], origin='agy:s1')
        _write_thread(self.thread_dir, t1)
        with open(self.db_path, 'wb') as f:
            f.write(b'not a sqlite database file')

        hits = search_db.search('issuer', db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertEqual([h['tid'] for h in hits], ['ccc333'])

    def test_operational_error_does_not_delete_live_db(self):
        import sqlite3
        from unittest.mock import patch
        t1 = _make_thread('ddd444', 'Lock test', '/work/app', 1000, [_el('1', 'user', 'hello', author='cc')])
        _write_thread(self.thread_dir, t1)
        search_db.sync_index(db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertTrue(os.path.exists(self.db_path))

        with patch.object(search_db, '_init_connection', side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):
                search_db._connect(self.db_path)
        self.assertTrue(os.path.exists(self.db_path))

    def test_tools_filtering_agent_and_cwd_and_punctuation(self):
        t1 = _make_thread('t1', 'CI Pipeline', '/work/alpha', 5000, [
            _el('1', 'user', 'Check src/cli.py and foo-bar behavior in C++', author='cc'),
            _el('2', 'tool', '▸ run_command: pytest -k special_marker', author='cc'),
            _el('3', 'tool', '  ⎿ raw_dump_should_not_index_token', author='cc'),
        ], origin='cc:1')
        t2 = _make_thread('t2', 'Refactor parser', '/work/beta', 6000, [
            _el('1', 'user', 'Look at the webhook retry loop', author='codex'),
            _el('2', 'tool', '▸ run_command: docker compose up', author='codex'),
        ], origin='codex:2')
        _write_thread(self.thread_dir, t1)
        _write_thread(self.thread_dir, t2)

        # Tool invocations excluded by default; raw output dumps (⎿ ...) are never indexed.
        self.assertEqual(search_db.search('special_marker', db_path=self.db_path, thread_dir=self.thread_dir), [])
        self.assertEqual(
            search_db.search('raw_dump_should_not_index_token', db_path=self.db_path, thread_dir=self.thread_dir, include_tools=True),
            [],
        )
        # Included with include_tools.
        hits = search_db.search('special_marker', db_path=self.db_path, thread_dir=self.thread_dir, include_tools=True)
        self.assertEqual([h['tid'] for h in hits], ['t1'])
        # tools_only skips message text.
        self.assertEqual(search_db.search('webhook', db_path=self.db_path, thread_dir=self.thread_dir, tools_only=True), [])
        tool_hits = search_db.search('docker', db_path=self.db_path, thread_dir=self.thread_dir, tools_only=True)
        self.assertEqual([h['tid'] for h in tool_hits], ['t2'])

        # Agent alias resolution ('claude' -> 'cc') and cwd filtering.
        by_agent = search_db.search('src/cli.py', db_path=self.db_path, thread_dir=self.thread_dir, agent='claude')
        self.assertEqual([h['tid'] for h in by_agent], ['t1'])
        self.assertEqual(search_db.search('src/cli.py', db_path=self.db_path, thread_dir=self.thread_dir, agent='codex'), [])
        self.assertEqual(search_db.search('webhook', db_path=self.db_path, thread_dir=self.thread_dir, cwd='/work/alpha'), [])
        self.assertEqual(
            [h['tid'] for h in search_db.search('webhook', db_path=self.db_path, thread_dir=self.thread_dir, cwd='/work/beta')],
            ['t2'],
        )

        # Special punctuation queries never crash.
        for q in ('foo-bar', 'src/cli.py', '"unclosed', 'C++', 'NOT OR AND'):
            res = search_db.search(q, db_path=self.db_path, thread_dir=self.thread_dir)
            self.assertIsInstance(res, list)

        # Mid-word substring fallback ("hook" matches "webhook").
        sub = search_db.search('hook', db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertEqual([h['tid'] for h in sub], ['t2'])

    def test_read_thread_supports_prefix_last_tools_and_max_chars(self):
        th = _make_thread('deadbeef1234', 'Long session', '/work', 9000, [
            _el('1', 'user', 'First prompt ' + ('x' * 500), author='cc'),
            _el('2', 'tool', '▸ ls -la', author='cc'),
            _el('3', 'assistant', 'Second reply', author='cc'),
            _el('4', 'user', 'Final question', author='cc'),
        ])
        _write_thread(self.thread_dir, th)

        res = search_db.read_thread('deadbeef', thread_dir=self.thread_dir, last=2, include_tools=False, max_chars=200)
        self.assertIsNotNone(res)
        self.assertEqual(res['tid'], 'deadbeef1234')
        self.assertTrue(res['truncated'])
        self.assertEqual([m['text'] for m in res['messages']], ['Second reply', 'Final question'])

        with_tools = search_db.read_thread('deadbeef1234', thread_dir=self.thread_dir, last=0, include_tools=True)
        self.assertEqual(len(with_tools['messages']), 4)
        self.assertFalse(with_tools['truncated'])

        self.assertIsNone(search_db.read_thread('does-not-exist', thread_dir=self.thread_dir))
        with self.assertRaises(ValueError):
            search_db.read_thread('deadbeef1234', thread_dir=self.thread_dir, last=-1)

        # Path traversal cannot read JSON files outside thread_dir.
        outside = os.path.join(self.tmp, 'outside.json')
        with open(outside, 'w', encoding='utf-8') as f:
            json.dump(_make_thread('outside', 'Secret', '/outside', 9999, [_el('1', 'user', 'TOPSECRET')]), f)
        self.assertIsNone(search_db.read_thread('../outside', thread_dir=self.thread_dir))
        self.assertIsNone(search_db.read_thread(os.path.join(self.tmp, 'outside'), thread_dir=self.thread_dir))

    def test_parse_since_and_date_filtering_and_legacy_cleanup(self):
        ref = 1_800_000_000_000
        self.assertIsNone(search_db.parse_since(None, now=ref))
        self.assertIsNone(search_db.parse_since('', now=ref))
        self.assertEqual(search_db.parse_since('7d', now=ref), ref - 7 * 86_400_000)
        self.assertEqual(search_db.parse_since('24h', now=ref), ref - 24 * 3_600_000)
        self.assertEqual(search_db.parse_since('2w', now=ref), ref - 14 * 86_400_000)
        self.assertEqual(search_db.parse_since('30m', now=ref), ref - 30 * 60_000)
        self.assertEqual(search_db.parse_since('2026-12-01', now=ref), 1796083200000)
        with self.assertRaises(ValueError):
            search_db.parse_since('not-a-date', now=ref)

        from samethread import core
        now = core.now_ms()
        _write_thread(self.thread_dir, _make_thread('old1', 'Old webhook', '/work', now - 15 * 86_400_000, [
            _el('1', 'user', 'webhook debug details', author='cc'),
        ]))
        _write_thread(self.thread_dir, _make_thread('new1', 'New webhook', '/work', now - 2 * 86_400_000, [
            _el('1', 'user', 'webhook debug details', author='cc'),
        ]))
        legacy_cache = os.path.join(self.tmp, 'search_cache.json')
        with open(legacy_cache, 'w', encoding='utf-8') as f:
            f.write('{}')

        search_db.sync_index(db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertFalse(os.path.exists(legacy_cache))

        recent_hits = search_db.search('webhook', db_path=self.db_path, thread_dir=self.thread_dir, since='7d')
        self.assertEqual([h['tid'] for h in recent_hits], ['new1'])

        recent_list = search_db.list_recent(db_path=self.db_path, thread_dir=self.thread_dir, since='7d')
        self.assertEqual([h['tid'] for h in recent_list], ['new1'])


class McpAndCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='hop-mcp-cli-')
        self.hop_home = os.path.join(self.tmp, 'hop')
        self.thread_dir = os.path.join(self.hop_home, 'threads')
        self.db_path = os.path.join(self.hop_home, 'search.db')
        os.makedirs(self.thread_dir, exist_ok=True)
        _write_thread(self.thread_dir, _make_thread('abc123def456', 'Search test', self.tmp, 5000, [
            _el('1', 'user', 'Remember QUORUM protocol details', author='cc'),
            _el('2', 'assistant', 'QUORUM consensus uses majority votes.', author='cc'),
        ]))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mcp_handle_request_protocol_and_errors(self):
        init = mcp_server.handle_request(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26'}},
            db_path=self.db_path, thread_dir=self.thread_dir,
        )
        self.assertEqual(init['result']['protocolVersion'], '2025-03-26')
        self.assertIn('tools', init['result']['capabilities'])

        # Notifications produce no reply.
        self.assertIsNone(mcp_server.handle_request({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))

        listed = mcp_server.handle_request({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        names = [t['name'] for t in listed['result']['tools']]
        self.assertEqual(names, ['search_threads', 'read_thread', 'list_recent_threads', 'file_history'])

        found = mcp_server.handle_request({
            'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
            'params': {'name': 'search_threads', 'arguments': {'query': 'quorum'}},
        }, db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertFalse(found['result']['isError'])
        payload = json.loads(found['result']['content'][0]['text'])
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload['results'][0]['tid'], 'abc123def456')

        recent = mcp_server.handle_request({
            'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
            'params': {'name': 'list_recent_threads', 'arguments': {'limit': 5}},
        }, db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertEqual(json.loads(recent['result']['content'][0]['text'])['count'], 1)

        missing = mcp_server.handle_request({
            'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
            'params': {'name': 'read_thread', 'arguments': {'tid': 'nope'}},
        }, db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertTrue(missing['result']['isError'])

        neg_last = mcp_server.handle_request({
            'jsonrpc': '2.0', 'id': 51, 'method': 'tools/call',
            'params': {'name': 'read_thread', 'arguments': {'tid': 'abc123', 'last': -1}},
        }, db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertTrue(neg_last['result']['isError'])

        unknown = mcp_server.handle_request({
            'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
            'params': {'name': 'nonexistent', 'arguments': {}},
        }, db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertTrue(unknown['result']['isError'])

        bad_method = mcp_server.handle_request({'jsonrpc': '2.0', 'id': 7, 'method': 'bogus/method'})
        self.assertEqual(bad_method['error']['code'], -32601)

    def test_mcp_serve_stream(self):
        requests = '\n'.join([
            '{not json',
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'read_thread', 'arguments': {'tid': 'abc123'}},
            }),
        ]) + '\n'
        out = io.StringIO()
        mcp_server.serve(io.StringIO(requests), out, db_path=self.db_path, thread_dir=self.thread_dir)
        lines = [json.loads(line) for line in out.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]['error']['code'], -32700)
        self.assertEqual(lines[1], {'jsonrpc': '2.0', 'id': 1, 'result': {}})
        read_payload = json.loads(lines[2]['result']['content'][0]['text'])
        self.assertEqual(read_payload['tid'], 'abc123def456')

    def _run_cli(self, *args, stdin_text=None):
        env = dict(os.environ, HOP_HOME=self.hop_home, HOME=self.tmp, USERPROFILE=self.tmp,
                   PYTHONPATH=SRC_PATH + os.pathsep + os.environ.get('PYTHONPATH', ''))
        return subprocess.run(
            [sys.executable, '-m', 'samethread', *args],
            input=stdin_text, text=True, capture_output=True, env=env, timeout=30,
        )

    def test_cli_search_show_mcp_and_clean(self):
        # hop sync populates search.db automatically.
        sync_res = self._run_cli('sync', '-q')
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        self.assertTrue(os.path.exists(self.db_path))

        search_res = self._run_cli('search', 'quorum', '--json')
        self.assertEqual(search_res.returncode, 0, search_res.stderr)
        hits = json.loads(search_res.stdout)
        self.assertEqual([h['tid'] for h in hits], ['abc123def456'])

        show_res = self._run_cli('show', 'abc123', '--json')
        self.assertEqual(show_res.returncode, 0, show_res.stderr)
        shown = json.loads(show_res.stdout)
        self.assertEqual(shown['tid'], 'abc123def456')

        mcp_in = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}) + '\n'
        mcp_res = self._run_cli('mcp', stdin_text=mcp_in)
        self.assertEqual(mcp_res.returncode, 0, mcp_res.stderr)
        lines = mcp_res.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])['id'], 1)

        clean_res = self._run_cli('clean', '--yes')
        self.assertEqual(clean_res.returncode, 0, clean_res.stderr)
        self.assertFalse(os.path.exists(self.db_path))

    def test_mcp_since_and_cli_since(self):
        from samethread import core
        now = core.now_ms()
        _write_thread(self.thread_dir, _make_thread('fresh1', 'Fresh quorum', self.tmp, now - 3600_000, [
            _el('1', 'user', 'QUORUM update', author='cc'),
        ]))
        _write_thread(self.thread_dir, _make_thread('stale1', 'Stale quorum', self.tmp, now - 30 * 86_400_000, [
            _el('1', 'user', 'QUORUM old', author='cc'),
        ]))

        res = mcp_server.handle_request({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'search_threads', 'arguments': {'query': 'quorum', 'since': '7d'}},
        }, db_path=self.db_path, thread_dir=self.thread_dir)
        self.assertFalse(res['result']['isError'])
        payload = json.loads(res['result']['content'][0]['text'])
        self.assertEqual([r['tid'] for r in payload['results']], ['fresh1'])

        cli_res = self._run_cli('search', 'quorum', '--since', '7d', '--json')
        self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
        self.assertEqual([h['tid'] for h in json.loads(cli_res.stdout)], ['fresh1'])

    def test_mcp_install_json_and_toml(self):
        claude_cfg = os.path.join(self.tmp, 'claude.json')
        empty_cfg = os.path.join(self.tmp, 'empty.json')
        bad_cfg = os.path.join(self.tmp, 'bad.json')
        codex_cfg = os.path.join(self.tmp, 'config.toml')
        unmanaged_cfg = os.path.join(self.tmp, 'unmanaged.toml')

        with open(claude_cfg, 'w', encoding='utf-8') as f:
            json.dump({'mcpServers': {'other': {'command': 'x'}}}, f)
        open(empty_cfg, 'w', encoding='utf-8').close()
        with open(bad_cfg, 'w', encoding='utf-8') as f:
            f.write('{broken json')
        with open(codex_cfg, 'w', encoding='utf-8') as f:
            f.write('[mcp_servers.other]\ncommand = "x"\n')
        with open(unmanaged_cfg, 'w', encoding='utf-8') as f:
            f.write('[mcp_servers.pickup]\ncommand = "custom"\n')

        targets = [
            ('cc', 'Claude', 'json', claude_cfg, 'mcpServers', {'type': 'stdio', 'command': 'py', 'args': ['-m', 'samethread', 'mcp']}),
            ('agy', 'Agy', 'json', empty_cfg, 'mcpServers', {'command': 'py', 'args': ['-m', 'samethread', 'mcp']}),
            ('cursor', 'Cursor', 'json', bad_cfg, 'mcpServers', {'command': 'py', 'args': ['-m', 'samethread', 'mcp']}),
            ('codex', 'Codex', 'toml', codex_cfg, None, 'py'),
            ('codex2', 'Codex2', 'toml', unmanaged_cfg, None, 'py'),
        ]

        dry_res = dict(mcp_server.install_mcp(dry=True, targets_override=targets))
        self.assertIn('would install', dry_res['Claude'])
        self.assertNotIn('pickup', json.load(open(claude_cfg, encoding='utf-8'))['mcpServers'])

        inst_res = dict(mcp_server.install_mcp(targets_override=targets))
        self.assertIn('installed', inst_res['Claude'])
        self.assertIn('installed', inst_res['Agy'])
        self.assertIn('invalid JSON', inst_res['Cursor'])
        self.assertIn('installed', inst_res['Codex'])
        self.assertIn('already configured', inst_res['Codex2'])

        # Preserves unrelated entries and stays idempotent.
        loaded = json.load(open(claude_cfg, encoding='utf-8'))
        self.assertIn('other', loaded['mcpServers'])
        self.assertIn('pickup', loaded['mcpServers'])
        again_res = dict(mcp_server.install_mcp(targets_override=targets))
        self.assertEqual(again_res['Claude'], 'already installed')
        self.assertEqual(again_res['Codex'], 'already installed')

        # Uninstall removes only pickup entries we manage.
        rm_res = dict(mcp_server.install_mcp(remove=True, targets_override=targets))
        self.assertIn('removed', rm_res['Claude'])
        self.assertIn('removed', rm_res['Codex'])
        self.assertEqual(rm_res['Codex2'], 'nothing to remove')
        self.assertIn('other', json.load(open(claude_cfg, encoding='utf-8'))['mcpServers'])
        self.assertNotIn('pickup', json.load(open(claude_cfg, encoding='utf-8'))['mcpServers'])
        with open(codex_cfg, encoding='utf-8') as f:
            after_codex = f.read()
        self.assertNotIn('mcp_servers.pickup', after_codex)
        self.assertNotIn('samethread', after_codex)
        try:
            import tomllib
            parsed = tomllib.loads(after_codex)
            self.assertEqual(list(parsed.get('mcp_servers', {}).keys()), ['other'])
        except ImportError:
            pass


if __name__ == '__main__':
    unittest.main()
