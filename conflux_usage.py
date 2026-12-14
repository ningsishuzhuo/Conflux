import argparse, json, os, sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conflux_policy import preflight; from conflux_catalog import preflight_info; from conflux_safety_monitor import agy_coordinator, agy_safety_monitor; from conflux_token_gate import token_gate, windows_sources


DATA_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


def utc(value=None):
    stamp = datetime.now(timezone.utc) if value is None else datetime.fromisoformat(
        value[:-1] + "+00:00" if value.endswith("Z") else value)
    return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc)


def ledger_rows(path, strict=False):
    valid = damaged = False
    try:
        with path.open("rb") as source:
            for number, line in enumerate(source, 1):
                try:
                    if line.strip():
                        row = json.loads(line)
                        if not all(isinstance(row[k], str) and row[k].strip() for k in ("ts", "dispatch_id", "agent")):
                            raise ValueError("invalid ledger fields")
                        utc(row["ts"])
                        valid = True
                        yield row
                except (ValueError, KeyError, TypeError, OverflowError):
                    damaged = True
                    print(f"warning: skipping damaged ledger line {number}: {path.name}", file=sys.stderr)
        if strict and damaged and not valid: raise ValueError("no usable ledger rows")
    except FileNotFoundError: return


def load_ledger_rows(path):
    try: return list(ledger_rows(Path(path))) if path else []
    except DATA_ERRORS: return []


def window(path, now):
    dispatches = {row["dispatch_id"]: row for row in ledger_rows(path, strict=True)
                  if now - timedelta(hours=5) < utc(row["ts"]) <= now}
    counts = Counter(row["agent"] for row in dispatches.values())
    agy, codex = counts["antigravity"], counts["codex"]
    return dict(window_hours=5, agy_calls=agy, codex_calls=codex, other_calls=len(dispatches) - agy - codex, paid_calls=sum(row.get("billing") == "paid" for row in dispatches.values()), total_dispatches=len(dispatches), metric_kind="conflux_dispatch_proxy")


def codex_tokens(path, now):
    start, tokens, seen = now - timedelta(hours=5), 0, set()
    evidence = dict(path=str(path))
    with path.open(encoding="utf-8") as source:
        rows = (json.loads(line) for line in source if line.strip())
        events = sorted(((utc(row["timestamp"]), row.get("payload", row))
                         for row in rows), key=lambda item: item[0])
    has_baseline = bool(events and events[0][0] > start)
    previous = 0 if has_baseline else None
    for stamp, event in events:
        if event.get("type") != "token_count" or stamp > now:
            continue
        info = event if event.get("info") is None else event["info"]
        total, delta = (({} if usage is None else usage).get("total_tokens")
                         for usage in map(info.get, ("total_token_usage", "last_token_usage")))
        if stamp <= start:
            has_baseline = True
            if total is not None: previous = total
            continue
        if not has_baseline or (total is not None and previous is None):
            return dict(evidence, status="missing_baseline")
        if total is not None:
            if total < previous: return dict(evidence, status="counter_reset")
            tokens += total - previous
            previous = total
        elif delta is not None and (stamp, delta) not in seen:
            tokens += delta
            seen.add((stamp, delta))
            if previous is not None: previous += delta
    return dict(evidence, status="ok", total_tokens=tokens)


def observation(result, key, function, *args):
    try:
        value = function(*args)
    except OSError:
        result.update(agy_non_cache_tokens=None, codex_non_cache_tokens=None, rate_limit_429=None, agy_allowed_next=False, token_gate_status="unavailable"); value = None
    result[key] = value
    return value


def codex_evidence(path, now):
    try:
        return codex_tokens(path, now)
    except OSError: return dict(path=str(path), status="unavailable")


def usage(argv, ledger=None, windows_wrapper=False, policy_loader=None):
    parser = argparse.ArgumentParser(prog="conflux.py usage", allow_abbrev=False)
    parser.add_argument("--ledger", required=ledger is None, default=ledger, type=Path)
    parser.add_argument("--codex-sessions-dir", type=Path)
    parser.add_argument("--codex-jsonl", action="append", type=Path, default=[])
    parser.add_argument("--agy-brain-dir", action="append", type=Path, default=[])
    parser.add_argument("--agy-log-dir", action="append", type=Path, default=[])
    parser.add_argument("--preflight", action="store_true"); parser.add_argument("--policy", type=Path); parser.add_argument("--with-unlisted", action="store_true")
    parser.add_argument("--debug-sources", action="store_true"); parser.add_argument("--now"); parser.add_argument("--session")
    args = parser.parse_args(argv)
    if args.preflight: routes = preflight(parser, args, policy_loader)
    # Default AGY/Codex directories are discovered in-process (explicit
    # --agy-brain-dir/--agy-log-dir/--codex-sessions-dir always win); the
    # POSIX wrapper no longer enumerates them in a pre-subprocess.
    windows_sources(args, strict=True)
    if args.session is not None and not args.session.strip(): parser.error("--session must not be blank")
    try:
        now = utc(args.now)
        result = window(args.ledger, now)
        if args.preflight:
            from conflux_state import host_diagnostics
            result.update(preflight_info(routes, with_unlisted=args.with_unlisted), **host_diagnostics(args.ledger))
        try:
            friction_file = Path(os.environ.get("CONFLUX_FRICTION_FILE", str(Path.home() / ".local/state/conflux/friction.md")))
            with friction_file.open(encoding="utf-8") as source:
                pending = sum(bool(line.strip()) and not line.strip().startswith("#") for line in source)
            if pending: result["pending_frictions"] = pending
        except OSError: pass
        result.update(agy_non_cache_tokens=None, codex_non_cache_tokens=None, rate_limit_429=None, agy_allowed_next=False)
        gate_ok = False
        try:
            result.update(token_gate(args.agy_brain_dir, args.agy_log_dir, args.codex_sessions_dir, now, utc, args.now is None,
                                     debug_sources=args.debug_sources))
            gate_ok = True
        except DATA_ERRORS:
            result["token_gate_status"] = "unavailable"
        if gate_ok:
            # Reuse the AGY results token_gate already computed instead of
            # rescanning both directories. token_gate runs the safety
            # monitor with warn=False, so reproduce its warning exactly once.
            if (result.get("agy_safety_monitor") or {}).get("safety_monitor_warning"):
                print("warning: AGY safety monitor rate limit or repeated Stage 3 calls", file=sys.stderr)
        else:
            # Gate unavailable (missing/damaged sources): keep the tolerant
            # display observations below exactly as before.
            log_dirs = args.agy_log_dir
            if windows_wrapper and not log_dirs:
                override = os.environ.get("CONFLUX_AGY_LOG_DIR")
                candidates = (map(Path, filter(None, override.split(os.pathsep))) if override else
                              (Path(os.environ["USERPROFILE"]) / ".gemini" / name / "log"
                               for name in ("antigravity-cli", "antigravity")))
                log_dirs = [path for path in candidates if path.is_dir()]
            if log_dirs: observation(result, "agy_safety_monitor", agy_safety_monitor, log_dirs, now, args.now is None)
            brain_dirs = args.agy_brain_dir
            if windows_wrapper and not brain_dirs:
                override = os.environ.get("CONFLUX_AGY_BRAIN_DIR")
                candidates = (map(Path, filter(None, override.split(os.pathsep))) if override else
                              (Path(os.environ["USERPROFILE"]) / ".gemini" / name / "brain"
                               for name in ("antigravity-cli", "antigravity")))
                brain_dirs = [path for path in candidates if path.is_dir()]
            if brain_dirs:
                observation(result, "agy_coordinator", agy_coordinator, brain_dirs, now, args.now is None)
        if (agy := result.get("agy_coordinator")) is not None:
            context = agy["max_turn_context_tokens"] if args.session is None else agy["session_contexts"].get(args.session, 0)
            if args.session is not None:
                agy.update(session=args.session, session_context_tokens=context)
            if context >= 80000: agy["compact_suggested"] = True
            if context >= 120000:
                agy["handoff_recommended"] = True
                print("warning: AGY context reached 120000 tokens; handoff recommended", file=sys.stderr)
            if agy["non_cache_tokens"] >= 3000000:
                agy["high_burn_warning"] = True
                print("warning: AGY five-hour non-cache usage reached 3000000 tokens", file=sys.stderr)
        if args.codex_jsonl:
            result["codex_tokens"] = [codex_evidence(path, now) for path in dict.fromkeys(p.resolve() for p in args.codex_jsonl)]
    except DATA_ERRORS as error:
        parser.error(f"cannot read usage: {error}")
    print(json.dumps(result))
    return 0
