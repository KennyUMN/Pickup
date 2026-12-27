"""Usage limits: which agents are capped right now, and when they reset.

Adapters set s['usage'] = {'hit', 'resets', 'ok'} (epoch ms) while reading a session: `hit` is the
latest limit message, `resets` when that limit lifts, `ok` the latest real reply. Sync folds these
into LIMITS_PATH, which the TUI reads to steer the agent picker away from capped agents.
"""
import datetime as dt
import os
import re

from .core import HOP_DIR, now_ms, read_json, write_json

LIMITS_PATH = os.path.join(HOP_DIR, 'limits.json')
DEFAULT_COOLDOWN_MS = 5 * 3600 * 1000  # the usual session window when a message gives no reset time
DAY_MS = 86400000

LIMIT_RE = re.compile(
    r"you've hit your [\w ]*limit|usage limit reached|"
    r"(?:model\s+)?quota\s+(?:exceeded|exhausted|limit)|"
    r"rate limit (?:reached|exceeded)|out of (?:credits|quota)|"
    r"exhausted your capacity",
    re.I,
)
EPOCH_RE = re.compile(r'usage limit reached\|(\d{10})')
REL_RESET_RE = re.compile(
    r'(?:resets?|try again|retry|available)\s+(?:in|after)\s+'
    r'(?:(?P<d>\d+)\s*(?:days?|d)(?![a-z])\s*)?'
    r'(?:(?P<h>\d+)\s*(?:hours?|hrs?|h)(?![a-z])\s*)?'
    r'(?:(?P<m>\d+)\s*(?:minutes?|mins?|m)(?![a-z])\s*)?'
    r'(?:(?P<s>\d+)\s*(?:seconds?|secs?|s)(?![a-z]))?',
    re.I,
)
RESET_RE = re.compile(
    r'resets\s+(?:(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?'
    r'(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)(?:\s*\((?P<tz>[^)]+)\))?', re.I)
MONTHS = {m: i for i, m in enumerate(('jan', 'feb', 'mar', 'apr', 'may', 'jun',
                                      'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), 1)}


def is_limit(text):
    return bool(LIMIT_RE.search(text or ''))


def zone(name):
    """The named time zone, or local time when it is missing or unknown (Windows without tzdata)."""
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name.strip())
    except Exception:
        return None


def clock_reset(m, hit_ms):
    tz = zone(m.group('tz'))
    hit = dt.datetime.fromtimestamp(hit_ms / 1000, tz).astimezone(tz)
    hour = int(m.group('h')) % 12 + (12 if m.group('ap').lower() == 'pm' else 0)
    minute = int(m.group('m') or 0)
    month = MONTHS.get((m.group('mon') or '').lower())
    if month:
        when = hit.replace(month=month, day=int(m.group('day')), hour=hour, minute=minute, second=0, microsecond=0)
        if when <= hit:
            when = when.replace(year=when.year + 1)
        return int(when.timestamp() * 1000)
    when = hit.replace(hour=hour, minute=minute, second=0, microsecond=0)
    reset = int(when.timestamp() * 1000)
    return reset if reset > hit_ms else reset + DAY_MS


def reset_ms(text, hit_ms):
    """When the limit announced by `text` (seen at `hit_ms`) lifts."""
    m = EPOCH_RE.search(text)
    if m:
        return int(m.group(1)) * 1000
    m = RESET_RE.search(text)
    if m:
        try:
            return clock_reset(m, hit_ms)
        except ValueError:  # an impossible date such as "Feb 30"
            pass
    m = REL_RESET_RE.search(text)
    if m and any(m.group(k) for k in ('d', 'h', 'm', 's')):
        delta_s = (
            int(m.group('d') or 0) * 86400
            + int(m.group('h') or 0) * 3600
            + int(m.group('m') or 0) * 60
            + int(m.group('s') or 0)
        )
        if delta_s > 0:
            return hit_ms + delta_s * 1000
    return hit_ms + DEFAULT_COOLDOWN_MS


def observe_limit(usage, text, ts, *, resets=None):
    """Fold a limit error at `ts` into `usage` dict if `text` is a limit message (or `resets` is given)."""
    if resets is None:
        if not is_limit(text):
            return False
        resets = reset_ms(text, ts)
    if ts >= usage.get('hit', 0):
        usage['hit'] = ts
        usage['resets'] = resets
    return True


def merge(stored, tool, seen):
    """`stored` with one session's observation folded in: the latest hit and the latest reply win."""
    old = stored.get(tool) or {'hit': 0, 'resets': 0, 'ok': 0}
    newer_hit = seen.get('hit', 0) > old['hit']
    entry = {'hit': seen['hit'] if newer_hit else old['hit'],
             'resets': seen['resets'] if newer_hit else old['resets'],
             'ok': max(old['ok'], seen.get('ok', 0))}
    return {**stored, tool: entry}


def is_limited(entry, now):
    return bool(entry) and entry['hit'] > entry['ok'] and entry['resets'] > now


def record(observations):
    """Fold (tool, usage) pairs from this sync into LIMITS_PATH."""
    stored = read_json(LIMITS_PATH, {})
    merged = stored
    for tool, seen in observations:
        merged = merge(merged, tool, seen)
    if merged != stored:
        write_json(LIMITS_PATH, merged)


def rank_agents(installed, *, exclude=None, preferred=None, stored=None, now=None):
    """Return `[(agent_key, limited_until_or_None), ...]` ordered by preference and quota.

    Free installed agents come first (in `preferred` order, then remaining `installed` order),
    followed by capped agents ordered by earliest reset timestamp.
    """
    installed_list = list(installed)
    installed_set = set(installed_list)
    excluded = {exclude} if isinstance(exclude, str) else set(exclude or ())

    ordered = []
    seen = set()
    for key in list(preferred or ()) + installed_list:
        if key in installed_set and key not in excluded and key not in seen:
            ordered.append(key)
            seen.add(key)

    if not ordered:
        return []

    limits_data = read_json(LIMITS_PATH, {}) if stored is None else stored
    ts = now_ms() if now is None else now
    free, capped = [], []
    for k in ordered:
        entry = limits_data.get(k)
        if is_limited(entry, ts):
            capped.append((k, entry['resets']))
        else:
            free.append((k, None))
    capped.sort(key=lambda item: item[1])
    return free + capped


def pick_next_agent(installed, *, exclude=None, preferred=None, stored=None, now=None):
    """Pick the best next agent from `installed`, skipping `exclude` and capped agents.

    Returns `(agent_key, all_capped)`. When every candidate is currently capped, returns the
    candidate with the earliest reset timestamp and `all_capped=True`.
    """
    ranked = rank_agents(installed, exclude=exclude, preferred=preferred, stored=stored, now=now)
    if not ranked:
        return None, False
    key, limited_until = ranked[0]
    return key, limited_until is not None
