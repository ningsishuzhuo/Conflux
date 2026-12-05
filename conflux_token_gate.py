"""Five-hour token gate shared by usage and dispatch."""
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

from conflux_safety_monitor import agy_coordinator, agy_safety_monitor


def source_dirs(values):
    if not values:
        raise ValueError('missing required data source')
    dirs = []
    for value in values:
        path = Path(value).expanduser()
        if ".." in path.parts:
            raise ValueError("parent traversal in data source")
        if not path.is_absolute():
            path = Path.cwd() / path
        current = Path(path.anchor)
        for part in path.parts[1:]:
            if part == '.':
                continue
            current = current / part
            if current.is_symlink() and not (sys.platform == 'darwin' and str(current) in ('/var', '/tmp', '/etc')):
                raise ValueError('symlinked data directory')
        dirs.append(current.resolve())
    dirs = list(dict.fromkeys(dirs))
    for path in dirs:
        if not path.is_dir():
            raise ValueError(f'data source is not a directory: {path}')
        with os.scandir(path) as entries:
            list(entries)
    return dirs


def token_values(usage):
    if not isinstance(usage, dict):
        raise ValueError('invalid token usage')
    def integer(name, default=None):
        value = usage.get(name, default)
        if type(value) is not int or value < 0:
            raise ValueError(f'invalid {name}')
        return value
    inputs, output = integer('input_tokens'), integer('output_tokens')
    cached = integer('cached_input_tokens', 0)
    if cached > inputs:
        raise ValueError('cached input exceeds input')
    return inputs, cached, output


def session_tokens(path, now, parse_time):
    start = now - timedelta(hours=5)
    with path.open(encoding='utf-8') as source:
        rows = [json.loads(line) for line in source if line.strip()]
    events = sorted(((parse_time(row['timestamp']), row.get('payload', row)) for row in rows), key=lambda item: item[0])
    baseline = bool(events and events[0][0] > start)
    previous = (0, 0, 0) if baseline else None
    consumed, seen = 0, set()
    for stamp, event in events:
        if not isinstance(event, dict):
            raise ValueError('invalid event')
        if event.get('type') != 'token_count' or stamp > now:
            continue
        info = event.get('info')
        if info is None:
            continue
        if not isinstance(info, dict):
            raise ValueError('invalid token info')
        total, last = info.get('total_token_usage'), info.get('last_token_usage')
        if stamp <= start:
            if total is not None:
                previous, baseline = token_values(total), True
            continue
        if not baseline:
            raise ValueError('missing_baseline')
        if total is not None:
            current = token_values(total)
            if previous is None or any(a < b for a, b in zip(current, previous)):
                raise ValueError('counter_reset')
            delta = tuple(a - b for a, b in zip(current, previous))
            if delta[1] > delta[0]:
                raise ValueError('invalid cached delta')
            consumed += delta[0] - delta[1] + delta[2]
            previous = current
        elif last is not None:
            delta = token_values(last)
            key = stamp, delta
            if key not in seen:
                consumed += delta[0] - delta[1] + delta[2]
                previous = tuple(a + b for a, b in zip(previous, delta))
                seen.add(key)
    return consumed


def token_gate(brain_dirs, log_dirs, sessions_dir, now, parse_time, prune_old=False):
    brains, logs = source_dirs(brain_dirs), source_dirs(log_dirs)
    sessions = source_dirs([sessions_dir] if sessions_dir else [])
    def fail(error):
        raise error
    paths = set()
    for brain in brains:
        for session in brain.iterdir():
            target = session
            for part in (".system_generated", "logs", "transcript.jsonl"):
                target = target / part
                if target.is_symlink():
                    raise ValueError("symlinked transcript path")
            if target.exists() and session.is_symlink():
                raise ValueError("symlinked transcript path")
    for root in logs + sessions:
        for base, dirs, names in os.walk(root, onerror=fail):
            if any((Path(base) / name).is_symlink() for name in dirs):
                raise ValueError('symlinked data directory')
            for name in names:
                path = Path(base) / name
                if ((root in sessions and name.endswith('.jsonl')) or
                    (root in logs and Path(base) == root and path.match('acp-server-*.log'))):
                    if path.is_symlink():
                        raise ValueError('symlinked data file')
                    if root in sessions:
                        paths.add(path.resolve())
    paths = sorted(paths)
    codex = sum(session_tokens(path, now, parse_time) for path in paths)
    agy = agy_coordinator(brains, now, prune_old, strict=True)['non_cache_tokens']
    rate = agy_safety_monitor(logs, now, prune_old, warn=False, strict=True)['rate_limit_429']
    return dict(agy_non_cache_tokens=agy, codex_non_cache_tokens=codex,
                rate_limit_429=rate, agy_allowed_next=codex > 0 and rate == 0 and agy < codex)


def windows_sources(args, strict=False):
    home = Path(os.environ['USERPROFILE'])
    for kind in ('brain', 'log'):
        field = 'agy_' + kind + '_dir'
        if not getattr(args, field):
            override = os.environ.get('CONFLUX_AGY_' + kind.upper() + '_DIR')
            candidates = ([Path(p) for p in override.split(os.pathsep) if p] if override else
                          [home / '.gemini' / name / kind for name in ('antigravity-cli', 'antigravity')])
            setattr(args, field, candidates if strict and override else [p for p in candidates if p.is_dir()])
    if args.codex_sessions_dir is None:
        args.codex_sessions_dir = Path(os.environ.get('CONFLUX_CODEX_DIR') or home / '.codex' / 'sessions')


def add_source_arguments(parser):
    parser.add_argument('--agy-brain-dir', action='append', type=Path, default=[])
    parser.add_argument('--agy-log-dir', action='append', type=Path, default=[])
    parser.add_argument('--codex-sessions-dir', type=Path)
