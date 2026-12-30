"""Zero-dependency stdio MCP server exposing Pickup's cross-agent chat archive."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from typing import Any, TextIO

from . import __version__, core, hookkit, search_db
from .agents import AGENTS, codex

DEFAULT_PROTOCOL_VERSION = '2024-11-05'
MCP_SERVER_NAME = 'pickup'
TOML_MARK = '# samethread: MCP server for cross-agent chat search (managed by `hop mcp --install`)'
TOML_BLOCK_RE = re.compile(
    re.escape(TOML_MARK) + r'\n\[mcp_servers\.pickup\]\n(?:(?!\[)[^\n]*\n?)*',
)

TOOLS: list[dict[str, Any]] = [
    {
        'name': 'search_threads',
        'description': (
            'Search across Pickup coding-agent conversations (Claude Code, Codex, Antigravity, '
            'Cursor, Hermes, Kimi, etc.) using SQLite FTS5 full-text search.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': 'Search words or phrase.'},
                'agent': {'type': 'string', 'description': 'Filter by agent key or name (e.g. cc, claude, codex, agy).'},
                'cwd': {'type': 'string', 'description': 'Filter to conversations from this directory path.'},
                'since': {'type': 'string', 'description': 'Only include chats updated since (e.g. 7d, 24h, 2w, or YYYY-MM-DD).'},
                'include_tools': {'type': 'boolean', 'description': 'Also search tool call invocations (excludes raw output dumps).', 'default': False},
                'tools_only': {'type': 'boolean', 'description': 'Search only tool call invocations.', 'default': False},
                'limit': {'type': 'integer', 'description': 'Maximum results (1-50, default 10).', 'default': 10, 'minimum': 1, 'maximum': 50},
            },
            'required': ['query'],
        },
    },
    {
        'name': 'read_thread',
        'description': 'Read messages from a specific Pickup conversation by thread ID (or unique prefix/title).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'tid': {'type': 'string', 'description': 'Thread ID, ID prefix, or title substring.'},
                'last': {'type': 'integer', 'description': 'Number of trailing messages to return (0 for all, default 20).', 'default': 20, 'minimum': 0},
                'include_tools': {'type': 'boolean', 'description': 'Include tool calls and outputs.', 'default': False},
                'max_chars': {'type': 'integer', 'description': 'Maximum total characters of message text (default 20000).', 'default': 20000, 'minimum': 100},
            },
            'required': ['tid'],
        },
    },
    {
        'name': 'list_recent_threads',
        'description': 'List the most recently updated Pickup conversations across all coding agents.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'cwd': {'type': 'string', 'description': 'Filter to conversations from this directory path.'},
                'agent': {'type': 'string', 'description': 'Filter by agent key or name.'},
                'since': {'type': 'string', 'description': 'Only include chats updated since (e.g. 7d, 24h, 2w, or YYYY-MM-DD).'},
                'limit': {'type': 'integer', 'description': 'Maximum results (1-50, default 15).', 'default': 15, 'minimum': 1, 'maximum': 50},
            },
        },
    },
    {
        'name': 'file_history',
        'description': (
            'List the past conversations, across all coding agents, that read or edited a file, with the user '
            'prompt behind each. Use it to learn why a file looks the way it does before changing it.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'File path (absolute is most precise), or the end of one.'},
                'cwd': {'type': 'string', 'description': 'Directory that a relative path starts from.'},
                'edits_only': {'type': 'boolean', 'description': 'Only conversations that edited the file.', 'default': False},
                'agent': {'type': 'string', 'description': 'Filter by agent key or name.'},
                'since': {'type': 'string', 'description': 'Only include touches since (e.g. 7d, 24h, 2w, or YYYY-MM-DD).'},
                'limit': {'type': 'integer', 'description': 'Maximum results (1-50, default 10).', 'default': 10, 'minimum': 1, 'maximum': 50},
            },
            'required': ['path'],
        },
    },
]


def _ok(req_id: Any, result: Any) -> dict[str, Any]:
    return {'jsonrpc': '2.0', 'id': req_id, 'result': result}


def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}}


def _tool_text(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {'content': [{'type': 'text', 'text': text}], 'isError': is_error}


def _clamp_limit(value: Any, default: int) -> int:
    if value is None:
        return default
    return max(1, min(50, int(value)))


def _call_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    db_path: str | None = None,
    thread_dir: str | None = None,
) -> dict[str, Any]:
    try:
        if name == 'search_threads':
            query = arguments.get('query')
            if not isinstance(query, str) or not query.strip():
                return _tool_text('Missing required string argument: query', is_error=True)
            hits = search_db.search(
                query,
                db_path=db_path,
                thread_dir=thread_dir,
                agent=arguments.get('agent') or None,
                cwd=arguments.get('cwd') or None,
                since=arguments.get('since') or None,
                include_tools=bool(arguments.get('include_tools', False)),
                tools_only=bool(arguments.get('tools_only', False)),
                limit=_clamp_limit(arguments.get('limit'), 10),
            )
            return _tool_text({'count': len(hits), 'results': hits})

        if name == 'read_thread':
            tid = arguments.get('tid')
            if not isinstance(tid, str) or not tid.strip():
                return _tool_text('Missing required string argument: tid', is_error=True)
            last = int(arguments.get('last', 20))
            if last < 0:
                return _tool_text('Invalid argument: last must be >= 0', is_error=True)
            max_chars = max(100, int(arguments.get('max_chars', 20000)))
            thread = search_db.read_thread(
                tid.strip(),
                thread_dir=thread_dir,
                last=last,
                include_tools=bool(arguments.get('include_tools', False)),
                max_chars=max_chars,
            )
            if thread is None:
                return _tool_text(f'Thread not found: {tid}', is_error=True)
            return _tool_text(thread)

        if name == 'list_recent_threads':
            items = search_db.list_recent(
                db_path=db_path,
                thread_dir=thread_dir,
                cwd=arguments.get('cwd') or None,
                agent=arguments.get('agent') or None,
                since=arguments.get('since') or None,
                limit=_clamp_limit(arguments.get('limit'), 15),
            )
            return _tool_text({'count': len(items), 'results': items})

        if name == 'file_history':
            path = arguments.get('path')
            if not isinstance(path, str) or not path.strip():
                return _tool_text('Missing required string argument: path', is_error=True)
            hits = search_db.trace_file(
                path,
                db_path=db_path,
                thread_dir=thread_dir,
                cwd=arguments.get('cwd') or None,
                agent=arguments.get('agent') or None,
                since=arguments.get('since') or None,
                edits_only=bool(arguments.get('edits_only', False)),
                limit=_clamp_limit(arguments.get('limit'), 10),
            )
            return _tool_text({'count': len(hits), 'results': hits})

        return _tool_text(f'Unknown tool: {name}', is_error=True)
    except KeyError as e:
        return _tool_text(f'Unknown agent: {e.args[0]}', is_error=True)
    except (TypeError, ValueError) as e:
        return _tool_text(f'Invalid arguments: {e}', is_error=True)


def handle_request(
    msg: Any,
    *,
    db_path: str | None = None,
    thread_dir: str | None = None,
) -> dict[str, Any] | None:
    """Dispatch a single JSON-RPC 2.0 request. Returns None for notifications."""
    if not isinstance(msg, dict):
        return _err(None, -32600, 'Invalid Request')

    method = msg.get('method')
    has_id = 'id' in msg
    req_id = msg.get('id')
    if not has_id or (isinstance(method, str) and method.startswith('notifications/')):
        return None
    if not isinstance(method, str):
        return _err(req_id, -32600, 'Invalid Request')

    params = msg.get('params')
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _err(req_id, -32602, 'Invalid params')

    if method == 'initialize':
        client_ver = params.get('protocolVersion')
        proto = client_ver if isinstance(client_ver, str) and client_ver else DEFAULT_PROTOCOL_VERSION
        return _ok(req_id, {
            'protocolVersion': proto,
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'pickup', 'version': __version__},
        })

    if method == 'ping':
        return _ok(req_id, {})

    if method == 'tools/list':
        return _ok(req_id, {'tools': TOOLS})

    if method == 'tools/call':
        name = params.get('name')
        if not isinstance(name, str) or not name:
            return _err(req_id, -32602, 'Missing tool name')
        arguments = params.get('arguments') or {}
        if not isinstance(arguments, dict):
            return _err(req_id, -32602, 'Tool arguments must be an object')
        return _ok(req_id, _call_tool(name, arguments, db_path=db_path, thread_dir=thread_dir))

    return _err(req_id, -32601, f'Method not found: {method}')


def serve(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    db_path: str | None = None,
    thread_dir: str | None = None,
) -> None:
    """Run the newline-delimited JSON-RPC MCP server loop."""
    core.settings['quiet'] = True
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp: dict[str, Any] | None = _err(None, -32700, 'Parse error')
        else:
            resp = handle_request(msg, db_path=db_path, thread_dir=thread_dir)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False, separators=(',', ':')) + '\n')
            out.flush()


def _load_json_config(path: str) -> tuple[dict[str, Any] | None, str | None]:
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, encoding='utf-8') as f:
            raw = f.read()
    except OSError as e:
        return None, f'skipped: could not read {path} ({e})'
    if not raw.strip():
        return {}, None
    try:
        data = json.loads(raw)
    except ValueError as e:
        return None, f'skipped: invalid JSON ({e})'
    if not isinstance(data, dict):
        return None, 'skipped: config root is not a JSON object'
    return data, None


def _install_json_mcp(
    path: str,
    root_key: str,
    entry: dict[str, Any],
    dry: bool,
    remove: bool,
) -> str:
    data, err = _load_json_config(path)
    if err is not None or data is None:
        return err or 'skipped: invalid JSON'
    servers = data.get(root_key)
    if remove:
        if not isinstance(servers, dict) or MCP_SERVER_NAME not in servers:
            return 'nothing to remove'
        del servers[MCP_SERVER_NAME]
        hookkit.save(path, data, dry)
        return f'removed ({path})' if not dry else f'would remove ({path})'
    if servers is None:
        servers = {}
        data[root_key] = servers
    elif not isinstance(servers, dict):
        return f'skipped: "{root_key}" is not a JSON object'
    if servers.get(MCP_SERVER_NAME) == entry:
        return 'already installed'
    servers[MCP_SERVER_NAME] = entry
    hookkit.save(path, data, dry)
    return f'installed ({path})' if not dry else f'would install ({path})'


def _install_codex_mcp(path: str, python_cmd: str, dry: bool, remove: bool) -> str:
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as f:
                text = f.read()
        except OSError as e:
            return f'skipped: could not read {path} ({e})'
    else:
        text = ''

    if remove:
        new_text = TOML_BLOCK_RE.sub('', text)
        if new_text == text:
            return 'nothing to remove'
        if dry:
            print(f'  [dry-run] would remove [mcp_servers.{MCP_SERVER_NAME}] from {path}')
            return f'would remove ({path})'
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(new_text.rstrip() + '\n' if new_text.strip() else '')
        return f'removed ({path})'

    if TOML_MARK in text:
        return 'already installed'
    if re.search(r'^\[mcp_servers\.pickup\]\s*$', text, re.M):
        return 'skipped: [mcp_servers.pickup] already configured'
    block = (
        f'{TOML_MARK}\n'
        f'[mcp_servers.{MCP_SERVER_NAME}]\n'
        f'command = {json.dumps(python_cmd)}\n'
        f'args = ["-m", "samethread", "mcp"]\n'
    )
    if dry:
        print(f'  [dry-run] would add [mcp_servers.{MCP_SERVER_NAME}] to {path}')
        return f'would install ({path})'
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    if text and not os.path.exists(path + '.samethread.bak'):
        shutil.copy2(path, path + '.samethread.bak')
    sep = '' if not text else ('\n' if text.endswith('\n\n') else ('\n' if text.endswith('\n') else '\n\n'))
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text + sep + block)
    return f'installed ({path})'


def _default_mcp_targets(python_cmd: str) -> list[tuple[str, str, str, str, str | None, Any]]:
    args = ['-m', 'samethread', 'mcp']
    return [
        ('cc', 'Claude', 'json', os.path.join(core.HOME, '.claude.json'), 'mcpServers',
         {'type': 'stdio', 'command': python_cmd, 'args': args}),
        ('codex', 'Codex', 'toml', os.path.join(codex.home(), 'config.toml'), None, python_cmd),
        ('cursor', 'Cursor', 'json', os.path.join(core.HOME, '.cursor', 'mcp.json'), 'mcpServers',
         {'command': python_cmd, 'args': args}),
        ('agy', 'Agy', 'json', os.path.join(core.HOME, '.gemini', 'settings.json'), 'mcpServers',
         {'command': python_cmd, 'args': args}),
        ('oc', 'OpenCode', 'json', os.path.join(core.HOME, '.config', 'opencode', 'opencode.json'), 'mcp',
         {'type': 'local', 'command': [python_cmd, *args], 'enabled': True}),
    ]


def install_mcp(
    dry: bool = False,
    remove: bool = False,
    *,
    targets_override: list[tuple[str, str, str, str, str | None, Any]] | None = None,
) -> list[tuple[str, str]]:
    """Register or remove Pickup's stdio MCP server across installed coding agents."""
    python_cmd = hookkit.bare_python().replace('\\', '/')
    specs = targets_override if targets_override is not None else _default_mcp_targets(python_cmd)
    results: list[tuple[str, str]] = []
    for key, name, kind, path, root_key, payload in specs:
        if targets_override is None and (key not in AGENTS or not AGENTS[key].detect()):
            results.append((name, 'not found, skipped'))
            continue
        if kind == 'toml':
            msg = _install_codex_mcp(path, payload, dry, remove)
        else:
            msg = _install_json_mcp(path, root_key or 'mcpServers', payload, dry, remove)
        results.append((name, msg))
    return results
