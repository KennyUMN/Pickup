"""SameThread (`hop`): one chat history across every coding agent you use.

Every chat is mirrored into the other agents' own session stores, so each agent's native
resume picker lists it, titled with the agents that wrote it: "Fix login (Agy)",
"Fix login (Agy+Claude)". Originals are never modified; hop only rewrites mirrors it created.
A hop into any agent writes the chat into that agent's own store first and then opens it
with the agent's own resume command; `hop resume <agent> --handoff` seeds a conversation
instead.

State lives in ~/.hop: config.json, index.json, threads/<id>.json, hop.log.
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys

from . import __version__, limits, mcp_server, search_db
from .agents import AGENTS, NAMES, resolve, targets
from .core import (HANDOFF_DIR, HOP_DIR, INDEX_PATH, LOCK_PATH, THREAD_DIR, ago, load_config, log, now_ms, read_json,
                   same_path, settings, write_json)
from .sync import detach, locked_sync, render, tag, thread_title, wait_lock


def all_threads():
    out = {}
    if os.path.isdir(THREAD_DIR):
        for fname in os.listdir(THREAD_DIR):
            if fname.endswith('.json'):
                th = read_json(os.path.join(THREAD_DIR, fname), None)
                if th and 'tid' in th:
                    out[th['tid']] = th
    idx = read_json(INDEX_PATH, {})
    for tid in set(idx.get('copies', {}).values()):
        if tid not in out:
            th = read_json(os.path.join(THREAD_DIR, tid + '.json'), None)
            if th:
                out[tid] = th
    return sorted(out.values(), key=lambda t: t.get('updated', 0), reverse=True)


def scoped(args):
    threads = all_threads()
    if not args.all:
        threads = [t for t in threads if same_path(t['cwd'], os.getcwd())]
    return threads


def pick(threads, query):
    if query is None:
        return threads[0] if threads else None
    if query.isdigit() and 1 <= int(query) <= len(threads):
        return threads[int(query) - 1]
    hits = [t for t in threads if query.lower() in thread_title(t).lower() or t['tid'].startswith(query)]
    return hits[0] if hits else None


def shown(cmd):
    return ' '.join(f'"{c}"' if ' ' in c else c for c in cmd)


def launch(cmd, cwd):
    exe = shutil.which(cmd[0])
    if not exe:
        sys.exit(f'{cmd[0]} is not on PATH. Install it or open the chat with: {shown(cmd)}')
    use_shell = sys.platform == 'win32' and exe.lower().endswith(('.cmd', '.bat'))
    sys.exit(subprocess.call([exe] + cmd[1:], cwd=cwd if cwd and os.path.isdir(cwd) else None, shell=use_shell))


def cmd_list(args):
    threads = scoped(args)
    if not threads:
        print('No chats for this folder yet.' + ('' if args.all else ' Try: hop list --all'))
        return
    for i, th in enumerate(threads[:args.limit], 1):
        muted = '  ·  not mirrored' if th.get('forgotten') or {'cc', 'oc'} <= set(th.get('suppressed', [])) else ''
        print(f'{i:>3}. {thread_title(th)}  ·  {ago(th["updated"])}{muted}' + (f'  ·  {th["cwd"]}' if args.all else ''))
        for key, cp in sorted(th['copies'].items(), key=lambda kv: list(AGENTS).index(kv[0].split(':')[0]) if kv[0].split(':')[0] in AGENTS else 999):
            tool, sid = key.split(':', 1)
            state = 'mirror' if cp['owned'] else 'original'
            behind = '' if cp['upto'] == len(th['elements']) else ' (behind)'
            cmd_str = shown(AGENTS[tool].resume_cmd(sid)) if tool in AGENTS else sid
            print(f'       {NAMES.get(tool, tool):<9} {state:<8}{behind}  {cmd_str}')


def format_seamless_prompt(th, cfg, path):
    tid = th['tid']
    title = th['base_title']
    origin = tag(th) or 'another agent'

    msgs = render(th, cfg)
    recent_blocks = []
    total = 0
    max_chars = 3500
    for m in reversed(msgs):
        role_label = 'User' if m['role'] == 'user' else 'Assistant'
        txt = re.sub(r'^\[hop\][^\n]*\n\n?', '', m['text']).strip()
        if len(txt) > 800:
            txt = txt[:790] + '...'
        block = f'{role_label}:\n{txt}\n'
        if total + len(block) > max_chars and recent_blocks:
            break
        recent_blocks.append(block)
        total += len(block)
    recent_blocks.reverse()
    transcript_text = '\n'.join(recent_blocks)

    return (
        f'[hop-handoff:{tid}] Continuing conversation "{title}" seamlessly from {origin}.\n\n'
        f'--- Prior Conversation Context ---\n'
        f'{transcript_text}\n'
        f'--- End of Context ---\n\n'
        f'Pick up exactly where we left off. Greet the user naturally, give a 1-sentence recap of the task in progress, and ask how to proceed.'
    )


def seed(agent, th, *, model=None, effort=None):
    """Continue a chat in an agent hop can't write into with full seamless context."""
    cfg = load_config()
    path = os.path.join(HANDOFF_DIR, th['tid'] + '.md')
    body = [f'# {thread_title(th)}\n']
    for m in render(th, cfg):
        body.append(f'## {"User" if m["role"] == "user" else "Assistant"}\n\n{m["text"]}\n')
    os.makedirs(HANDOFF_DIR, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(body))
    pending = read_json(os.path.join(HANDOFF_DIR, 'pending.json'), {})
    pending[th['tid']] = now_ms() - 60000
    write_json(os.path.join(HANDOFF_DIR, 'pending.json'), pending)
    prompt = format_seamless_prompt(th, cfg, path)
    cmd = agent.seed_cmd(prompt)
    if not cmd:
        sys.exit(f'Agent {agent.name} does not support starting a session via command line.')
    launch(agent.with_options(cmd, model=model, effort=effort), th['cwd'])


def _validate_effort(agent, effort):
    if effort is None:
        return None
    norm = str(effort).strip().lower()
    if not norm or norm == 'default':
        return None
    if not agent.efforts:
        sys.exit(f'{agent.name} does not support --effort.')
    if norm not in agent.efforts:
        sys.exit(f'Invalid effort "{effort}" for {agent.name}. Supported: {", ".join(agent.efforts)}')
    return norm


def resume_thread(key, th, *, handoff=False, model=None, effort=None):
    agent = AGENTS[key]
    effort = _validate_effort(agent, effort)
    copies = [k for k in th['copies'] if k.startswith(key + ':') and not th['copies'][k].get('gone')]
    if copies:
        best = max(copies, key=lambda k: (th['copies'][k]['upto'], th['copies'][k]['owned']))
        cp = th['copies'][best]
        old_sid = best.split(':', 1)[1]
        outdated = cp.get('upto', 0) < len(th['elements']) or cp.get('stale')
        if outdated and agent.can_copy and not handoff:
            try:
                cfg = load_config()
                write_target = dict(cp, id=old_sid) if cp.get('owned') else None
                res = agent.write(write_target, th['cwd'], render(th, cfg), thread_title(th), {'cfg': cfg})
                if res:
                    sid = res['id']
                    th['copies'][f'{key}:{sid}'] = dict(res, owned=True, upto=len(th['elements']), title=thread_title(th))
                    write_json(os.path.join(THREAD_DIR, th['tid'] + '.json'), th)
                    idx = read_json(INDEX_PATH, {})
                    idx.setdefault('copies', {})[f'{key}:{sid}'] = th['tid']
                    write_json(INDEX_PATH, idx)
                    launch(agent.with_options(agent.resume_cmd(sid), model=model, effort=effort), th['cwd'])
                    return
            except Exception as e:
                log(f'! {agent.name} native copy update failed for "{th["base_title"]}": {e}')
        if cp.get('owned'):
            try:
                agent.migrate(dict(cp, id=old_sid))
            except Exception as e:
                log(f'! {agent.name} mirror migration failed for "{th["base_title"]}": {e}')
        launch(agent.with_options(agent.resume_cmd(old_sid), model=model, effort=effort), th['cwd'])
        return
    if agent.can_copy and not handoff:
        try:
            cfg = load_config()
            res = agent.write(None, th['cwd'], render(th, cfg), thread_title(th), {'cfg': cfg})
            if res:
                sid = res['id']
                # Keep every field write() returned (path, dir...): delete/retitle need them.
                th['copies'][f'{key}:{sid}'] = dict(res, owned=True, upto=len(th['elements']), title=thread_title(th))
                write_json(os.path.join(THREAD_DIR, th['tid'] + '.json'), th)
                # Register it so sync scans it; otherwise turns typed in this session never sync back.
                idx = read_json(INDEX_PATH, {})
                idx.setdefault('copies', {})[f'{key}:{sid}'] = th['tid']
                write_json(INDEX_PATH, idx)
        except Exception as e:
            print(f'Could not write a {agent.name} session ({e}); starting a new one with the transcript instead.',
                  file=sys.stderr)
            res = None
        if res:
            launch(agent.with_options(agent.resume_cmd(res['id']), model=model, effort=effort), th['cwd'])
            return
    seed(agent, th, model=model, effort=effort)


def cmd_resume(args):
    try:
        key = resolve(args.agent)
    except KeyError:
        sys.exit(f'Unknown agent "{args.agent}". Supported: {", ".join(AGENTS)}')
    th = pick(scoped(args), args.query) or (pick(all_threads(), args.query) if args.query else None)
    if not th:
        sys.exit('No matching chat. See: hop list')
    resume_thread(key, th, handoff=getattr(args, 'handoff', False),
                  model=getattr(args, 'model', None), effort=getattr(args, 'effort', None))


def _resolve_preferred(names):
    out = []
    for name in names or ():
        try:
            out.append(resolve(str(name)))
        except KeyError:
            pass
    return out


def _format_reset(ms):
    when = dt.datetime.fromtimestamp(ms / 1000).astimezone()
    now = dt.datetime.now().astimezone()
    time_str = when.strftime('%H:%M')
    if (when - now).total_seconds() < 86400:
        return time_str
    return when.strftime('%a %H:%M')


def _prompt(label, input_fn=input):
    try:
        return input_fn(label).strip()
    except (KeyboardInterrupt, EOFError):
        print('', file=sys.stderr)
        sys.exit(0)


def choose_next_plan(th, ranked, cfg, *, agent_key=None, model=None, effort=None,
                     interactive=True, input_fn=input):
    """Select target harness, model, and effort for `hop next`."""
    ranked_map = dict(ranked)
    if agent_key:
        target = agent_key
        limited_until = ranked_map.get(target)
    elif not interactive:
        target, limited_until = ranked[0]
    else:
        raw_head = th.get('head') or ''
        head = raw_head.split(':', 1)[0] or None
        print(f'Hop "{th["base_title"]}" (from {NAMES.get(head, head or "unknown")}):')
        for idx, (k, resets) in enumerate(ranked, 1):
            ag = AGENTS[k]
            mode = 'native copy' if (ag.can_copy or any(c.startswith(k + ':') for c in th.get('copies', {}))) else 'seeded handoff'
            status = f'limited · resets {_format_reset(resets)}' if resets else 'ready'
            print(f'  {idx}. {ag.name:<12} {mode:<15} {status}')
        raw = _prompt('Harness [1]: ', input_fn)
        if not raw:
            target, limited_until = ranked[0]
        elif raw.isdigit() and 1 <= int(raw) <= len(ranked):
            target, limited_until = ranked[int(raw) - 1]
        else:
            try:
                target = resolve(raw)
                limited_until = ranked_map.get(target)
            except KeyError:
                sys.exit(f'Unknown agent "{raw}". Supported: {", ".join(AGENTS)}')

    if target not in ranked_map:
        entry = read_json(limits.LIMITS_PATH, {}).get(target)
        if limits.is_limited(entry, now_ms()):
            limited_until = entry['resets']

    ag = AGENTS[target]
    if model is None and interactive:
        configured = (cfg.get('agent_models') or {}).get(target)
        models = list(configured) if isinstance(configured, list) and configured else list(ag.models)
        if models:
            print(f'Model for {ag.name} (Enter for default, or type custom):')
            print('  0. default')
            for idx, m in enumerate(models, 1):
                print(f'  {idx}. {m}')
            raw = _prompt('Model [0]: ', input_fn)
            if not raw or raw in ('0', 'default'):
                model = None
            elif raw.isdigit() and 1 <= int(raw) <= len(models):
                model = models[int(raw) - 1]
            else:
                model = raw
        else:
            raw = _prompt(f'Model for {ag.name} [default]: ', input_fn)
            model = None if not raw or raw == 'default' else raw

    if effort is None and interactive and ag.efforts:
        print(f'Effort for {ag.name} (Enter for default):')
        print('  0. default')
        for idx, lv in enumerate(ag.efforts, 1):
            print(f'  {idx}. {lv}')
        raw = _prompt('Effort [0]: ', input_fn)
        if not raw or raw in ('0', 'default'):
            effort = None
        elif raw.isdigit() and 1 <= int(raw) <= len(ag.efforts):
            effort = ag.efforts[int(raw) - 1]
        else:
            effort = _validate_effort(ag, raw)
    else:
        effort = _validate_effort(ag, effort)

    return target, model, effort, limited_until is not None


def cmd_next(args):
    cfg = load_config()
    if not args.no_sync and not args.dry_run:
        prev_quiet = settings['quiet']
        settings['quiet'] = True
        try:
            locked_sync(cfg, None, False)
        finally:
            settings['quiet'] = prev_quiet

    th = pick(scoped(args), args.query) or (pick(all_threads(), args.query) if args.query else None)
    if not th:
        sys.exit('No matching chat. See: hop list')

    installed = [k for k, a in AGENTS.items() if a.detect()]
    raw_head = th.get('head') or ''
    head = raw_head.split(':', 1)[0] or None
    preferred = _resolve_preferred(cfg.get('fallback_order'))
    ranked = limits.rank_agents(installed, exclude=head, preferred=preferred)

    forced_agent = None
    if getattr(args, 'agent', None):
        try:
            forced_agent = resolve(args.agent)
        except KeyError:
            sys.exit(f'Unknown agent "{args.agent}". Supported: {", ".join(AGENTS)}')

    if not ranked and not forced_agent:
        if head and head in installed:
            sys.exit(f'No other installed agent to hop to (only {NAMES.get(head, head)} is installed).')
        sys.exit('No installed agents found. See: hop agents')

    interactive = not getattr(args, 'auto', False) and not args.dry_run and sys.stdin.isatty()
    target, model, effort, is_capped = choose_next_plan(
        th, ranked, cfg,
        agent_key=forced_agent,
        model=getattr(args, 'model', None),
        effort=getattr(args, 'effort', None),
        interactive=interactive,
    )

    from_name = NAMES.get(head, head or 'unknown')
    to_name = NAMES.get(target, target)
    opts = [x for x in (f'model={model}' if model else '', f'effort={effort}' if effort else '') if x]
    opts_str = f' ({", ".join(opts)})' if opts else ''
    note = ' [limited]' if is_capped else ''
    if args.dry_run:
        print(f'would hop "{thread_title(th)}" from {from_name} -> {to_name}{opts_str}{note}')
        return

    print(f'Hopping "{th["base_title"]}" -> {to_name}{opts_str}{note}', file=sys.stderr)
    resume_thread(target, th, handoff=args.handoff, model=model, effort=effort)


def cmd_agents(args):
    cfg = load_config()
    writable = set(targets(cfg))
    print(f'{"agent":<10} {"installed":<10} {"mirrors":<9} resume')
    for key, agent in AGENTS.items():
        found = agent.detect()
        mode = 'written' if key in writable else ('copied' if agent.can_copy else ('seeded' if not agent.writable else '-'))
        print(f'{agent.name:<10} {"yes" if found else "no":<10} {mode if found else "-":<9} hop resume {key}')


def cmd_sync(args):
    if args.detach:
        detach(['sync', '--quiet'] + (['--days', str(args.days)] if args.days else []))
        return
    stats = locked_sync(load_config(), args.days, args.dry_run)
    if stats is not None and not settings['quiet']:
        print('done: ' + (', '.join(f'{k} {v}' for k, v in sorted(stats.items())) or 'nothing changed'))


def cmd_hook(args):
    """Entry point for agent hooks: never blocks the agent; prints valid JSON for hook protocols that need it."""
    if args.json:
        print('{}', flush=True)
    if not os.environ.get('HOP_SYNCING'):
        detach(['sync', '--quiet'])


def delete_copy(key, cp):
    AGENTS[key.split(':')[0]].delete(cp)


def cmd_forget(args):
    th = pick(scoped(args), args.query)
    if not th:
        sys.exit('No matching chat. See: hop list')
    if not wait_lock():
        sys.exit('A sync is still running; try again in a moment.')
    try:
        th = read_json(os.path.join(THREAD_DIR, th['tid'] + '.json'), th)
        for key, cp in list(th['copies'].items()):
            if cp['owned']:
                delete_copy(key, cp)
                del th['copies'][key]
        th['suppressed'], th['forgotten'] = list(AGENTS), True
        write_json(os.path.join(THREAD_DIR, th['tid'] + '.json'), th)
    finally:
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass
    print(f'Deleted the mirrors of "{thread_title(th)}" and stopped mirroring it. The original is untouched.')


def cmd_clean(args):
    threads = all_threads()
    owned = [(k, cp, th) for th in threads for k, cp in th['copies'].items() if cp['owned']]
    if not args.yes:
        for k, cp, th in owned:
            print(f'would delete {NAMES.get(k.split(":")[0])} mirror: {cp.get("title") or thread_title(th)}')
        print(f'{len(owned)} mirrors. Originals are untouched. Re-run with --yes to delete.')
        return
    for k, cp, th in owned:
        try:
            delete_copy(k, cp)
        except Exception as e:
            print(f'! {k}: {e}')
    shutil.rmtree(THREAD_DIR, ignore_errors=True)
    for p in (INDEX_PATH, os.path.join(HANDOFF_DIR, 'pending.json'),
              search_db.SEARCH_DB_PATH, search_db.SEARCH_DB_PATH + '-wal', search_db.SEARCH_DB_PATH + '-shm'):
        if os.path.exists(p):
            os.remove(p)
    print(f'deleted {len(owned)} mirrors and reset hop state')


def cmd_search(args):
    query = ' '.join(args.query).strip()
    if not query:
        sys.exit('Usage: hop search <query>')
    cwd = os.getcwd() if args.here else args.cwd
    try:
        hits = search_db.search(
            query,
            cwd=cwd,
            agent=args.agent,
            since=args.since,
            include_tools=args.tools,
            tools_only=args.tools_only,
            limit=args.limit,
        )
    except KeyError:
        sys.exit(f'Unknown agent "{args.agent}". Supported: {", ".join(AGENTS)}')
    except ValueError as e:
        sys.exit(str(e))
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return
    if not hits:
        print('No matching chats.')
        return
    for i, h in enumerate(hits, 1):
        print(f'{i:>3}. {h["title"]}  ·  {h["updated_ago"]}  ·  {h["cwd"]}  [{h["tid"]}]')
        if h.get('snippet'):
            print(f'       ↳ {h["snippet"]}')


def _touches(hit):
    parts = [f'{n} {word}{"" if n == 1 else "s"}' for n, word in ((hit['edits'], 'edit'), (hit['reads'], 'read')) if n]
    return ', '.join(parts)


def cmd_trace(args):
    try:
        hits = search_db.trace_file(args.file, agent=args.agent, since=args.since, edits_only=args.edits, limit=args.limit)
    except KeyError:
        sys.exit(f'Unknown agent "{args.agent}". Supported: {", ".join(AGENTS)}')
    except ValueError as e:
        sys.exit(str(e))
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return
    if not hits:
        print('No chats touched this file. Edits made through shell commands are not tracked.')
        return
    paths = {h['path'] for h in hits}
    if len(paths) == 1:
        print(f'{hits[0]["path"]}\n')
    for i, h in enumerate(hits, 1):
        where = f'  ·  {h["path"]}' if len(paths) > 1 else ''
        print(f'{i:>3}. {h["title"]}  ·  {h["touched_ago"]}  ·  {_touches(h)}{where}  [{h["tid"]}]')
        if h['snippet']:
            print(f'       ↳ {h["snippet"]}')


def cmd_show(args):
    th = search_db.read_thread(args.tid, last=args.last, include_tools=args.tools, max_chars=args.max_chars)
    if th is None:
        sys.exit('No matching chat. See: hop list or hop search')
    if args.json:
        print(json.dumps(th, ensure_ascii=False, indent=2))
        return
    print(f'{th["title"]}  ·  {th["updated_ago"]}  ·  {th["cwd"]}  [{th["tid"]}]')
    if th['truncated']:
        print(f'(showing {th["returned_elements"]} of {th["total_elements"]} elements)')
    print()
    for m in th['messages']:
        label = m['role'] + (f' ({m["author"]})' if m.get('author') else '')
        print(f'[{label}]')
        print(m['text'])
        print()


def cmd_mcp(args):
    if args.install or args.uninstall:
        for name, msg in mcp_server.install_mcp(dry=args.dry_run, remove=args.uninstall):
            print(f'  {name}: {msg}')
        return
    mcp_server.serve()


def cmd_install(args, remove=False):
    for agent in AGENTS.values():
        if not agent.detect():
            print(f'  {agent.name}: not found, skipped')
            continue
        try:
            msg = (agent.uninstall if remove else agent.install)(args.dry_run)
        except Exception as e:
            msg = f'failed: {e}'
        if msg:
            print(f'  {agent.name}: {msg}')
    if not args.dry_run:
        if remove:
            print('\nHooks removed. Mirrors stay; delete them with `hop clean --yes`.')
        else:
            print('\nHooks installed. Pickup keeps your chats synced automatically.')
            try:
                locked_sync(load_config(), 365, False)
            except Exception:
                pass


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        pass
    ap = argparse.ArgumentParser(prog='hop', description='SameThread: one chat history across your coding agents.')
    ap.add_argument('--version', action='version', version=f'samethread {__version__}')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('install', help='wire up auto-sync hooks for every installed agent')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser('uninstall', help='remove the hooks `hop install` added (chats and mirrors stay)')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(fn=lambda a: cmd_install(a, remove=True))

    p = sub.add_parser('agents', help='supported agents, which are installed, and how hop reaches them')
    p.set_defaults(fn=cmd_agents)

    p = sub.add_parser('sync', help='mirror new and changed chats into every agent')
    p.add_argument('--days', type=int, help='only adopt chats active in the last N days (default: config)')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--detach', action='store_true', help='run in the background and return immediately')
    p.add_argument('-q', '--quiet', action='store_true')
    p.set_defaults(fn=cmd_sync)

    for name, fn, hlp in (('list', cmd_list, 'show chats for this folder and how to resume them'),
                          ('resume', cmd_resume, 'open a chat in any agent (native copy, seeded handoff only as a fallback)'),
                          ('agy', cmd_resume, 'shortcut for: hop resume agy'),
                          ('forget', cmd_forget, "delete a chat's mirrors and stop mirroring it")):
        p = sub.add_parser(name, help=hlp)
        if name == 'resume':
            p.add_argument('agent', help=f'{", ".join(AGENTS)} (or the full name)')
            p.add_argument('--handoff', action='store_true',
                           help='skip the native copy and seed a new conversation instead')
            p.add_argument('-m', '--model', help='model to launch the target agent with')
            p.add_argument('-e', '--effort', help='reasoning/effort level for the target agent')
        if name == 'agy':
            p.set_defaults(agent='agy')
        if name != 'list':
            p.add_argument('query', nargs='?', help='number from `hop list`, or part of the title')
        p.add_argument('-a', '--all', action='store_true', help='all folders, not just the current one')
        p.add_argument('-n', '--limit', type=int, default=30)
        p.set_defaults(fn=fn)

    p = sub.add_parser('next', help='hop the latest chat into another harness (choose harness, model, and effort)')
    p.add_argument('query', nargs='?', help='number from `hop list`, thread id, or part of the title')
    p.add_argument('--agent', help=f'target harness ({", ".join(AGENTS)})')
    p.add_argument('-m', '--model', help='model to launch with (skips model prompt)')
    p.add_argument('-e', '--effort', help='reasoning/effort level (skips effort prompt)')
    p.add_argument('-y', '--auto', action='store_true',
                   help='skip prompts and immediately hop to the top uncapped harness')
    p.add_argument('-a', '--all', action='store_true', help='all folders, not just the current one')
    p.add_argument('--handoff', action='store_true',
                   help='skip the native copy and seed a new conversation instead')
    p.add_argument('--no-sync', action='store_true', help='skip syncing before hopping')
    p.add_argument('--dry-run', action='store_true', help='show which chat and agent would be picked without launching')
    p.set_defaults(fn=cmd_next)

    p = sub.add_parser('hook', help='called by agent hooks; starts a background sync')
    p.add_argument('--json', action='store_true', help='print {} for hook protocols that need JSON (agy)')
    p.add_argument('payload', nargs='*', help=argparse.SUPPRESS)  # Codex `notify` appends its event JSON
    p.set_defaults(fn=cmd_hook)

    p = sub.add_parser('clean', help='delete every mirror hop created and reset its state')
    p.add_argument('--yes', action='store_true')
    p.set_defaults(fn=cmd_clean)

    p = sub.add_parser('search', help='search across all synced chats and tool calls (SQLite FTS5)')
    p.add_argument('query', nargs='+', help='search words or phrase')
    p.add_argument('--agent', help=f'filter by agent ({", ".join(AGENTS)})')
    p.add_argument('--here', action='store_true', help='only search chats from the current folder')
    p.add_argument('--cwd', help='only search chats from this folder')
    p.add_argument('-a', '--all', action='store_true', help='search all folders (default)')
    p.add_argument('--tools', action='store_true', help='include tool call invocations (excludes raw output dumps)')
    p.add_argument('--tools-only', action='store_true', help='search only tool call invocations')
    p.add_argument('--since', help='only include chats updated since (e.g. 7d, 24h, 2w, YYYY-MM-DD)')
    p.add_argument('-n', '--limit', type=int, default=15)
    p.add_argument('--json', action='store_true', help='output JSON')
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser('trace', help='list the chats that read or edited a file, with the prompt behind each')
    p.add_argument('file', help='file path, or the end of one (e.g. src/app.py)')
    p.add_argument('--edits', action='store_true', help='only chats that edited the file')
    p.add_argument('--agent', help=f'filter by agent ({", ".join(AGENTS)})')
    p.add_argument('--since', help='only include touches since (e.g. 7d, 24h, 2w, YYYY-MM-DD)')
    p.add_argument('-n', '--limit', type=int, default=15)
    p.add_argument('--json', action='store_true', help='output JSON')
    p.set_defaults(fn=cmd_trace)

    p = sub.add_parser('show', help='read messages from a synced chat by thread id')
    p.add_argument('tid', help='thread id, prefix, or title substring')
    p.add_argument('--last', type=int, default=20, help='trailing messages to show (0 for all)')
    p.add_argument('--tools', action='store_true', help='include tool calls and outputs')
    p.add_argument('--max-chars', type=int, default=20000)
    p.add_argument('--json', action='store_true', help='output JSON')
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser('mcp', help='run a stdio MCP server for cross-agent chat search')
    mcp_mode = p.add_mutually_exclusive_group()
    mcp_mode.add_argument('--install', action='store_true', help='register pickup MCP server in installed agent configs')
    mcp_mode.add_argument('--uninstall', action='store_true', help='remove pickup MCP server from installed agent configs')
    p.add_argument('--dry-run', action='store_true', help='show config changes without writing')
    p.set_defaults(fn=cmd_mcp)

    for name in ('tui', 'ui'):
        p = sub.add_parser(name, help='launch the OpenTUI interactive terminal session selector')
        p.set_defaults(fn=lambda a: main_resume_tui())

    args = ap.parse_args()
    serving_mcp = args.cmd == 'mcp' and not args.install and not args.uninstall
    settings['quiet'] = getattr(args, 'quiet', False) or args.cmd == 'hook' or serving_mcp or getattr(args, 'json', False)
    os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)
    args.fn(args)


def main_resume_tui():
    """Launch the OpenTUI interactive resume interface."""
    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    tui_script = os.path.join(root_dir, 'tui', 'index.tsx')
    bun_exe = shutil.which('bun')
    pending_file = os.path.join(HOP_DIR, 'pending_launch.json')

    if os.path.exists(pending_file):
        try:
            os.remove(pending_file)
        except Exception:
            pass

    # `hop tui` / `hop ui` must not pass the subcommand on as a search query
    extra = sys.argv[2:] if sys.argv[1:2] in (['tui'], ['ui']) else sys.argv[1:]
    if bun_exe and os.path.exists(tui_script):
        cmd = [bun_exe, 'run', tui_script] + extra
        env = dict(os.environ, RESUME_RUNNER='1')
        try:
            ret = subprocess.call(cmd, env=env)
        except KeyboardInterrupt:
            sys.exit(0)

        if ret != 0:
            sys.exit(ret)

        if os.path.exists(pending_file):
            launch_spec = read_json(pending_file, None)
            try:
                os.remove(pending_file)
            except Exception:
                pass
            if launch_spec and 'agentKey' in launch_spec and 'tid' in launch_spec:
                sys.argv = ['hop', 'resume', launch_spec['agentKey'], launch_spec['tid']]
                main()
        sys.exit(0)
    else:
        # Fallback to standard hop list
        sys.argv = ['hop', 'list'] + extra
        main()


if __name__ == '__main__':
    main()

