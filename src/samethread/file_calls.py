"""Which files a thread's tool calls read or edited, parsed from the `▸ tool: input` lines."""
from __future__ import annotations

import json
import os
import re
from typing import Any

EDIT_TOOLS = {
    'edit', 'multiedit', 'write', 'notebookedit', 'edit_file', 'write_file', 'create_file', 'edit_block', 'patch',
    'replace', 'str_replace', 'search_replace', 'write_to_file', 'replace_file_content', 'multi_replace_file_content',
}
READ_TOOLS = {'read', 'read_file', 'view', 'view_file', 'view_image', 'readmediafile'}
PROMPT_CHARS = 200

_CALL_RE = re.compile(r'▸ (\S+): (.*)')
PATCH_START = '*** Begin Patch'
# A name right before a clip marker may itself be cut short, so it does not count.
PATCH_FILE_RE = re.compile(r'^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$(?!\n\.\.\. \[\d+ chars cut\])', re.M)
_JSON_PATH_RE = re.compile(r'"(?:Path|path|file_path|notebook_path)": ?("(?:[^"\\]|\\.)*")')
_WINDOWS_ABS_RE = re.compile(r'^[A-Za-z]:[\\/]')
_WS_RE = re.compile(r'\s+')
_NOISE_RE = re.compile(r'\[(?:image|request interrupted by user[^\]]*)\]', re.I)
_WORD_RE = re.compile(r"[^\W_]+")
# Agent settings commands, as opposed to skills such as /next-up that say what the chat was for.
CONTROL_COMMANDS = {
    '/chrome', '/clear', '/compact', '/config', '/context', '/cost', '/effort', '/exit', '/fast', '/help', '/ide',
    '/login', '/logout', '/mcp', '/memory', '/model', '/new', '/permissions', '/plugin', '/quit', '/reload-plugins',
    '/restart', '/resume', '/status', '/usage', '/voice',
}
# English and Indonesian words that make up "go on" replies, which say nothing without the turn before them.
GO_ON_WORDS = frozenset(
    'again ahead aja and build continue do done gas go good great it just keep lakukan lanjut lanjutin '
    'lanjutkan kerjakan jalankan let lets go nice next now ok okay oke on please proceed run s sekarang sip sure thanks '
    'that then this try udah with ya yep yes yang'.split())


def absolute(path: str, cwd: str) -> str | None:
    """`path` made absolute against `cwd`, or None when it cannot name one file."""
    path = path.strip()
    if not path or '://' in path:
        return None
    path = os.path.expanduser(path)
    if not os.path.isabs(path) and not _WINDOWS_ABS_RE.match(path):
        if not cwd:
            return None
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


def parse_call(text: str) -> tuple[list[str], bool]:
    """(paths, is_edit) for one tool element; no paths when it is not a file read or edit."""
    m = _CALL_RE.match(text)
    if not m:
        return [], False
    name, value = m.group(1).rsplit('__', 1)[-1].lower(), m.group(2).strip()
    if name == 'apply_patch' or value.startswith(PATCH_START):
        return PATCH_FILE_RE.findall(text), True
    if name not in EDIT_TOOLS and name not in READ_TOOLS:
        return [], False
    if value.startswith('{'):
        found = _JSON_PATH_RE.search(value)
        try:
            value = json.loads(found.group(1)) if found else ''
        except ValueError:
            value = ''
    return ([value] if value else []), name in EDIT_TOOLS


def says_nothing(prompt: str) -> bool:
    """True for a prompt that only makes sense with the turn before it, such as "continue" or "/clear"."""
    text = _NOISE_RE.sub(' ', prompt).strip()
    if text.startswith('/'):
        return text.split()[0].lower() in CONTROL_COMMANDS
    return all(word in GO_ON_WORDS for word in _WORD_RE.findall(text.lower()))


def lost_path(text: str) -> bool:
    """True for a file call whose arguments were clipped in a way that can hide a path."""
    m = _CALL_RE.match(text)
    if m and m.group(2).startswith(PATCH_START):
        return ' chars cut] ...' in text
    return bool(m and m.group(1).lower() in EDIT_TOOLS | READ_TOOLS and m.group(2).startswith('{')
                and not parse_call(text)[0])


def extract_files(th: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per file: read and edit counts, last touch, and the user prompt behind the last edit
    (or behind the last read when the thread never edited the file).

    A prompt that says nothing by itself gives way to the last one that did."""
    cwd = str(th.get('cwd') or '')
    files: dict[str, dict[str, Any]] = {}
    prompt = ''
    for e in th.get('elements') or []:
        if not isinstance(e, dict) or not isinstance(e.get('text'), str):
            continue
        if e.get('role') == 'user' and e.get('kind') != 'summary':
            said = _WS_RE.sub(' ', e['text']).strip()
            if said and (not prompt or not says_nothing(said) or says_nothing(prompt)):
                prompt = said
            continue
        if e.get('role') != 'tool':
            continue
        raw_paths, is_edit = parse_call(e['text'])
        for path in filter(None, (absolute(p, cwd) for p in raw_paths)):
            entry = files.setdefault(path, {'path': path, 'reads': 0, 'edits': 0, 'last_ts': 0, 'edited_ts': 0, 'prompt': ''})
            entry['edits' if is_edit else 'reads'] += 1
            entry['last_ts'] = max(entry['last_ts'], int(e.get('ts') or 0))
            if is_edit:
                entry['edited_ts'] = max(entry['edited_ts'], int(e.get('ts') or 0))
            if is_edit or not entry['edits']:
                entry['prompt'] = prompt if len(prompt) <= PROMPT_CHARS else prompt[:PROMPT_CHARS - 1] + '…'
    updated = int(th.get('updated') or 0)
    return [dict(entry, last_ts=entry['last_ts'] or updated,
                 edited_ts=entry['edited_ts'] or (updated if entry['edits'] else 0)) for entry in files.values()]
