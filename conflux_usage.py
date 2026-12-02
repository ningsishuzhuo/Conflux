import argparse, json, os, sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path


DATA_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


def utc(value=None):
    stamp = datetime.now(timezone.utc) if value is None else datetime.fromisoformat(
        value[:-1] + "+00:00" if value.endswith("Z") else value)
    return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc)


def ledger_rows(path):
    try:
        with path.open("rb") as source:
            for number, line in enumerate(source, 1):
                try:
                    if line.strip():
                        yield json.loads(line)
                except ValueError:
                    print(f"warning: skipping damaged ledger line {number}: {path}", file=sys.stderr)
    except FileNotFoundError:
        return


def window(path, now):
    start = now - timedelta(hours=5)
    dispatches = {row["dispatch_id"]: row for row in ledger_rows(path)
                  if start < utc(row["ts"]) <= now}
    counts = Counter(row["agent"] for row in dispatches.values())
    agy, codex = counts["antigravity"], counts["codex"]
    return dict(window_hours=5, agy_calls=agy, codex_calls=codex,
                other_calls=len(dispatches) - agy - codex,
                paid_calls=sum(row.get("billing") == "paid" for row in dispatches.values()),
                total_dispatches=len(dispatches),
                agy_allowed_next=2 * (agy + 1) < codex,
                metric_kind="conflux_dispatch_proxy")


def codex_tokens(path, now):
    start = now - timedelta(hours=5)
    tokens, seen = 0, set()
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
            if total is not None:
                previous = total
            continue
        if not has_baseline or (total is not None and previous is None):
            return dict(evidence, status="missing_baseline")
        if total is not None:
            if total < previous:
                return dict(evidence, status="counter_reset")
            tokens += total - previous
            previous = total
        elif delta is not None and (stamp, delta) not in seen:
            tokens += delta
            seen.add((stamp, delta))
            if previous is not None:
                previous += delta
    return dict(evidence, status="ok", total_tokens=tokens)


def agy_coordinator(brain_dirs, now, prune_old):
    start = now - timedelta(hours=5)
    fields = ("input_tokens", "cache_read_tokens", "output_tokens")
    result = dict.fromkeys(("sessions", "turns", *fields, "total_tokens",
                            "max_turn_context_tokens", "cache_drops"), 0)
    turns_by_session = defaultdict(list)
    paths = (path for directory in dict.fromkeys(p.resolve() for p in brain_dirs)
             for path in directory.glob("*/.system_generated/logs/transcript.jsonl"))
    for path in paths:
        turns = []
        try:
            if prune_old and path.stat().st_mtime < start.timestamp():
                continue
            source = path.open("rb")
        except FileNotFoundError:
            continue
        with source:
            for line in source:
                try:
                    row = json.loads(line)
                    if row.get("type") != "PLANNER_RESPONSE" or not isinstance(row.get("created_at"), str):
                        continue
                    stamp = utc(row["created_at"])
                except (ValueError, AttributeError, OverflowError):
                    continue
                if start < stamp <= now:
                    tokens = [value if type(value) is int and value >= 0 else 0 for value in map(row.get, fields)]
                    turns.append((stamp, *tokens[:2]))
                    for field, value in zip(fields, tokens):
                        result[field] += value
        if turns:
            _, inputs, cache = max(reversed(turns), key=lambda turn: turn[0])
            result["max_turn_context_tokens"] = max(result["max_turn_context_tokens"], inputs + cache)
            result["sessions"] += 1
            result["turns"] += len(turns)
            turns_by_session[path.parents[2].name].extend(turns)
    contexts = result["session_contexts"] = {}
    for session, turns in turns_by_session.items():
        context = 0
        for _, inputs, cache in sorted(turns, key=lambda turn: turn[0]):
            result["cache_drops"] += context > 20000 and cache * 2 < context and inputs > 15000
            context = inputs + cache
        contexts[session] = context
    result["non_cache_tokens"] = result["input_tokens"] + result["output_tokens"]
    cache = result["cache_read_tokens"]
    return dict(result, total_tokens=result["non_cache_tokens"] + cache,
                cache_hit_ratio=round(cache / (result["input_tokens"] + cache), 4) if cache else 0.0)


def usage(argv, ledger=None, windows_wrapper=False):
    parser = argparse.ArgumentParser(prog="conflux.py usage", allow_abbrev=False)
    parser.add_argument("--ledger", required=ledger is None, default=ledger, type=Path)
    parser.add_argument("--codex-jsonl", action="append", type=Path, default=[])
    parser.add_argument("--agy-brain-dir", action="append", type=Path, default=[])
    parser.add_argument("--now")
    parser.add_argument("--session")
    args = parser.parse_args(argv)
    if args.session is not None and not args.session.strip():
        parser.error("--session must not be blank")
    try:
        now = utc(args.now)
        result = window(args.ledger, now)
        brain_dirs = args.agy_brain_dir
        if windows_wrapper and not brain_dirs:
            override = os.environ.get("CONFLUX_AGY_BRAIN_DIR")
            candidates = (map(Path, filter(None, override.split(os.pathsep))) if override else
                          (Path(os.environ["USERPROFILE"]) / ".gemini" / name / "brain"
                           for name in ("antigravity-cli", "antigravity")))
            brain_dirs = [path for path in candidates if path.is_dir()]
        if brain_dirs:
            agy = result["agy_coordinator"] = agy_coordinator(brain_dirs, now, args.now is None)
            context = agy["max_turn_context_tokens"] if args.session is None else agy["session_contexts"].get(args.session, 0)
            if args.session is not None:
                agy.update(session=args.session, session_context_tokens=context)
            if context >= 250000:
                agy["handoff_recommended"] = True
                print("warning: AGY context reached 250000 tokens; handoff recommended", file=sys.stderr)
            if agy["non_cache_tokens"] >= 3000000:
                agy["high_burn_warning"] = True
                print("warning: AGY five-hour non-cache usage reached 3000000 tokens", file=sys.stderr)
        if args.codex_jsonl:
            result["codex_tokens"] = [codex_tokens(path, now) for path in dict.fromkeys(p.resolve() for p in args.codex_jsonl)]
    except DATA_ERRORS as error:
        parser.error(f"cannot read usage: {error}")
    print(json.dumps(result))
    return 0
