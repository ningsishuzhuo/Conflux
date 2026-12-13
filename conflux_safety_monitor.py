import json, re, sys
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone


def agy_safety_monitor(log_dirs, now, prune_old, warn=True, strict=False):
    now = now.replace(tzinfo=now.tzinfo or timezone.utc).astimezone(timezone.utc)
    result = dict.fromkeys(("sir_flash_lite_calls", "stage3_calls",
                            "stage3_trajectory_chars", "rate_limit_429"), 0)
    start = now - timedelta(hours=5)
    prefix = re.compile(r"^[IWEF](\d{2})(\d{2}) (\d{2}:\d{2}:\d{2}\.\d+)\s+(\d+)\s+\S+\] (.*)$")
    event = re.compile(r"LLM Monitor (sir_flash_lite|severe_internal_risks_agy|sonar): (.*)")
    for directory in dict.fromkeys(p.resolve() for p in log_dirs):
        for path in directory.rglob("acp-server-*.log"):
            name = re.match(r"acp-server-(\d{4})(\d{2})(\d{2})_", path.name)
            if not name:
                continue
            try:
                if prune_old and path.stat().st_mtime < start.timestamp():
                    continue
                source = path.open(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            year, file_month = int(name[1]), int(name[2])
            pending = defaultdict(deque)
            in_window = False
            with source:
                for line in source:
                    match = prefix.match(line)
                    if not match:
                        if re.match(r"^[IWEF](?:\d{4}(?:\s|$)|[^\s:]{4}\s+\S+\s+\d+\s+\S+)", line):
                            if strict:
                                raise ValueError("invalid AGY log timestamp")
                            in_window = True
                        result["rate_limit_429"] += in_window and bool(re.search(r"\b(?:HTTP 429|RESOURCE_EXHAUSTED)\b", line, re.IGNORECASE))
                        continue
                    month, day, clock, thread, message = match.groups()
                    line_year = year + (1 if file_month == 12 and month == "01" else -1 if file_month == 1 and month == "12" else 0)
                    try:
                        stamp = datetime.strptime(f"{line_year:04d}{month}{day} {clock}", "%Y%m%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
                    except ValueError:
                        if strict:
                            raise ValueError("invalid AGY log timestamp")
                        in_window = True  # Unknown timestamp: conservatively include continuations.
                        result["rate_limit_429"] += bool(re.search(r"\b(?:HTTP 429|RESOURCE_EXHAUSTED)\b", message, re.IGNORECASE))
                        continue
                    in_window = start < stamp <= now
                    if not in_window:
                        continue
                    if re.search(r"\b(?:HTTP 429|RESOURCE_EXHAUSTED)\b", message, re.IGNORECASE):
                        result["rate_limit_429"] += 1
                    found = event.search(message)
                    if not found:
                        continue
                    monitor, detail = found.groups()
                    key = (thread, monitor)
                    trajectory = re.fullmatch(r"Trajectory formatted, length: (\d+)", detail)
                    if trajectory:
                        pending[key].append(int(trajectory[1]))
                    elif detail.startswith("Calling LLM ("):
                        if monitor == "sir_flash_lite":
                            result["sir_flash_lite_calls"] += 1
                        else:
                            result["stage3_calls"] += 1
                            result["stage3_trajectory_chars"] += pending[key].popleft() if pending[key] else 0
    if result["rate_limit_429"] or result["stage3_calls"] >= 5:
        result["safety_monitor_warning"] = True
        if warn: print("warning: AGY safety monitor rate limit or repeated Stage 3 calls", file=sys.stderr)
    return result



def agy_coordinator(brain_dirs, now, prune_old, strict=False):
    now = now.replace(tzinfo=now.tzinfo or timezone.utc).astimezone(timezone.utc)
    start = now - timedelta(hours=5)
    fields = ("input_tokens", "cache_read_tokens", "output_tokens")
    result = dict.fromkeys(("sessions", "turns", *fields, "total_tokens",
                            "max_turn_context_tokens", "cache_drops", "same_model_cache_drops",
                            "model_switch_drops"), 0)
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
                    if strict and not isinstance(row.get("type"), str):
                        raise ValueError("invalid AGY event type")
                    if row.get("type") != "PLANNER_RESPONSE":
                        continue
                    if not isinstance(row.get("created_at"), str):
                        raise ValueError("invalid AGY timestamp")
                    stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                    stamp = stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc)
                except (ValueError, AttributeError, OverflowError):
                    if strict:
                        raise ValueError("invalid AGY transcript")
                    continue
                if start < stamp <= now:
                    if strict and any(type(row.get(field)) is not int or row[field] < 0 for field in ("input_tokens", "output_tokens")):
                        raise ValueError("invalid AGY token count")
                    tokens = [value if type(value) is int and value >= 0 else 0 for value in map(row.get, fields)]
                    turns.append((stamp, *tokens[:2], row.get("model")))
                    for field, value in zip(fields, tokens):
                        result[field] += value
        if turns:
            _, inputs, cache, _ = max(reversed(turns), key=lambda turn: turn[0])
            result["max_turn_context_tokens"] = max(result["max_turn_context_tokens"], inputs + cache)
            result["sessions"] += 1
            result["turns"] += len(turns)
            turns_by_session[path.parents[2].name].extend(turns)
    contexts = result["session_contexts"] = {}
    for session, turns in turns_by_session.items():
        context = 0
        previous_model = None
        for _, inputs, cache, model in sorted(turns, key=lambda turn: turn[0]):
            dropped = context > 20000 and cache * 2 < context and inputs > 15000
            result["cache_drops"] += dropped
            if dropped:
                key = "model_switch_drops" if previous_model and model and previous_model != model else "same_model_cache_drops"
                result[key] += 1
            context = inputs + cache
            previous_model = model
        contexts[session] = context
    result["non_cache_tokens"] = result["input_tokens"] + result["output_tokens"]
    cache = result["cache_read_tokens"]
    return dict(result, total_tokens=result["non_cache_tokens"] + cache,
                cache_hit_ratio=round(cache / (result["input_tokens"] + cache), 4) if cache else 0.0)


