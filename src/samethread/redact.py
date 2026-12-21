"""Secret redaction: credentials in a chat are masked before hop stores the chat or copies it into other agents.

Only an agent's own original session keeps the real value; hop's thread store, every mirror it
writes and the TUI's search index see `[REDACTED:<kind>]` instead.
"""
import re

# Bump when PATTERNS change, so the next sync re-scrubs stored threads and rewrites mirrors.
REDACT_VERSION = 2

PATTERNS = [
    ('private-key', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----', re.S)),
    ('anthropic', re.compile(r'\bsk-ant-[A-Za-z0-9_-]{20,}')),
    ('openai', re.compile(r'\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}')),
    ('github', re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})')),
    # The base64 lookbehind keeps these from firing inside inline images and other encoded blobs.
    ('aws', re.compile(r'(?<![A-Za-z0-9+/])(?:AKIA|ASIA)[0-9A-Z]{16}\b')),
    ('slack', re.compile(r'\bxox[abposr]-[A-Za-z0-9-]{10,}')),
    ('google', re.compile(r'(?<![A-Za-z0-9+/])AIza[0-9A-Za-z_-]{35}')),
    ('stripe', re.compile(r'\b[rs]k_live_[0-9A-Za-z]{20,}')),
    ('telegram', re.compile(r'(?<![0-9])[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])')),
]

# NAME=value / NAME: value where NAME says it holds a secret. The value must look like a
# credential (16+ token characters with a letter and a digit), so `token = get_token()` survives.
ASSIGNMENT = re.compile(
    r'(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|ACCESS[_-]?KEY)[A-Z0-9_]*)'
    r'(["\']?\s*[=:]\s*["\']?)(?!~?/|\./)([A-Za-z0-9_\-.+=/]{16,})')
# Names that point at a secret rather than hold one.
NOT_A_SECRET = ('_FILE', '_PATH', '_URL', '_DIR', '_NAME', '_LIMIT', '_COUNT', '_TYPE')


def mask(kind):
    return f'[REDACTED:{kind}]'


def assignment(m):
    name, value = m.group(1), m.group(3)
    if name.upper().endswith(NOT_A_SECRET):
        return m.group(0)
    if not (re.search(r'[A-Za-z]', value) and re.search(r'[0-9]', value)):
        return m.group(0)
    return f'{m.group(1)}{m.group(2)}{mask("secret")}'


def redact(text):
    """`text` with every credential-shaped string masked. Idempotent."""
    if not text:
        return text
    for kind, pattern in PATTERNS:
        text = pattern.sub(mask(kind), text)
    return ASSIGNMENT.sub(assignment, text)


def redact_elements(els):
    """Elements with their text redacted, and whether anything changed. Ids are kept, so sync state holds."""
    out, changed = [], False
    for e in els:
        text = redact(e.get('text'))
        if text != e.get('text'):
            changed = True
            e = {**e, 'text': text}
        out.append(e)
    return out, changed
