import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix='hop-test-')
os.environ.update(HOP_HOME=os.path.join(TMP, 'hop'), HOME=TMP, USERPROFILE=TMP, CODEX_HOME=os.path.join(TMP, '.codex'))

from samethread import core, sync  # noqa: E402
from samethread.agents import AGENTS, NAMES, resolve  # noqa: E402

CFG = dict(core.DEFAULT_CONFIG)


def thread(elements):
    th = sync.new_thread('agy:x', 'Auth refactor', os.getcwd())
    th['elements'] = elements
    return th


def e(id_, role, text, author='agy', kind='msg', ts=1790000000000):
    return dict(core.el(id_, role, text, ts, kind), author=author)


class Helpers(unittest.TestCase):
    def test_iso_ms_handles_every_timestamp_shape(self):
        self.assertEqual(core.iso_ms('2026-09-22T04:18:45Z'), 1790050725000)
        self.assertEqual(core.iso_ms('2026-09-23 05:42:48.2564+00:00'), core.iso_ms('2026-09-23T05:42:48.256400Z'))
        self.assertEqual(core.iso_ms(1790050725000), 1790050725000)
        self.assertEqual(core.iso_ms('garbage'), 0)

    def test_compact_json_matches_json_stringify(self):
        self.assertEqual(core.dumps({'subtype': 'custom_title', 'n': 1}), '{"subtype":"custom_title","n":1}')

    def test_titles_drop_old_tags_and_fall_back_to_first_prompt(self):
        self.assertEqual(sync.clean_title('Fix login (Agy+Qwen+Kimi)', []), 'Fix login')
        self.assertEqual(sync.clean_title('New session - 2026-09-23', [e('1', 'user', 'why is CI red?\nmore')]), 'why is CI red?')

    def test_fmt_call_prefers_the_meaningful_argument(self):
        self.assertEqual(core.fmt_call('Bash', {'command': 'ls -la', 'timeout': 5}, CFG), '▸ Bash: ls -la')
        self.assertEqual(core.fmt_call('shell', {'command': ['git', 'status']}, CFG), '▸ shell: git status')

    def test_agent_names_resolve(self):
        self.assertEqual(resolve('claude'), 'cc')
        self.assertEqual(resolve('MiniMax'), 'mmx')
        self.assertEqual(resolve('cursor'), 'cursor')
        self.assertEqual(resolve('grok'), 'grok')
        self.assertEqual(resolve('deepseek'), 'deepseek')
        self.assertEqual(resolve('harmes'), 'hermes')
        self.assertEqual(resolve('openclaw'), 'openclaw')
        self.assertEqual(resolve('aider'), 'aider')
        self.assertEqual(len(NAMES), 15)


class Render(unittest.TestCase):
    def test_merges_turns_and_tags_the_source(self):
        th = thread([e('1', 'user', 'hi'), e('2', 'assistant', 'looking'), e('3', 'tool', '▸ ls'),
                     e('4', 'assistant', 'done'), e('5', 'user', 'thanks', author='kimi')])
        msgs = sync.render(th, CFG)
        self.assertEqual([m['role'] for m in msgs], ['user', 'assistant', 'user'])
        self.assertIn('Agy+Kimi', msgs[0]['text'])
        self.assertEqual(msgs[1]['text'], 'looking\n\n▸ ls\n\ndone')
        self.assertEqual(sync.thread_title(th), 'Auth refactor (Agy+Kimi)')

    def test_starts_from_the_latest_summary(self):
        th = thread([e('1', 'user', 'old'), e('2', 'assistant', 'old reply'),
                     e('3', 'user', 'what happened so far', kind='summary'), e('4', 'user', 'next')])
        msgs = sync.render(th, CFG)
        self.assertNotIn('old reply', ''.join(m['text'] for m in msgs))
        self.assertIn('[Summary of earlier conversation]', msgs[0]['text'])

    def test_drops_oldest_messages_past_the_budget(self):
        els = []
        for i in range(10):
            els += [e(f'u{i}', 'user', 'q' * 100), e(f'a{i}', 'assistant', 'a' * 100)]
        msgs = sync.render(thread(els), dict(CFG, max_chars=500))
        self.assertLessEqual(len(msgs), 7)
        self.assertIn('earlier messages were omitted', msgs[0]['text'])


class RoundTrip(unittest.TestCase):
    """Every writable agent must read back exactly what it wrote, with the tagged title."""

    def roundtrip(self, key, cwd):
        agent = AGENTS[key]
        th = thread([e('1', 'user', 'remember MANGO'), e('2', 'assistant', 'stored')])
        ctx = {'cfg': CFG}
        if key == 'kimi':
            ctx['kimi_bind'] = {'type': 'profile.bind', 'agentId': 'main', 'modelAlias': 'm', 'profileName': 'agent',
                                'thinkingEffort': 'high', 'systemPrompt': '', 'disallowedTools': []}
        res = agent.write(None, cwd, sync.render(th, CFG), 'Auth refactor (Agy)', ctx)
        sessions = agent.list(CFG)
        s = sessions[f'{key}:{res["id"]}']
        els = sync.load(s, CFG)
        self.assertEqual({x['id'] for x in els}, set(res['seen']), key)
        self.assertEqual(els[-1]['text'], 'stored', key)
        self.assertIn('remember MANGO', els[0]['text'], key)
        self.assertTrue(s['is_hop'], key)
        if key != 'oc':
            self.assertEqual(s.get('title') or '', 'Auth refactor (Agy)', key)
        return agent, res

    def test_claude(self):
        agent, res = self.roundtrip('cc', os.getcwd())
        with open(res['path'], encoding='utf-8') as f:
            self.assertIn('"customTitle":"Auth refactor (Agy)"', f.read())  # Claude's tail scan needs compact JSON

    def test_claude_migrates_a_legacy_hop_import_mirror(self):
        agent, res = self.roundtrip('cc', os.getcwd())
        with open(res['path'], encoding='utf-8') as f:
            legacy = f.read().replace('"model":"<synthetic>"', '"model":"hop-import"')
        with open(res['path'], 'w', encoding='utf-8', newline='') as f:
            f.write(legacy)
        os.utime(res['path'], (1_700_000_000, 1_700_000_000))
        self.assertTrue(agent.migrate(res))
        with open(res['path'], encoding='utf-8') as f:
            body = f.read()
        self.assertNotIn('hop-import', body)
        self.assertIn('"model":"<synthetic>"', body)
        self.assertEqual(int(os.path.getmtime(res['path'])), 1_700_000_000)
        s = agent.list(CFG)[f'cc:{res["id"]}']
        sync.load(s, CFG)
        self.assertTrue(s['is_hop'])
        self.assertFalse(agent.migrate(res))

    def test_codex(self):
        self.roundtrip('codex', os.getcwd())

    def test_qwen(self):
        _, res = self.roundtrip('qwen', os.getcwd())
        with open(res['path'], encoding='utf-8') as f:
            self.assertIn('"subtype":"custom_title"', f.read())  # Qwen greps for this exact string

    def test_pi(self):
        self.roundtrip('pi', os.getcwd())

    def test_kimi(self):
        os.makedirs(os.path.join(TMP, '.kimi-code'), exist_ok=True)
        self.roundtrip('kimi', os.getcwd())


    def test_claude_detects_a_continued_mirror(self):
        agent, res = self.roundtrip('cc', os.getcwd())
        with open(res['path'], encoding='utf-8') as f:
            last = [json.loads(line) for line in f if '"uuid"' in line][-1]
        with open(res['path'], 'a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'user', 'uuid': 'u-new', 'parentUuid': last['uuid'], 'sessionId': res['id'],
                                'timestamp': '2026-09-23T06:00:00Z', 'message': {'role': 'user', 'content': 'codeword?'}}) + '\n')
            f.write(json.dumps({'type': 'assistant', 'uuid': 'a-new', 'parentUuid': 'u-new', 'sessionId': res['id'],
                                'timestamp': '2026-09-23T06:00:01Z',
                                'message': {'role': 'assistant', 'content': [
                                    {'type': 'thinking', 'thinking': '', 'signature': 'x'},
                                    {'type': 'text', 'text': 'MANGO'}]}}) + '\n')
        s = agent.list(CFG)[f'cc:{res["id"]}']
        new = [x for x in sync.load(s, CFG) if x['id'] not in set(res['seen'])]
        self.assertEqual([(x['role'], x['text']) for x in new], [('user', 'codeword?'), ('assistant', 'MANGO')])


class Antigravity(unittest.TestCase):
    def test_reads_transcript_steps(self):
        path = os.path.join(TMP, 'transcript_full.jsonl')
        steps = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': '2026-09-22T04:18:45Z',
             'content': '<USER_REQUEST>\nfix the build\n</USER_REQUEST>\n<ADDITIONAL_METADATA>t</ADDITIONAL_METADATA>'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'Checking.',
             'thinking': 'hidden', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'npm test'}}]},
            {'step_index': 2, 'type': 'RUN_COMMAND', 'source': 'MODEL',
             'content': 'Created At: x\nCompleted At: y\n1 failing'},
            {'step_index': 3, 'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM', 'content': 'ignored'},
        ]
        with open(path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(json.dumps(s) for s in steps))
        els = AGENTS['agy'].read({'path': path}, CFG)
        self.assertEqual([(x['role'], x['text']) for x in els], [
            ('user', 'fix the build'), ('assistant', 'Checking.'),
            ('tool', '▸ run_command: npm test'), ('tool', '  ⎿ 1 failing')])


class Regressions(unittest.TestCase):
    def test_kimi_updated_timestamp_is_integer(self):
        s_dir = os.path.join(TMP, '.kimi-code', 'sessions', 'test_session')
        os.makedirs(os.path.join(s_dir, 'agents', 'main'), exist_ok=True)
        idx_path = os.path.join(TMP, '.kimi-code', 'session_index.jsonl')
        wire = os.path.join(s_dir, 'agents', 'main', 'wire.jsonl')
        with open(wire, 'w') as f:
            f.write('')
        with open(idx_path, 'w') as f:
            f.write(json.dumps({'sessionId': 's1', 'sessionDir': s_dir, 'workDir': TMP}) + '\n')
        with open(os.path.join(s_dir, 'state.json'), 'w') as f:
            f.write(json.dumps({'updatedAt': '2026-07-18T13:10:14.672Z', 'title': 'Test'}))

        sessions = AGENTS['kimi'].list(CFG)
        self.assertIn('kimi:s1', sessions)
        self.assertIsInstance(sessions['kimi:s1']['updated'], int)
        mixed = [sessions['kimi:s1'], {'updated': 1790000000000}]
        sorted(mixed, key=lambda s: s['updated'])

    def test_hermes_cli_commands(self):
        agent = AGENTS['hermes']
        cmd = agent.resume_cmd('test-session')
        self.assertIn('--resume', cmd)
        self.assertNotIn('resume', cmd[1:])
        seed = agent.seed_cmd('hello')
        self.assertIn('-q', seed)
        self.assertNotIn('-m', seed)

    def test_on_demand_resume_dict_unpacking(self):
        th = thread([e('1', 'user', 'hello')])
        agent = AGENTS['codex']
        cfg = core.DEFAULT_CONFIG
        res = agent.write(None, th['cwd'], sync.render(th, cfg), sync.thread_title(th), {})
        # Simulating cli.py line 112: unpacking must succeed without ValueError
        sid = res['id']
        seen = res['seen']
        sig = res['sig']
        self.assertTrue(bool(sid and sig))


class RegressionTests(unittest.TestCase):
    def test_el_and_dedup_preserve_turns_when_id_is_none(self):
        e1 = core.el(None, 'user', 'first message', 1000)
        e2 = core.el(None, 'assistant', 'second message', 2000)
        self.assertNotEqual(e1['id'], e2['id'])
        self.assertNotEqual(e1['id'], 'None')
        self.assertNotEqual(e2['id'], 'None')
        deduped = core.dedup([e1, e2])
        self.assertEqual(len(deduped), 2)

    def test_same_path_handles_case_and_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            real_dir = os.path.join(td, "real_dir")
            os.makedirs(real_dir)
            symlink_dir = os.path.join(td, "symlink_dir")
            os.symlink(real_dir, symlink_dir)
            self.assertTrue(core.same_path(real_dir, symlink_dir))
            self.assertTrue(core.same_path(real_dir.upper(), symlink_dir.lower()))

    def test_fork_clears_owned_flag(self):
        s = sync.Sync(CFG)
        th = sync.new_thread('cc:orig', 'Base Thread', os.getcwd())
        th['elements'] = [e('1', 'user', 'prompt'), e('2', 'assistant', 'reply')]
        th['copies']['cc:orig'] = {'owned': True, 'seen': ['1', '2'], 'sig': 's1', 'upto': 2}
        s.threads[th['tid']] = th
        new_elements = [core.el('3', 'user', 'followup', 3000)]
        s.fork(th, 'cc:orig', new_elements, 3000)
        # The diverged fork must have owned=False so clean won't delete the user's active session
        forked_tid = s.idx['copies']['cc:orig']
        forked_thread = s.threads[forked_tid]
        self.assertFalse(forked_thread['copies']['cc:orig']['owned'])

    def test_all_threads_reads_unindexed_threads_from_disk(self):
        from samethread import cli
        unindexed_tid = 'unindexed_test_thread'
        th_data = {
            'tid': unindexed_tid,
            'base_title': 'Unindexed Chat',
            'cwd': os.getcwd(),
            'updated': 123456789,
            'elements': [],
            'copies': {}
        }
        th_path = os.path.join(core.THREAD_DIR, f'{unindexed_tid}.json')
        core.write_json(th_path, th_data)
        try:
            threads = cli.all_threads()
            self.assertTrue(any(t['tid'] == unindexed_tid for t in threads))
        finally:
            if os.path.exists(th_path):
                os.remove(th_path)

    def test_wait_lock_reclaims_stale_pid_without_hanging(self):
        # Create a lockfile with a dead PID (e.g. 99999999)
        os.makedirs(os.path.dirname(core.LOCK_PATH), exist_ok=True)
        with open(core.LOCK_PATH, 'w') as f:
            f.write('99999999')
        # wait_lock should detect the dead PID and acquire lock immediately without waiting 60s
        acquired = sync.wait_lock(seconds=2)
        self.assertTrue(acquired)
        if os.path.exists(core.LOCK_PATH):
            os.remove(core.LOCK_PATH)

    def test_writable_agents_provide_seed_cmd(self):
        for key in ('claude', 'codex', 'opencode', 'qwen', 'kimi', 'pi'):
            agent = AGENTS[resolve(key)]
            cmd = agent.seed_cmd('continue conversation')
            self.assertIsNotNone(cmd, f'Agent {key} returned None for seed_cmd')
            self.assertIsInstance(cmd, list)
            self.assertIn('continue conversation', ' '.join(cmd))

    def test_openhands_seed_cmd_uses_t_flag(self):
        agent = AGENTS['openhands']
        cmd = agent.seed_cmd('continue conversation')
        self.assertIn('-t', cmd)

    def test_adapters_parse_list_content_and_none_id(self):
        # Deepseek, Grok, Hermes, OpenClaw, OpenHands, Cursor, Kimi
        with tempfile.TemporaryDirectory() as td:
            # Test deepseek json format with list content and None id
            ds_path = os.path.join(td, 'deepseek.json')
            with open(ds_path, 'w') as f:
                json.dump({
                    'messages': [
                        {'id': None, 'role': 'user', 'content': [{'type': 'text', 'text': 'hello deepseek'}]},
                        {'id': None, 'role': 'assistant', 'content': [{'type': 'text', 'text': 'reply deepseek'}]}
                    ]
                }, f)
            els = AGENTS['deepseek'].read({'path': ds_path}, CFG)
            self.assertEqual(len(els), 2)
            self.assertEqual(els[0]['text'], 'hello deepseek')
            self.assertEqual(els[1]['text'], 'reply deepseek')
            self.assertNotEqual(els[0]['id'], els[1]['id'])

            # Test kimi with string content in context.append_message
            kimi_path = os.path.join(td, 'kimi_wire.jsonl')
            with open(kimi_path, 'w') as f:
                f.write(json.dumps({
                    'type': 'context.append_message',
                    'time': 1000,
                    'message': {
                        'id': 'm1',
                        'role': 'user',
                        'content': 'kimi prompt string',
                        'origin': {'kind': 'user'}
                    }
                }) + '\n')
            k_els = AGENTS['kimi'].read({'path': kimi_path}, CFG)
            self.assertEqual(len(k_els), 1)
            self.assertEqual(k_els[0]['text'], 'kimi prompt string')

    def test_cmd_list_handles_unknown_agent_key(self):
        from samethread import cli
        import io
        from unittest.mock import patch
        th = thread([e('1', 'user', 'test')])
        th['copies']['unknown_tool:123'] = {'owned': True, 'seen': ['1'], 'sig': 's1', 'upto': 1}
        args = type('Args', (), {'all': True, 'limit': 10})()
        with patch('samethread.cli.scoped', return_value=[th]), patch('sys.stdout', new=io.StringIO()):
            # Must not raise ValueError: list.index(x): x not in list
            cli.cmd_list(args)

    def test_seed_into_agy_builds_handoff_prompt(self):
        from samethread import cli
        from unittest.mock import patch
        th = thread([e('1', 'user', 'fix the login bug', author='cc'), e('2', 'assistant', 'patched auth.py', author='cc')])
        with patch('samethread.cli.launch') as launch:
            cli.seed(AGENTS['agy'], th)
        cmd = launch.call_args[0][0]
        self.assertEqual(cmd[:3], ['agy', '--dangerously-skip-permissions', '-i'])
        self.assertTrue(cmd[3].startswith(f'[hop-handoff:{th["tid"]}]'))
        self.assertIn('fix the login bug', cmd[3])
        self.assertIn('patched auth.py', cmd[3])


class ClaudeAgyRoundTrip(unittest.TestCase):
    """Claude chat -> seeded into agy -> agy adds turns -> back in Claude with those turns."""

    def test_claude_to_agy_and_back(self):
        import sqlite3
        import time
        from unittest.mock import patch
        from samethread import cli
        from samethread.agents import claude
        cfg = dict(CFG, targets=['cc'])
        work = os.path.join(TMP, 'roundtrip')
        os.makedirs(work, exist_ok=True)
        now = core.now_ms()

        # 1. A Claude Code chat.
        sid = '11111111-2222-3333-4444-555555555555'
        cc_path = os.path.join(claude.PROJECTS, claude.slug(work), sid + '.jsonl')
        os.makedirs(os.path.dirname(cc_path), exist_ok=True)
        base = {'isSidechain': False, 'entrypoint': 'cli', 'cwd': work, 'sessionId': sid, 'version': '2.1.0'}
        with open(cc_path, 'w', encoding='utf-8') as f:
            f.write(json.dumps(dict(base, type='user', uuid='u1', parentUuid=None, timestamp=core.ms_iso(now - 5000),
                                    message={'role': 'user', 'content': 'CC-ASK fix the login bug'})) + '\n')
            f.write(json.dumps(dict(base, type='assistant', uuid='a1', parentUuid='u1', timestamp=core.ms_iso(now - 4000),
                                    message={'role': 'assistant', 'content': [{'type': 'text', 'text': 'CC-REPLY patched auth.py'}]})) + '\n')
        sync.Sync(cfg).run()
        th = next(t for t in cli.all_threads() if t['copies'].get('cc:' + sid))

        # 2. Switch to agy: hop seeds a new agy chat with a handoff marker.
        with patch('samethread.cli.launch') as launch:
            cli.seed(AGENTS['agy'], th)
        cmd = launch.call_args[0][0]
        self.assertEqual(cmd[:3], ['agy', '--dangerously-skip-permissions', '-i'])
        self.assertIn('CC-REPLY patched auth.py', cmd[3])

        # 3. agy runs that prompt, then the user keeps going in agy.
        from samethread.agents import antigravity
        cid = 'agy-conv-1'
        logs = os.path.join(antigravity.ROOT, 'brain', cid, '.system_generated', 'logs')
        os.makedirs(logs, exist_ok=True)
        steps = [
            {'step_index': 0, 'type': 'USER_INPUT', 'created_at': core.ms_iso(now), 'content': f'<USER_REQUEST>{cmd[3]}</USER_REQUEST>'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': core.ms_iso(now + 1000), 'content': 'Ready, we were fixing login.'},
            {'step_index': 2, 'type': 'USER_INPUT', 'created_at': core.ms_iso(now + 2000), 'content': '<USER_REQUEST>AGY-ASK add a test</USER_REQUEST>'},
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'created_at': core.ms_iso(now + 3000), 'content': 'AGY-REPLY added test_login.py'},
        ]
        with open(os.path.join(logs, 'transcript_full.jsonl'), 'w', encoding='utf-8') as f:
            f.write('\n'.join(json.dumps(x) for x in steps))
        c = sqlite3.connect(os.path.join(antigravity.ROOT, 'conversation_summaries.db'))
        c.execute('create table if not exists conversation_summaries (conversation_id, title, last_modified_time, '
                  'workspace_uris, parent_conversation_id, nesting_depth)')
        c.execute('insert into conversation_summaries values (?, ?, ?, ?, NULL, 0)',
                  (cid, 'Login fix', core.ms_iso(now + 3000), json.dumps(['file://' + work])))
        c.commit()
        c.close()
        time.sleep(0.01)
        sync.Sync(cfg).run()

        # 4. The agy chat joined the same thread, and Claude got a mirror with agy's turns.
        th = core.read_json(os.path.join(core.THREAD_DIR, th['tid'] + '.json'), None)
        self.assertIn('agy:' + cid, th['copies'])
        texts = [x['text'] for x in th['elements']]
        self.assertIn('AGY-REPLY added test_login.py', texts)
        self.assertFalse(any('[hop-handoff:' in t for t in texts))

        # 5. Switching back to Claude resumes the mirror that holds agy's turns.
        args = type('Args', (), {'agent': 'cc', 'query': th['tid'], 'all': True})()
        with patch('samethread.cli.launch', side_effect=SystemExit) as launch, self.assertRaises(SystemExit):
            cli.cmd_resume(args)
        resumed = launch.call_args[0][0]
        self.assertEqual(resumed[:2], ['claude', '--resume'])
        self.assertNotEqual(resumed[2], sid)
        mirror = th['copies']['cc:' + resumed[2]]
        with open(mirror['path'], encoding='utf-8') as f:
            body = f.read()
        self.assertIn('CC-ASK fix the login bug', body)
        self.assertIn('AGY-REPLY added test_login.py', body)
        self.assertIn('"model":"<synthetic>"', body)

        # 6. A mirror written by an older hop (model "hop-import") is upgraded in place on the next sync.
        with open(mirror['path'], 'w', encoding='utf-8', newline='') as f:
            f.write(body.replace('"model":"<synthetic>"', '"model":"hop-import"'))
        path = os.path.join(core.THREAD_DIR, th['tid'] + '.json')
        legacy = core.read_json(path, None)
        legacy['copies']['cc:' + resumed[2]].pop('fmt', None)
        core.write_json(path, legacy)
        sync.Sync(cfg).run()
        with open(mirror['path'], encoding='utf-8') as f:
            upgraded = f.read()
        self.assertNotIn('hop-import', upgraded)
        self.assertIn('"model":"<synthetic>"', upgraded)
        self.assertEqual(core.read_json(path, None)['copies']['cc:' + resumed[2]]['fmt'], sync.MIRROR_FORMAT)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class StableReleaseRegressions(unittest.TestCase):
    def test_fallback_element_id_is_same_in_every_process(self):
        code = 'from samethread import core; print(core.el(None, "user", "same text", 1000)["id"])'
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src')
        ids = {subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                              env=dict(os.environ, PYTHONPATH=src, PYTHONHASHSEED=seed)).stdout.strip()
               for seed in ('1', '2', '3')}
        self.assertEqual(len(ids), 1, ids)

    def _agy_only_thread(self, cid, text):
        """An agy chat synced with no mirror targets, so Claude has no copy yet."""
        import sqlite3
        from samethread.agents import antigravity
        now = core.now_ms()
        work = os.path.join(TMP, 'w-' + cid)
        os.makedirs(work, exist_ok=True)
        logs = os.path.join(antigravity.ROOT, 'brain', cid, '.system_generated', 'logs')
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, 'transcript_full.jsonl'), 'w', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'created_at': core.ms_iso(now),
                                'content': f'<USER_REQUEST>{text}</USER_REQUEST>'}) + '\n')
            f.write(json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': core.ms_iso(now + 1),
                                'content': 'ok'}) + '\n')
        c = sqlite3.connect(os.path.join(antigravity.ROOT, 'conversation_summaries.db'))
        c.execute('create table if not exists conversation_summaries (conversation_id, title, last_modified_time, '
                  'workspace_uris, parent_conversation_id, nesting_depth)')
        c.execute('insert into conversation_summaries values (?, ?, ?, ?, NULL, 0)',
                  (cid, text, core.ms_iso(now + 1), json.dumps(['file://' + work])))
        c.commit()
        c.close()
        sync.Sync(dict(CFG, targets=[])).run()
        from samethread import cli
        return next(t for t in cli.all_threads() if t['copies'].get('agy:' + cid))

    def test_session_created_by_resume_syncs_new_turns_back(self):
        from unittest.mock import patch
        from samethread import cli
        th = self._agy_only_thread('agy-resume-1', 'RESUME-ORIGIN question')
        args = type('Args', (), {'agent': 'cc', 'query': th['tid'], 'all': True})()
        with patch('samethread.cli.launch', side_effect=SystemExit) as launch, self.assertRaises(SystemExit):
            cli.cmd_resume(args)
        sid = launch.call_args[0][0][2]
        th = core.read_json(os.path.join(core.THREAD_DIR, th['tid'] + '.json'), None)
        cp = th['copies']['cc:' + sid]
        self.assertTrue(os.path.exists(cp['path']))
        self.assertEqual(core.read_json(core.INDEX_PATH, {})['copies']['cc:' + sid], th['tid'])

        with open(cp['path'], encoding='utf-8') as f:
            last = [json.loads(x) for x in f if x.strip() and json.loads(x).get('uuid')][-1]
        with open(cp['path'], 'a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'user', 'uuid': 'typed-in-claude', 'parentUuid': last['uuid'],
                                'sessionId': sid, 'cwd': th['cwd'], 'entrypoint': 'cli', 'isSidechain': False,
                                'timestamp': core.ms_iso(core.now_ms() + 5000),
                                'message': {'role': 'user', 'content': 'TYPED-IN-RESUMED-CLAUDE'}}) + '\n')
        sync.Sync(dict(CFG, targets=['cc'])).run()
        th = core.read_json(os.path.join(core.THREAD_DIR, th['tid'] + '.json'), None)
        self.assertIn('TYPED-IN-RESUMED-CLAUDE', [e['text'] for e in th['elements']])

    def test_missing_original_is_skipped_by_resume_and_restored_if_it_returns(self):
        from unittest.mock import patch
        from samethread import cli
        from samethread.agents import antigravity
        th = self._agy_only_thread('agy-deleted-1', 'DELETED-ORIGIN question')
        brain = os.path.join(antigravity.ROOT, 'brain', 'agy-deleted-1')
        os.rename(brain, brain + '.away')
        sync.Sync(dict(CFG, targets=[])).run()
        th = core.read_json(os.path.join(core.THREAD_DIR, th['tid'] + '.json'), None)
        self.assertTrue(th['copies']['agy:agy-deleted-1'].get('gone'))
        args = type('Args', (), {'agent': 'agy', 'query': th['tid'], 'all': True})()
        with patch('samethread.cli.launch', side_effect=SystemExit) as launch, self.assertRaises(SystemExit):
            cli.cmd_resume(args)
        self.assertNotEqual(launch.call_args[0][0][:2], ['agy', '--conversation'])

        os.rename(brain + '.away', brain)
        sync.Sync(dict(CFG, targets=[])).run()
        th = core.read_json(os.path.join(core.THREAD_DIR, th['tid'] + '.json'), None)
        self.assertNotIn('gone', th['copies']['agy:agy-deleted-1'])

    def test_hop_tui_does_not_pass_subcommand_as_query(self):
        from unittest.mock import patch
        from samethread import cli
        with patch.object(sys, 'argv', ['hop', 'tui']), patch('samethread.cli.shutil.which', return_value='/bin/bun'), \
                patch('samethread.cli.subprocess.call', return_value=1) as call, self.assertRaises(SystemExit):
            cli.main_resume_tui()
        self.assertNotIn('tui', call.call_args[0][0][3:])


if __name__ == '__main__':
    unittest.main()
