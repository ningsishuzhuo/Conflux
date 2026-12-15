"""Five-hour token gate shared by usage and dispatch."""
import json, os, sys
from datetime import timedelta, timezone
from pathlib import Path

from conflux_safety_monitor import agy_coordinator, agy_safety_monitor


def agy_codex_ratio():
    try: ratio = float(os.environ.get("CONFLUX_AGY_CODEX_RATIO", "0.6"))
    except ValueError: return 0.6
    return ratio if 0 <= ratio < float("inf") else 0.6


def source_dirs(values):
    if not values: raise ValueError('missing required data source')
    dirs = []
    for value in values:
        path = Path(value).expanduser()
        if ".." in path.parts: raise ValueError("parent traversal in data source")
        if not path.is_absolute(): path = Path.cwd() / path
        current = Path(path.anchor)
        for part in path.parts[1:]:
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
    if not isinstance(usage, dict): raise ValueError('invalid token usage')
    def integer(name, default=None):
        value = usage.get(name, default)
        if type(value) is not int or value < 0:
            raise ValueError(f'invalid {name}')
        return value
    inputs, output = integer('input_tokens'), integer('output_tokens')
    cached = integer('cached_input_tokens', 0)
    if cached > inputs: raise ValueError('cached input exceeds input')
    return inputs, cached, output


def session_tokens(path, now, parse_time, strict=True, prune_old=False):
    start = now - timedelta(hours=5)
    if prune_old:
        try:
            if path.stat().st_mtime < start.timestamp(): return 0
        except FileNotFoundError: return 0
    events, skipped = [], 0
    with path.open('rb') as source:
        for raw in source:
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
                if not isinstance(row['timestamp'], str):
                    raise ValueError()
                stamp = parse_time(row['timestamp'])
                event = row.get('payload', row)
                if not isinstance(event, dict):
                    raise ValueError('invalid event')
                info = event.get('info') if event.get('type') == 'token_count' else None
                if info is not None and not isinstance(info, dict):
                    raise ValueError('invalid token info')
                total, last = (None if value is None else token_values(value) for value in
                               ((info or {}).get('total_token_usage'), (info or {}).get('last_token_usage')))
                events.append((stamp, total, last))
            except (ValueError, TypeError, KeyError, OverflowError):
                skipped += 1
    if skipped:
        print(f"warning: skipped {skipped} damaged rows: {path}", file=sys.stderr)
        if not events and strict:
            raise ValueError("no usable session rows")
    events.sort(key=lambda item: item[0])
    baseline = bool(events and events[0][0] > start)
    previous = (0, 0, 0) if baseline else None
    consumed, seen = 0, set()
    for stamp, total, last in events:
        if stamp > now or (total is None and last is None):
            continue
        if stamp <= start:
            if total is not None: previous, baseline = total, True
            continue
        if not baseline: raise ValueError('missing_baseline')
        if total is not None:
            if previous is None or any(a < b for a, b in zip(total, previous)):
                raise ValueError('counter_reset')
            delta = tuple(a - b for a, b in zip(total, previous))
            if delta[1] > delta[0]:
                raise ValueError('invalid cached delta')
            consumed += delta[0] - delta[1] + delta[2]
            previous = total
        elif last is not None:
            delta = last
            key = stamp, delta
            if key not in seen:
                consumed += delta[0] - delta[1] + delta[2]
                previous = tuple(a + b for a, b in zip(previous, delta))
                seen.add(key)
    return consumed


def token_gate(brain_dirs, log_dirs, sessions_dir, now, parse_time, prune_old=False, debug_sources=False):
    brains, logs = source_dirs(brain_dirs), source_dirs(log_dirs)
    sessions = source_dirs([sessions_dir] if sessions_dir else [])
    now_utc = now.replace(tzinfo=now.tzinfo or timezone.utc).astimezone(timezone.utc); window_start_ts = (now_utc - timedelta(hours=5)).timestamp()
    def fail(error): raise error
    paths = set()
    for brain in brains:
        for session in brain.iterdir():
            target = session
            for part in (".system_generated", "logs", "transcript.jsonl"):
                target = target / part
                if target.is_symlink(): raise ValueError("symlinked transcript path")
            if target.exists() and session.is_symlink(): raise ValueError("symlinked transcript path")
    for root in logs + sessions:
        for base, dirs, names in os.walk(root, onerror=fail):
            if any((Path(base) / name).is_symlink() for name in dirs): raise ValueError('symlinked data directory')
            for name in names:
                path = Path(base) / name
                if ((root in sessions and name.endswith('.jsonl')) or
                    (root in logs and Path(base) == root and path.match('acp-server-*.log'))):
                    if path.is_symlink():
                        raise ValueError('symlinked data file')
                    if root in sessions:
                        if prune_old:
                            try:
                                if path.stat().st_mtime < window_start_ts: continue
                            except FileNotFoundError: continue
                        paths.add(path.resolve())
    codex = sum(session_tokens(path, now, parse_time, strict=False) for path in sorted(paths)); agy_stats = agy_coordinator(brains, now, prune_old, strict=True)
    agy = agy_stats['non_cache_tokens']; safety_stats = agy_safety_monitor(logs, now, prune_old, warn=False, strict=True)
    rate = safety_stats['rate_limit_429']
    result = dict(agy_brain_dirs_count=len(brains), agy_log_dirs_count=len(logs), agy_non_cache_tokens=agy, codex_non_cache_tokens=codex,
                  rate_limit_429=rate, agy_allowed_next=agy_stats['turns'] > 0 and codex > 0 and rate == 0 and agy < agy_codex_ratio() * codex, agy_coordinator=agy_stats, agy_safety_monitor=safety_stats)
    if debug_sources:
        result.update(agy_brain_dirs=[str(p) for p in brains], agy_log_dirs=[str(p) for p in logs])
    return result


def windows_sources(args, strict=False):
    home = Path.home()
    for kind in ('brain', 'log'):
        field = 'agy_' + kind + '_dir'
        if not getattr(args, field):
            override = os.environ.get('CONFLUX_AGY_' + kind.upper() + '_DIR')
            candidates = ([Path(p) for p in override.split(os.pathsep) if p] if override else
                          [home / '.gemini' / name / kind for name in ('antigravity-cli', 'antigravity')]
                          + [p / kind for p in (home / 'Library/Application Support/orca/agy-sessions').glob('*')])
            setattr(args, field, candidates if strict and override else [p for p in candidates if p.is_dir()])
    if args.codex_sessions_dir is None:
        args.codex_sessions_dir = Path(os.environ.get('CONFLUX_CODEX_DIR') or home / '.codex' / 'sessions')


def add_source_arguments(parser):
    parser.add_argument('--agy-brain-dir', action='append', type=Path, default=[])
    parser.add_argument('--agy-log-dir', action='append', type=Path, default=[])
    parser.add_argument('--codex-sessions-dir', type=Path)
