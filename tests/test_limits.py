"""Usage limits: hop notices when an agent hits its limit and remembers when it resets."""
import datetime as dt
import json
import os
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix='hop-limits-')
os.environ.update(HOP_HOME=os.path.join(TMP, 'hop'), HOME=TMP, USERPROFILE=TMP)

from samethread import core, limits, sync  # noqa: E402
from samethread.agents import claude  # noqa: E402

CFG = dict(core.DEFAULT_CONFIG)
HOUR = 3600000


def tz_or_skip(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # Windows without the tzdata package
        raise unittest.SkipTest(f'time zone {name} is not available')


def at(tz, *args):
    return int(dt.datetime(*args, tzinfo=tz).timestamp() * 1000)


class ResetParsing(unittest.TestCase):
    def test_reset_later_the_same_day(self):
        tz = tz_or_skip('Asia/Jakarta')
        hit = at(tz, 2026, 11, 30, 10, 0)
        msg = "You've hit your session limit · resets 1:10pm (Asia/Jakarta)"
        self.assertEqual(limits.reset_ms(msg, hit), at(tz, 2026, 11, 30, 13, 10))

    def test_reset_rolls_over_to_the_next_day(self):
        tz = tz_or_skip('Asia/Jakarta')
        hit = at(tz, 2026, 11, 30, 22, 0)
        msg = "You've hit your session limit · resets 3am (Asia/Jakarta)"
        self.assertEqual(limits.reset_ms(msg, hit), at(tz, 2026, 12, 1, 3, 0))

    def test_reset_with_a_date(self):
        tz = tz_or_skip('Asia/Jakarta')
        hit = at(tz, 2026, 11, 30, 22, 0)
        msg = "You've hit your weekly limit · resets Dec 3, 4:40pm (Asia/Jakarta)"
        self.assertEqual(limits.reset_ms(msg, hit), at(tz, 2026, 12, 3, 16, 40))

    def test_legacy_epoch_format(self):
        self.assertEqual(limits.reset_ms('Claude AI usage limit reached|1796000000', 1795990000000), 1796000000000)

    def test_unparseable_reset_falls_back_to_a_default_cooldown(self):
        self.assertEqual(limits.reset_ms("You've hit your limit", 1000), 1000 + limits.DEFAULT_COOLDOWN_MS)

    def test_only_real_limit_messages_count(self):
        self.assertTrue(limits.is_limit("You've hit your session limit · resets 3am (Asia/Jakarta)"))
        self.assertTrue(limits.is_limit('Claude AI usage limit reached|1796000000'))
        self.assertTrue(limits.is_limit('Model quota exhausted. Try again in 2h 30m'))
        self.assertTrue(limits.is_limit('Rate limit exceeded, retry after 45 minutes'))
        self.assertFalse(limits.is_limit('API Error: Server is temporarily limiting requests (not your usage limit)'))
        self.assertFalse(limits.is_limit('Not logged in · Please run /login'))

    def test_relative_reset_duration_parsing(self):
        self.assertEqual(limits.reset_ms('Quota exceeded. Try again in 2h 30m', 1000), 1000 + (2 * 3600 + 30 * 60) * 1000)
        self.assertEqual(limits.reset_ms('Quota exceeded. Try again in 2h30m', 1000), 1000 + (2 * 3600 + 30 * 60) * 1000)
        self.assertEqual(limits.reset_ms('Rate limit reached, resets in 45 minutes', 5000), 5000 + 45 * 60 * 1000)
        # Word prefixes like month/ms/Dec must not be misparsed as m/d units
        self.assertEqual(limits.reset_ms('Quota exceeded. Resets in 1 month', 1000), 1000 + limits.DEFAULT_COOLDOWN_MS)
        self.assertEqual(limits.reset_ms('Rate limit exceeded. Try again in 500ms', 1000), 1000 + limits.DEFAULT_COOLDOWN_MS)
        self.assertEqual(limits.reset_ms('Quota exceeded. Available after 10 Dec', 1000), 1000 + limits.DEFAULT_COOLDOWN_MS)


class Merging(unittest.TestCase):
    def test_latest_hit_wins_and_a_later_reply_clears_it(self):
        merged = limits.merge({}, 'cc', {'hit': 10, 'resets': 100, 'ok': 5})
        merged = limits.merge(merged, 'cc', {'hit': 8, 'resets': 50, 'ok': 0})
        self.assertEqual(merged['cc'], {'hit': 10, 'resets': 100, 'ok': 5})
        self.assertTrue(limits.is_limited(merged['cc'], now=20))
        self.assertFalse(limits.is_limited(merged['cc'], now=100))

        merged = limits.merge(merged, 'cc', {'hit': 0, 'resets': 0, 'ok': 12})
        self.assertFalse(limits.is_limited(merged['cc'], now=20))

    def test_merge_does_not_mutate_its_input(self):
        stored = {'cc': {'hit': 1, 'resets': 2, 'ok': 0}}
        limits.merge(stored, 'cc', {'hit': 5, 'resets': 9, 'ok': 0})
        self.assertEqual(stored, {'cc': {'hit': 1, 'resets': 2, 'ok': 0}})


class ClaudeLimitsThroughSync(unittest.TestCase):
    def write_session(self, sid, records):
        work = os.path.join(TMP, 'work-' + sid)
        os.makedirs(work, exist_ok=True)
        path = os.path.join(claude.PROJECTS, claude.slug(work), sid + '.jsonl')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        parent = None
        with open(path, 'w', encoding='utf-8') as f:
            for i, (kind, text, ts, extra) in enumerate(records):
                uid = f'{sid}-{i}'
                extra = dict(extra)
                model = extra.pop('model', 'claude-opus-5-5')
                rec = {'type': kind, 'uuid': uid, 'parentUuid': parent, 'sessionId': sid, 'cwd': work,
                       'entrypoint': 'cli', 'isSidechain': False, 'timestamp': core.ms_iso(ts),
                       'message': {'role': kind, 'content': [{'type': 'text', 'text': text}]}, **extra}
                if kind == 'assistant':
                    rec['message'].update(id='msg_' + uid, model=model)
                f.write(json.dumps(rec) + '\n')
                parent = uid
        return path

    def limit_record(self, ts, text):
        return ('assistant', text, ts, {'isApiErrorMessage': True, 'model': '<synthetic>'})

    def setUp(self):
        if os.path.exists(limits.LIMITS_PATH):
            os.remove(limits.LIMITS_PATH)

    def test_limit_hit_is_recorded_and_not_mirrored_as_a_message(self):
        now = core.now_ms()
        self.write_session('lim-1', [
            ('user', 'fix the flaky test', now - 2000, {}),
            self.limit_record(now - 1000, f'Claude AI usage limit reached|{(now + 2 * HOUR) // 1000}'),
        ])
        sync.Sync(dict(CFG, targets=[])).run()
        stored = core.read_json(limits.LIMITS_PATH, {})
        self.assertEqual(stored['cc']['hit'], core.iso_ms(core.ms_iso(now - 1000)))
        self.assertEqual(stored['cc']['resets'], (now + 2 * HOUR) // 1000 * 1000)
        self.assertTrue(limits.is_limited(stored['cc'], now=now))

    def test_a_reply_after_the_limit_clears_it(self):
        now = core.now_ms()
        self.write_session('lim-2', [
            ('user', 'fix the flaky test', now - 3000, {}),
            self.limit_record(now - 2000, f'Claude AI usage limit reached|{(now + 2 * HOUR) // 1000}'),
            ('user', 'try again', now - 1000, {}),
            ('assistant', 'fixed it', now - 500, {}),
        ])
        sync.Sync(dict(CFG, targets=[])).run()
        self.assertFalse(limits.is_limited(core.read_json(limits.LIMITS_PATH, {})['cc'], now=now))


class PickNextAgent(unittest.TestCase):
    def test_skips_current_head_and_capped_agents(self):
        stored = {
            'cc': {'hit': 10, 'resets': 500, 'ok': 0},
            'codex': {'hit': 20, 'resets': 400, 'ok': 0},
        }
        target, all_capped = limits.pick_next_agent(
            ['cc', 'codex', 'agy'], exclude='cc', stored=stored, now=100,
        )
        self.assertEqual((target, all_capped), ('agy', False))

    def test_respects_preferred_order_and_ignores_uninstalled(self):
        target, all_capped = limits.pick_next_agent(
            ['cc', 'codex', 'cursor', 'agy'],
            exclude='cc',
            preferred=['kimi', 'agy', 'codex'],
            stored={},
            now=100,
        )
        self.assertEqual((target, all_capped), ('agy', False))

    def test_all_capped_picks_earliest_reset(self):
        stored = {
            'codex': {'hit': 10, 'resets': 900, 'ok': 0},
            'agy': {'hit': 10, 'resets': 300, 'ok': 0},
            'cursor': {'hit': 10, 'resets': 600, 'ok': 0},
        }
        target, all_capped = limits.pick_next_agent(
            ['cc', 'codex', 'agy', 'cursor'], exclude='cc', stored=stored, now=100,
        )
        self.assertEqual((target, all_capped), ('agy', True))

    def test_returns_none_when_no_other_agent_installed(self):
        self.assertEqual(
            limits.pick_next_agent(['cc'], exclude='cc', stored={}, now=100),
            (None, False),
        )


class HopNextCli(unittest.TestCase):
    def setUp(self):
        if os.path.exists(limits.LIMITS_PATH):
            os.remove(limits.LIMITS_PATH)
        os.makedirs(core.THREAD_DIR, exist_ok=True)
        for f in os.listdir(core.THREAD_DIR):
            os.remove(os.path.join(core.THREAD_DIR, f))

    def _write_thread(self, tid, head, cwd, updated=1000):
        tool = head.split(':', 1)[0]
        th = {
            'tid': tid, 'origin': head, 'head': head, 'base_title': 'Fix flaky test',
            'cwd': cwd, 'created': updated - 10, 'updated': updated,
            'elements': [{'id': '1', 'role': 'user', 'author': tool, 'kind': 'msg', 'text': 'hi', 'ts': updated}],
            'copies': {}, 'suppressed': [],
        }
        core.write_json(os.path.join(core.THREAD_DIR, tid + '.json'), th)
        return th

    def test_dry_run_skips_sync_and_respects_fallback_order(self):
        import argparse
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from samethread import cli

        cwd = os.getcwd()
        self._write_thread('tid123', 'cc:session-abc', cwd)
        core.write_json(core.CONFIG_PATH, {**core.DEFAULT_CONFIG, 'fallback_order': ['Antigravity', 'codex']})
        core.write_json(limits.LIMITS_PATH, {'cc': {'hit': 10, 'resets': core.now_ms() + HOUR, 'ok': 0}})

        args = argparse.Namespace(query=None, all=False, handoff=False, no_sync=False, dry_run=True)
        fake_agents = {k: mock.Mock(detect=mock.Mock(return_value=k in ('cc', 'codex', 'agy')))
                       for k in cli.AGENTS}
        buf = io.StringIO()
        with mock.patch.object(cli, 'AGENTS', fake_agents), \
             mock.patch.object(cli, 'locked_sync') as m_sync, \
             mock.patch.object(cli, 'resume_thread') as m_resume, \
             redirect_stdout(buf):
            cli.cmd_next(args)

        m_sync.assert_not_called()
        m_resume.assert_not_called()
        self.assertIn('Claude -> Agy', buf.getvalue())

    def test_launches_uncapped_agent_after_sync(self):
        import argparse
        from unittest import mock
        from samethread import cli

        cwd = os.getcwd()
        th = self._write_thread('tid456', 'cc', cwd)
        core.write_json(core.CONFIG_PATH, dict(core.DEFAULT_CONFIG))
        core.write_json(limits.LIMITS_PATH, {'codex': {'hit': 10, 'resets': core.now_ms() + HOUR, 'ok': 0}})

        args = argparse.Namespace(query=None, all=False, handoff=True, no_sync=False, dry_run=False,
                                  auto=True, agent=None, model='Gemini Neon', effort='high')
        fake_agents = {k: mock.Mock(detect=mock.Mock(return_value=k in ('cc', 'codex', 'agy')),
                                    efforts=cli.AGENTS[k].efforts, name=cli.AGENTS[k].name)
                       for k in cli.AGENTS}
        with mock.patch.object(cli, 'AGENTS', fake_agents), \
             mock.patch.object(cli, 'locked_sync') as m_sync, \
             mock.patch.object(cli, 'resume_thread') as m_resume:
            cli.cmd_next(args)

        m_sync.assert_called_once()
        m_resume.assert_called_once_with('agy', th, handoff=True, model='Gemini Neon', effort='high')

    def test_cli_effort_validation_rejects_unsupported_level_or_agent(self):
        from samethread import cli

        th = self._write_thread('tid-eff', 'agy:c1', os.getcwd())
        with self.assertRaises(SystemExit) as ctx:
            cli.choose_next_plan(th, [('codex', None)], dict(core.DEFAULT_CONFIG),
                                 agent_key='codex', effort='max', interactive=False)
        self.assertIn('Invalid effort', str(ctx.exception))

        with self.assertRaises(SystemExit) as ctx2:
            cli.choose_next_plan(th, [('cursor', None)], dict(core.DEFAULT_CONFIG),
                                 agent_key='cursor', effort='high', interactive=False)
        self.assertIn('does not support --effort', str(ctx2.exception))

    def test_explicit_head_agent_still_reports_limited_status(self):
        from samethread import cli

        th = self._write_thread('tid-head', 'cc:s1', os.getcwd())
        core.write_json(limits.LIMITS_PATH, {'cc': {'hit': 10, 'resets': core.now_ms() + HOUR, 'ok': 0}})
        target, _, _, is_capped = cli.choose_next_plan(
            th, [('codex', None)], dict(core.DEFAULT_CONFIG), agent_key='cc', interactive=False,
        )
        self.assertEqual((target, is_capped), ('cc', True))

    def test_exits_when_only_current_agent_installed(self):
        import argparse
        from unittest import mock
        from samethread import cli

        self._write_thread('tid789', 'cc:sess-1', os.getcwd())
        args = argparse.Namespace(query=None, all=False, handoff=False, no_sync=True, dry_run=True,
                                  auto=False, agent=None, model=None, effort=None)
        fake_agents = {k: mock.Mock(detect=mock.Mock(return_value=(k == 'cc'))) for k in cli.AGENTS}
        with mock.patch.object(cli, 'AGENTS', fake_agents):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_next(args)
        self.assertIn('No other installed agent', str(ctx.exception))

    def test_interactive_chooser_selects_harness_model_and_effort(self):
        import io
        from contextlib import redirect_stdout
        from samethread import cli

        th = self._write_thread('tid-agy', 'agy:conv-1', os.getcwd())
        ranked = [('cc', None), ('codex', None)]
        answers = iter(['2', '1', '3'])  # pick Codex, gpt-5.4, high
        buf = io.StringIO()
        with redirect_stdout(buf):
            target, model, effort, capped = cli.choose_next_plan(
                th, ranked, dict(core.DEFAULT_CONFIG), interactive=True, input_fn=lambda _: next(answers),
            )
        self.assertEqual((target, model, effort, capped), ('codex', 'gpt-5.4', 'high', False))

    def test_interactive_chooser_defaults_on_enter_and_supports_custom_model(self):
        import io
        from contextlib import redirect_stdout
        from samethread import cli

        th = self._write_thread('tid-agy2', 'agy:conv-2', os.getcwd())
        ranked = [('cc', None), ('codex', None)]
        answers = iter(['', 'claude-opus-4-6', ''])
        buf = io.StringIO()
        with redirect_stdout(buf):
            target, model, effort, capped = cli.choose_next_plan(
                th, ranked, dict(core.DEFAULT_CONFIG), interactive=True, input_fn=lambda _: next(answers),
            )
        self.assertEqual((target, model, effort, capped), ('cc', 'claude-opus-4-6', None, False))


class MultiAgentLimitsAndOptions(unittest.TestCase):
    def test_codex_read_detects_rate_limit_event_and_token_count(self):
        from samethread.agents.codex import Codex

        now = core.now_ms()
        p = os.path.join(TMP, 'codex-lim.jsonl')
        reset_sec = (now + 2 * HOUR) // 1000
        records = [
            {'type': 'session_meta', 'timestamp': core.ms_iso(now - 3000), 'payload': {'cwd': TMP}},
            {'type': 'event_msg', 'timestamp': core.ms_iso(now - 2000),
             'payload': {'type': 'token_count', 'rate_limits': {'primary': {'used_percent': 100, 'resets_at': reset_sec}}}},
        ]
        with open(p, 'w', encoding='utf-8') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')
        s = {'path': p}
        Codex().read(s, CFG)
        self.assertTrue(limits.is_limited(s['usage'], now=now))
        self.assertEqual(s['usage']['resets'], reset_sec * 1000)

    def test_codex_hop_mirror_does_not_clear_active_limit(self):
        from samethread.agents.codex import Codex

        now = core.now_ms()
        p = os.path.join(TMP, 'codex-hop-mirror.jsonl')
        records = [
            {'type': 'session_meta', 'timestamp': core.ms_iso(now - 3000),
             'payload': {'cwd': TMP, 'originator': core.HOP_ORIGIN}},
            {'type': 'response_item', 'timestamp': core.ms_iso(now - 1000),
             'payload': {'type': 'message', 'role': 'assistant',
                         'content': [{'type': 'output_text', 'text': 'mirrored reply from claude'}]}},
        ]
        with open(p, 'w', encoding='utf-8') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')
        s = {'path': p}
        Codex().read(s, CFG)
        self.assertNotIn('usage', s)

    def test_antigravity_tool_error_and_non_string_error_do_not_cap_or_crash(self):
        from samethread.agents.antigravity import Antigravity

        now = core.now_ms()
        p = os.path.join(TMP, 'agy-tool-err.jsonl')
        records = [
            {'type': 'USER_INPUT', 'step_index': 0, 'created_at': core.ms_iso(now - 3000),
             'content': '<USER_REQUEST>call github api</USER_REQUEST>'},
            {'type': 'TOOL_RESULT', 'source': 'MODEL', 'step_index': 1, 'created_at': core.ms_iso(now - 2000),
             'error': 'GitHub API rate limit exceeded'},
            {'type': 'TOOL_RESULT', 'source': 'MODEL', 'step_index': 2, 'created_at': core.ms_iso(now - 1500),
             'error': {'code': 429, 'msg': 'structured error'}},
            {'type': 'PLANNER_RESPONSE', 'step_index': 3, 'created_at': core.ms_iso(now - 1000),
             'content': 'Mirrored reply', 'hop': True},
        ]
        with open(p, 'w', encoding='utf-8') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')
        s = {'path': p}
        els = Antigravity().read(s, CFG)
        self.assertEqual(len(els), 4)
        self.assertNotIn('usage', s)

    def test_antigravity_read_detects_quota_error(self):
        from samethread.agents.antigravity import Antigravity

        now = core.now_ms()
        p = os.path.join(TMP, 'agy-lim.jsonl')
        records = [
            {'type': 'USER_INPUT', 'step_index': 0, 'created_at': core.ms_iso(now - 2000),
             'content': '<USER_REQUEST>hello</USER_REQUEST>'},
            {'type': 'ERROR', 'step_index': 1, 'created_at': core.ms_iso(now - 1000),
             'error': 'Model quota exhausted. Try again in 2h 0m'},
        ]
        with open(p, 'w', encoding='utf-8') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')
        s = {'path': p}
        els = Antigravity().read(s, CFG)
        self.assertEqual(len(els), 1)
        self.assertTrue(limits.is_limited(s['usage'], now=now))

    def test_cursor_read_detects_rate_limit_error(self):
        from samethread.agents.cursor import Cursor

        now = core.now_ms()
        p = os.path.join(TMP, 'cursor-lim.jsonl')
        records = [
            {'id': '1', 'role': 'user', 'content': 'hi', 'timestamp': core.ms_iso(now - 2000)},
            {'id': '2', 'role': 'assistant', 'isError': True,
             'content': 'Rate limit exceeded, retry after 30 minutes', 'timestamp': core.ms_iso(now - 1000)},
        ]
        with open(p, 'w', encoding='utf-8') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')
        s = {'id': 'c1', 'path': p}
        Cursor().read(s, CFG)
        self.assertTrue(limits.is_limited(s['usage'], now=now))

    def test_with_options_formats_model_and_effort_per_harness(self):
        from samethread.agents import AGENTS

        self.assertEqual(
            AGENTS['cc'].with_options(AGENTS['cc'].resume_cmd('s1'), model='opus', effort='high'),
            ['claude', '--model', 'opus', '--effort', 'high', '--resume', 's1'],
        )
        self.assertEqual(
            AGENTS['codex'].with_options(AGENTS['codex'].resume_cmd('s1'), model='gpt-5.4', effort='xhigh'),
            ['codex', 'resume', '-m', 'gpt-5.4', '-c', 'model_reasoning_effort="xhigh"', 's1'],
        )
        self.assertEqual(
            AGENTS['agy'].with_options(AGENTS['agy'].resume_cmd('s1'), model='Gemini Neon', effort='max'),
            ['agy', '--model', 'Gemini Neon', '--effort', 'max', '--dangerously-skip-permissions', '--conversation', 's1'],
        )
        self.assertEqual(
            AGENTS['oc'].with_options(AGENTS['oc'].resume_cmd('s1'), model='anthropic/claude-opus'),
            ['opencode', '-m', 'anthropic/claude-opus', '-s', 's1'],
        )


if __name__ == '__main__':
    unittest.main()
