"""Tests for `hop trace`: file extraction from tool calls, the per-file index, CLI and MCP."""
import json
import os
import re
import subprocess
import sys

import pytest

from samethread import mcp_server, search_db, sync
from samethread.core import DEFAULT_CONFIG, fmt_call
from samethread.file_calls import extract_files, parse_call, says_nothing

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def el(role, text, ts=1000, author='cc', kind='msg'):
    return {'id': f'{role}{ts}{text[:20]}', 'role': role, 'text': text, 'ts': ts, 'kind': kind, 'author': author}


def thread(tid, cwd, elements, updated=9000):
    return {'tid': tid, 'origin': 'cc:s', 'base_title': f'Chat {tid}', 'cwd': cwd, 'created': 0, 'updated': updated,
            'head': 'cc:s', 'elements': elements, 'copies': {}, 'suppressed': []}


@pytest.fixture
def store(tmp_path):
    hop = tmp_path / 'hop'
    (hop / 'threads').mkdir(parents=True)

    def save(*threads):
        for th in threads:
            (hop / 'threads' / f'{th["tid"]}.json').write_text(json.dumps(th), encoding='utf-8')

    save.home = hop
    save.args = {'db_path': str(hop / 'search.db'), 'thread_dir': str(hop / 'threads')}
    return save


@pytest.mark.parametrize('text, paths, is_edit', [
    ('▸ Edit: /w/a.py', ['/w/a.py'], True),
    ('▸ view_file: /w/a.py', ['/w/a.py'], False),
    ('▸ read: /w/my file.py\n  ⎿ contents', ['/w/my file.py'], False),
    ('▸ mcp__desktop-commander__read_file: /w/a.py', ['/w/a.py'], False),
    ('▸ edit_file: {"Path": "/w/a.py", "Replacement": "x', ['/w/a.py'], True),
    ('▸ write_file: {"Content": "{\\"path\\": \\"/not/this\\"', [], True),
    ('▸ apply_patch: *** Begin Patch\n*** Update File: a.py\n@@\n*** Add File: b.py\n', ['a.py', 'b.py'], True),
    ('▸ Bash: cat /w/a.py', [], False),
    ('  ⎿ ▸ Edit: /w/a.py', [], False),
])
def test_parse_call(text, paths, is_edit):
    assert parse_call(text) == (paths, is_edit)


def test_antigravity_path_argument_is_the_call_value():
    args = {'Content': 'x' * 1000, 'Path': '/w/a.py'}
    assert fmt_call('write_file', args, DEFAULT_CONFIG) == '▸ write_file: /w/a.py'


@pytest.mark.parametrize('wrap', [lambda p: p, lambda p: {'patchText': p}])
def test_long_patch_keeps_every_file_name(wrap):
    names = ['src/a.py', 'src/very/long/middle_name.py', 'z.py']
    patch = '*** Begin Patch\n' + ''.join(f'*** Update File: {n}\n@@\n' + '+added line\n' * 300 for n in names)
    text = fmt_call('apply_patch', wrap(patch + '*** End Patch'), DEFAULT_CONFIG)
    assert parse_call(text) == (names, True)
    assert len(text) < 600 and 'chars cut' in text


def test_a_file_name_cut_by_the_clip_is_not_reported():
    text = '▸ apply_patch: *** Begin Patch\n*** Update File: a.py\n@@\n*** Update File: src/ver\n... [90 chars cut] ...\n+x'
    assert parse_call(text) == (['a.py'], True)


def test_edits_since_ignores_a_recent_read_of_an_old_edit(store):
    day = 86400000
    now = search_db.now_ms()
    store(thread('t', '/w', [el('tool', '▸ Edit: a.py', now - 90 * day), el('tool', '▸ Read: a.py', now)]))
    assert search_db.trace_file('/w/a.py', since='30d', edits_only=True, **store.args) == []
    assert len(search_db.trace_file('/w/a.py', since='30d', **store.args)) == 1
    assert search_db.trace_file('/w/a.py', edits_only=True, **store.args)[0]['touched'] == now - 90 * day


def test_extract_files_counts_and_keeps_the_prompt_behind_the_last_edit():
    files = extract_files(thread('t', '/w', [
        el('user', 'Fix the\n login bug', 1),
        el('tool', '▸ Read: src/../a.py', 2),
        el('tool', '▸ Edit: /w/a.py', 3),
        el('user', 'Now explain it', 4),
        el('tool', '▸ Read: /w/a.py', 5),
        el('tool', '▸ Read: https://example.com/a.py', 6),
    ]))
    assert files == [{'path': '/w/a.py', 'reads': 2, 'edits': 1, 'last_ts': 5, 'edited_ts': 3, 'prompt': 'Fix the login bug'}]


@pytest.mark.parametrize('prompt, expected', [
    ('continue', True), ('Sure, build it', True), ('oke lanjutkan', True), ('sure lets go with that', True), ('okay run it', True), ('run the tests', False), ('/model opus', True), ('. [Image]', True),
    ('[Request interrupted by user for tool use]', True),
    ('/next-up', False), ('build the login page', False), ('perbaiki', False), ('继续修复登录', False),
])
def test_says_nothing(prompt, expected):
    assert says_nothing(prompt) is expected


def test_go_on_prompts_give_way_to_the_last_meaningful_one():
    def prompt_of(*prompts):
        els = [el('user', p, i) for i, p in enumerate(prompts)]
        return extract_files(thread('t', '/w', [*els, el('tool', '▸ Edit: a.py', 99)]))[0]['prompt']

    assert prompt_of('Fix the login bug', 'continue', '/clear') == 'Fix the login bug'
    assert prompt_of('continue', 'Fix the login bug') == 'Fix the login bug'
    assert prompt_of('continue', 'sure do it') == 'sure do it'


@pytest.fixture
def agy_sync(store, monkeypatch):
    """A Sync over one thread whose agy call lost its path; `fresh` is what the original session says now."""
    lost = '▸ write_file: {"Content": "x ... [900 chars cut] ... "}'
    th = thread('t', '/w', [el('user', 'make it', 1, 'agy'), {**el('tool', lost, 2, 'agy'), 'id': '1#t0'}])
    th['copies'] = {'agy:s': {'owned': False, 'seen': ['1#t0'], 'sig': 1, 'upto': 2}}
    store(th)
    monkeypatch.setattr(sync, 'THREAD_DIR', str(store.home / 'threads'))
    for name in ('INDEX_PATH', 'LOCK_PATH'):
        monkeypatch.setattr(sync, name, str(store.home / name))

    def run(fresh, dry=False, listed=('agy', 'codex')):
        def read(s, cfg):
            if isinstance(fresh, Exception):
                raise fresh
            return [fresh]
        monkeypatch.setattr(sync.AGENTS['agy'], 'read', read)
        s = sync.Sync(DEFAULT_CONFIG, dry=dry)
        s.idx['copies'] = {'agy:s': 't'}
        s.sessions, s.listed = {'agy:s': {'tool': 'agy'}}, set(listed)
        s.restore_call_paths()
        s.save()
        return s, json.loads((store.home / 'threads' / 't.json').read_text(encoding='utf-8'))

    return run


def fresh_call(text='▸ write_file: /w/a.py', ts=2):
    return {'id': '1#t0', 'role': 'tool', 'text': text, 'ts': ts, 'kind': 'msg'}


def test_sync_restores_lost_paths_once_without_rewriting_mirrors(agy_sync, store):
    s, th = agy_sync(fresh_call())
    assert th['elements'][1] == {**fresh_call(), 'author': 'agy'}
    assert (s.stats['paths restored'], s.dirty, th['updated']) == (1, set(), 9000)
    assert [h['tid'] for h in search_db.trace_file('/w/a.py', **store.args)] == ['t']
    assert agy_sync(fresh_call('▸ write_file: /w/b.py'))[1] == th


@pytest.mark.parametrize('fresh', [fresh_call(ts=3), fresh_call('▸ edit_file: /w/a.py'), fresh_call('▸ write_file: {}')])
def test_sync_leaves_calls_that_do_not_match_the_original(agy_sync, fresh):
    s, th = agy_sync(fresh)
    assert '900 chars cut' in th['elements'][1]['text'] and not s.touched


def test_sync_retries_after_an_unreadable_session(agy_sync, monkeypatch):
    monkeypatch.setattr(sync, 'log', lambda msg: None)
    assert 'call_paths' not in agy_sync(OSError('busy'))[0].idx
    assert agy_sync(fresh_call())[1]['elements'][1]['text'] == '▸ write_file: /w/a.py'


def test_sync_waits_when_dry_or_when_antigravity_is_not_listed(agy_sync):
    for kw in ({'dry': True}, {'listed': ('codex',)}):
        s, th = agy_sync(fresh_call(), **kw)
        assert '900 chars cut' in th['elements'][1]['text'] and 'call_paths' not in s.idx


def test_trace_orders_filters_and_follows_thread_changes(store):
    store(
        thread('old', '/w', [el('user', 'first', 10), el('tool', '▸ Edit: /w/a.py', 20)]),
        thread('new', '/w', [el('user', 'second', 30, 'agy'), el('tool', '▸ view_file: /w/a.py', 40, 'agy')]),
        thread('other', '/w', [el('tool', '▸ Edit: /w/ba.py', 50)]),
    )

    def tids(path='/w/a.py', **kw):
        return [h['tid'] for h in search_db.trace_file(path, **store.args, **kw)]

    assert tids() == ['new', 'old']
    assert tids(edits_only=True) == ['old']
    assert tids(agent='antigravity') == ['new']
    assert tids(limit=1) == ['new']
    assert tids('a.py', cwd='/w') == ['new', 'old']

    store(thread('old', '/w', [el('user', 'changed my mind', 10)]))
    os.utime(store.home / 'threads' / 'old.json', (1, 1))
    (store.home / 'threads' / 'new.json').unlink()
    assert tids() == []


def test_partial_path_matches_whole_components_only_when_no_such_file_is_known(store, tmp_path):
    store(
        thread('one', '/w', [el('tool', '▸ Edit: /w/src/a.py', 1)]),
        thread('two', '/w', [el('tool', '▸ Edit: /w/src/ba.py', 2)]),
    )
    found = search_db.trace_file('src/a.py', cwd=str(tmp_path), **store.args)
    assert [h['path'] for h in found] == ['/w/src/a.py']
    # A real local file with no history must not report another project's file of the same name.
    (tmp_path / 'a.py').write_text('')
    assert search_db.trace_file('a.py', cwd=str(tmp_path), **store.args) == []
    # Nor may a filter that hides the exact file's chats widen the match.
    assert search_db.trace_file('a.py', cwd='/w/src', agent='codex', **store.args) == []


def test_version_2_index_is_rebuilt_with_files(store):
    import sqlite3
    store(thread('t', '/w', [el('tool', '▸ Edit: /w/a.py', 1)]))
    conn = sqlite3.connect(store.args['db_path'])
    conn.executescript('CREATE TABLE threads (tid TEXT); PRAGMA user_version = 2;')
    conn.close()
    assert [h['tid'] for h in search_db.trace_file('/w/a.py', **store.args)] == ['t']


def test_tui_accepts_the_current_schema_version():
    with open(os.path.join(ROOT, 'tui', 'search.ts'), encoding='utf-8') as f:
        assert int(re.search(r'SEARCH_DB_VERSION = (\d+)', f.read()).group(1)) == search_db.SCHEMA_VERSION


def test_mcp_file_history(store):
    store(thread('t', '/w', [el('user', 'why', 1), el('tool', '▸ Edit: /w/a.py', 2)]))

    def call(**arguments):
        return mcp_server.handle_request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                          'params': {'name': 'file_history', 'arguments': arguments}},
                                         **store.args)['result']

    result = json.loads(call(path='/w/a.py')['content'][0]['text'])
    assert (result['count'], result['results'][0]['snippet']) == (1, 'why')
    assert call()['isError']
    assert call(path='/w/a.py', agent='nobody')['isError']


def test_cli_trace(store, tmp_path):
    store(thread('abc123', str(tmp_path), [el('user', 'Fix login', 1), el('tool', '▸ Edit: app.py', 2)]))

    def run(*args):
        env = dict(os.environ, HOP_HOME=str(store.home), HOME=str(tmp_path), USERPROFILE=str(tmp_path),
                   PYTHONPATH=os.path.join(ROOT, 'src'))
        return subprocess.run([sys.executable, '-m', 'samethread', 'trace', *args], cwd=tmp_path, env=env,
                              capture_output=True, text=True, encoding='utf-8', timeout=30)

    out = run('app.py')
    assert out.returncode == 0, out.stderr
    assert '1 edit' in out.stdout and 'Fix login' in out.stdout and '[abc123]' in out.stdout
    assert [h['tid'] for h in json.loads(run('app.py', '--json').stdout)] == ['abc123']
    assert 'No chats touched' in run('missing.py').stdout
    assert run('app.py', '--agent', 'nobody').returncode != 0
