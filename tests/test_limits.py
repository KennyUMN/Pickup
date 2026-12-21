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
        self.assertFalse(limits.is_limit('API Error: Server is temporarily limiting requests (not your usage limit)'))
        self.assertFalse(limits.is_limit('Not logged in · Please run /login'))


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


if __name__ == '__main__':
    unittest.main()
