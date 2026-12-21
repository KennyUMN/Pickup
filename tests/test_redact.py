"""Secret redaction: credentials never reach hop's thread store or the mirrors it writes."""
import json
import os
import sqlite3
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix='hop-redact-')
os.environ.update(HOP_HOME=os.path.join(TMP, 'hop'), HOME=TMP, USERPROFILE=TMP)

from samethread import core, sync  # noqa: E402
from samethread.redact import REDACT_VERSION, redact, redact_elements  # noqa: E402

CFG = dict(core.DEFAULT_CONFIG)
# Built from parts so this file holds no credential-shaped literal.
TG = '8866226789:' + 'AAGjyfaxFVFBDaYHe' + 'x' * 18
GH = 'ghp_' + 'a1B2c3D4e5' * 4
SK = 'sk-proj-' + 'Zx9' * 10
ANT = 'sk-ant-api03-' + 'q7W' * 10
AWS = 'AKIA' + 'ABCDEFGH12345678'
PEM = '-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nabc\n-----END RSA PRIVATE KEY-----'


class Patterns(unittest.TestCase):
    def test_known_token_formats_are_masked(self):
        cases = [
            (f'curl https://api.telegram.org/bot{TG}/sendMessage', '[REDACTED:telegram]'),
            (f'-H "Authorization: token {GH}"', '[REDACTED:github]'),
            (f'Bearer {SK}', '[REDACTED:openai]'),
            (f'x-api-key: {ANT}', '[REDACTED:anthropic]'),
            (f'aws_key = "{AWS}"', '[REDACTED:aws]'),
            (f'aws_access_key_id={AWS}', '[REDACTED:aws]'),
            ('https://maps.googleapis.com/api?key=' + 'AIza' + 'Q' * 35, '[REDACTED:google]'),
            (f'pem = """{PEM}"""', '[REDACTED:private-key]'),
        ]
        for text, mark in cases:
            with self.subTest(mark=mark):
                out = redact(text)
                self.assertIn(mark, out)
                for secret in (TG, GH, SK, ANT, AWS, 'MIIEow'):
                    self.assertNotIn(secret, out)

    def test_named_assignments_keep_the_name(self):
        self.assertEqual(redact('STOCKBIT_ACCESS_TOKEN=eyJhbGciOiJIUzI1NiJ9abc'),
                         'STOCKBIT_ACCESS_TOKEN=[REDACTED:secret]')
        self.assertEqual(redact("JWT_SECRET: 'f00dbabe1234deadbeef'"), "JWT_SECRET: '[REDACTED:secret]'")
        self.assertEqual(redact('{"access_token": "eyJhbGciOiJIUzI1NiJ9abc"}'),
                         '{"access_token": "[REDACTED:secret]"}')
        self.assertEqual(redact("{'password': 'MySuperSecretPassword123'}"),
                         "{'password': '[REDACTED:secret]'}")
        self.assertEqual(redact('CLIENT_SECRET=ab/cd1234ef/5678gh9012'),
                         'CLIENT_SECRET=[REDACTED:secret]')
        self.assertEqual(redact('API_KEY=/usr/local/share/something123'),
                         'API_KEY=/usr/local/share/something123')

    def test_ordinary_code_and_text_survive(self):
        for text in ('token = get_token()', 'max_tokens: 4096', 'TOKEN_FILE=/Users/me/.config/token-cache-2',
                     'API_KEY = os.environ["API_KEY"]', 'commit 1e1a40d fixes the risk-assessment-framework-2026',
                     'SECRET_NAME=production-db-password', 'the task-runner-for-backend-jobs-v2 is up',
                     'data:image/png;base64,iVBOR/' + 'AIza' + 'Q' * 35 + '+Nhsk-' + 'T' * 24):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)

    def test_redaction_is_idempotent(self):
        once = redact(f'TOKEN = "{TG}" and {GH}')
        self.assertEqual(redact(once), once)

    def test_elements_keep_ids_and_report_changes(self):
        els = [core.el('a', 'user', f'my key is {SK}', 1), core.el('b', 'assistant', 'thanks', 2)]
        out, changed = redact_elements(els)
        self.assertTrue(changed)
        self.assertEqual([e['id'] for e in out], ['a', 'b'])
        self.assertNotIn(SK, out[0]['text'])
        self.assertEqual(els[0]['text'], f'my key is {SK}')  # input untouched
        self.assertEqual(redact_elements(out), (out, False))


def agy_session(cid, text):
    """An Antigravity chat whose first message is `text`."""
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
                            'content': 'done'}) + '\n')
    c = sqlite3.connect(os.path.join(antigravity.ROOT, 'conversation_summaries.db'))
    c.execute('create table if not exists conversation_summaries (conversation_id, title, last_modified_time, '
              'workspace_uris, parent_conversation_id, nesting_depth)')
    c.execute('insert into conversation_summaries values (?, ?, ?, ?, NULL, 0)',
              (cid, 'Bot setup', core.ms_iso(now + 1), json.dumps(['file://' + work])))
    c.commit()
    c.close()
    return os.path.join(logs, 'transcript_full.jsonl')


def thread_for(key):
    tid = core.read_json(core.INDEX_PATH, {})['copies'][key]
    return core.read_json(os.path.join(core.THREAD_DIR, tid + '.json'), None)


def mirror_text(th, tool):
    paths = [cp['path'] for k, cp in th['copies'].items() if k.startswith(tool + ':') and cp.get('owned')]
    with open(paths[0], encoding='utf-8') as f:
        return f.read()


class SyncRedaction(unittest.TestCase):
    def test_new_chats_are_stored_and_mirrored_without_secrets(self):
        original = agy_session('agy-red-1', f'send with bot{TG} please')
        sync.Sync(dict(CFG, targets=['cc'])).run()
        th = thread_for('agy:agy-red-1')
        self.assertNotIn(TG, json.dumps(th))
        self.assertIn('[REDACTED:telegram]', th['elements'][0]['text'])
        self.assertNotIn(TG, mirror_text(th, 'cc'))
        with open(original, encoding='utf-8') as f:
            self.assertIn(TG, f.read())  # the agent's own session is left alone

    def test_existing_threads_and_mirrors_are_scrubbed_once(self):
        agy_session('agy-red-2', f'deploy with {GH}')
        sync.Sync(dict(CFG, targets=['cc'], redact_secrets=False)).run()
        idx = core.read_json(core.INDEX_PATH, {})
        idx.pop('redacted', None)
        core.write_json(core.INDEX_PATH, idx)
        th = thread_for('agy:agy-red-2')
        self.assertIn(GH, mirror_text(th, 'cc'))

        stats = sync.Sync(dict(CFG, targets=['cc'])).run()
        th = thread_for('agy:agy-red-2')
        self.assertGreaterEqual(stats['redacted'], 1)
        self.assertNotIn(GH, json.dumps(th))
        self.assertNotIn(GH, mirror_text(th, 'cc'))
        self.assertFalse(any(cp.get('stale') for cp in th['copies'].values()))
        self.assertEqual(core.read_json(core.INDEX_PATH, {})['redacted'], REDACT_VERSION)

        self.assertEqual(sync.Sync(dict(CFG, targets=['cc'])).run()['redacted'], 0)

    def test_opting_out_keeps_text_verbatim(self):
        agy_session('agy-red-3', f'key {SK}')
        sync.Sync(dict(CFG, targets=[], redact_secrets=False)).run()
        self.assertIn(SK, thread_for('agy:agy-red-3')['elements'][0]['text'])


if __name__ == '__main__':
    unittest.main()
