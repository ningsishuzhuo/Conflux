import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from conflux_state import fingerprint, require, line, label, _amount_value, _is_stale_run, FAILED_RESULTS
from conflux_routing import (
    attempts, amount, remaining, stage_budget_remaining,
    stage_cap_remaining, actual_pool_id, _attempt_pool_spent, _pool_unit,
    PROFILE_COOLDOWN_SECONDS, RATE_LIMIT_429_RE, RATE_LIMIT_SUSTAINED_SECONDS,
    attempt_route, profile_key, rate_limit_429_observations,
)


_VERDICT_LINE_RE = re.compile(
    r"(?:^\s*VERDICT\s*[:：]\s*(APPROVE|REQUEST_CHANGES)(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])VERDICT\s*[:：]\s*(APPROVE|REQUEST_CHANGES)(?![A-Za-z0-9_]))", re.I)
_VERDICT_BARE_RE = re.compile(r"^\s*(APPROVE|REQUEST_CHANGES)\s*$", re.I)
_VERDICT_WORD_RE = re.compile(r"(?<![A-Za-z0-9_])(APPROVE|REQUEST_CHANGES)(?![A-Za-z0-9_])", re.I)
_TEMPLATE_VERDICT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:APPROVE\s*(?:或|or|\||/|、)\s*(?:VERDICT\s*[:：]\s*)?REQUEST_CHANGES"
    r"|REQUEST_CHANGES\s*(?:或|or|\||/|、)\s*(?:VERDICT\s*[:：]\s*)?APPROVE)(?![A-Za-z0-9_])", re.I)
_SYNC_RESULTS = ("launching", "unknown", "running")
_SUCCESS_STATES = {"succeeded", "success", "completed", "complete", "done", "passed"}
_FAILURE_STATES = {"failed", "failure", "error", "stopped", "cancelled", "canceled", "abandoned",
                   "crashed", "crash", "lost", "timeout", "timed_out", "timedout",
                   "aborted", "killed", "terminated"}
_RUNNING_STATES = {"running", "in_progress", "in-progress", "launching", "pending", "queued",
                   "dispatched", "started", "working", "active", "live"}
_TEXT_KEYS = ("body", "text", "content", "message", "subject", "summary", "output", "details",
              "report", "resultText", "result_text", "workerDone", "worker_done", "notes", "evidence")


def _walk_strings(obj, key=None):
    if isinstance(obj, str):
        yield key, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_strings(v, k)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk_strings(v, key)


def _walk_strings_deep(obj, key=None, depth=0):
    """Walk strings, also unpacking JSON-encoded string values."""
    if isinstance(obj, str):
        yield key, obj
        if depth < 5:
            stripped = obj.lstrip()
            if stripped[:1] in ("{", "["):
                try:
                    nested = json.loads(stripped)
                except ValueError:
                    return
                yield from _walk_strings_deep(nested, key, depth + 1)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_strings_deep(v, k, depth)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk_strings_deep(v, key, depth)


def _verdict_from_text(text):
    if not isinstance(text, str):
        return None
    for line_text in text.splitlines() or [text]:
        # Skip explicit two-choice prompt/template lines (e.g. "APPROVE 或 REQUEST_CHANGES"),
        # without swallowing real verdicts such as "VERDICT: REQUEST_CHANGES — not APPROVE".
        if _TEMPLATE_VERDICT_RE.search(line_text):
            continue
        match = _VERDICT_LINE_RE.search(line_text)
        if match:
            return (match.group(1) or match.group(2)).upper()
        match = _VERDICT_BARE_RE.search(line_text)
        if match:
            return match.group(1).upper()
    return None


def _extract_verdict(data, priority_text=None):
    for key, text in _walk_strings_deep(data):
        if isinstance(key, str) and key.lower() in ("verdict", "reviewverdict"):
            value = text.strip().upper()
            if value in ("APPROVE", "REQUEST_CHANGES"):
                return value
    for key, text in _walk_strings_deep(data):
        verdict = _verdict_from_text(text)
        if verdict:
            return verdict
    if isinstance(priority_text, str):
        return _verdict_from_text(priority_text)
    return None


def _priority_text(data):
    by_key = {}
    for key, text in _walk_strings(data):
        if isinstance(key, str) and text.strip():
            by_key.setdefault(key.lower(), text)
            stripped = text.lstrip()
            if stripped.startswith(("{", "[")):
                try:
                    nested = json.loads(stripped)
                except ValueError:
                    continue
                for nkey, ntext in _walk_strings(nested):
                    if isinstance(nkey, str) and ntext.strip():
                        by_key.setdefault(nkey.lower(), ntext)
    for key in _TEXT_KEYS:
        if by_key.get(key.lower()):
            return by_key[key.lower()]
    return None


def _sanitize_evidence(text, dispatch, state=None):
    state_text = state or "succeeded"
    status = "failed" if state_text.lower() in _FAILURE_STATES else "succeeded"
    fallback = f"orca worker-show {status} dispatch={dispatch} state={state_text}"
    raw = text if isinstance(text, str) and text.strip() else fallback
    cleaned = re.sub(r"(?i)\b(token|secret|password|api[_-]?key)\s*[:=]\s*\S+", r"\1=隐藏", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = "".join(ch for ch in cleaned if ch == " " or ord(ch) >= 32)
    return (cleaned or fallback)[:240]


def _state_text(value):
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def parse_worker_show(data, dispatch_id=None):
    """Parse real `worker-show --json` output (concise and --full shapes).

    Measured locally: concise result carries flat ``dispatchId``/``state``/
    ``liveness``; --full carries ``result.dispatch.status``,
    ``result.worker.state`` and ``result.projection.liveness.verdict``.
    Termination success comes only from those state fields, never from body
    text; body-like strings are used solely for evidence and review verdict.
    """
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    root = data.get("result") if isinstance(data.get("result"), dict) else data
    worker = root.get("worker") if isinstance(root.get("worker"), dict) else {}
    dispatch_rec = root.get("dispatch") if isinstance(root.get("dispatch"), dict) else {}
    projection = root.get("projection") if isinstance(root.get("projection"), dict) else {}
    stage = projection.get("stage") if isinstance(projection.get("stage"), dict) else {}
    ids = [v for v in (root.get("dispatchId"), root.get("dispatch_id"), dispatch_rec.get("id"))
           if isinstance(v, str) and v]
    if dispatch_id and ids and dispatch_id not in ids:
        return None
    primary = [_state_text(v) for v in (
        root.get("state"), worker.get("state"), projection.get("outcome"),
        stage.get("worker"), root.get("outcome"))]
    secondary = [_state_text(v) for v in (
        dispatch_rec.get("status"), root.get("status"), worker.get("status"),
        worker.get("stage"))]
    primary = [v for v in primary if v]
    secondary = [v for v in secondary if v]
    liveness = []
    for value in (root.get("liveness"), projection.get("liveness"), worker.get("liveness")):
        if isinstance(value, dict):
            liveness.append(_state_text(value.get("verdict")))
        else:
            liveness.append(_state_text(value))
    observation = root.get("observation") if isinstance(root.get("observation"), dict) else {}
    liveness.append(_state_text(observation.get("status")))
    liveness = [v for v in liveness if v]

    def tier(states, success):
        if any(v in _FAILURE_STATES for v in states):
            return False
        if any(v in _RUNNING_STATES for v in states):
            return False
        return any(v in success for v in states)

    if primary:
        succeeded = tier(primary, _SUCCESS_STATES)
    elif secondary:
        succeeded = tier(secondary, _SUCCESS_STATES | {"settled"})
    elif "exited" in liveness:
        succeeded = True
    else:
        succeeded = False
    failed = any(v in _FAILURE_STATES for v in (*primary, *secondary, *liveness))
    text = _priority_text(root)
    state = (primary or secondary or [None])[0] if (primary or secondary) else None
    observations = rate_limit_429_observations(root)
    rate_limited = bool(observations) or any(
        RATE_LIMIT_429_RE.search(value)
        for _key, value in _walk_strings_deep(root) if isinstance(value, str))
    return dict(succeeded=succeeded, failed=failed, state=state, liveness=(liveness or [None])[0],
                dispatchId=(dispatch_id or (ids or [None])[0]), text=text,
                verdict=_extract_verdict(root, text),
                rateLimited429=rate_limited,
                rateLimit429Since=(observations or [None])[0],
                rateLimit429Last=(observations or [None])[-1],
                rateLimit429Duration=((observations[-1] - observations[0]) if observations else 0),
                evidence=_sanitize_evidence(text, dispatch_id or (ids or ["unknown"])[0], state))


def _attempt_environment(a, default="local"):
    plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
    observed = a.get("observed") if isinstance(a.get("observed"), dict) else {}
    for value in (plan.get("environment"), a.get("environment"), observed.get("environment"), default):
        if isinstance(value, str) and value.strip():
            try:
                env = label(value.strip())
            except Exception:
                continue
            if not env.startswith("-"):
                return env
    return "local"


def _stdout_text(out):
    if isinstance(out, dict):
        return out
    if isinstance(out, bytes):
        return out.decode("utf-8", "replace")
    return out if isinstance(out, str) else None


def _epoch_or_none(value):
    if type(value) in (int, float) and value == value and value not in (float("inf"), float("-inf")):
        return int(value)
    return None


def _record_profile_cooldown(s, a, now, first, last, card=None):
    """Record the 5-minute cooldown for this attempt's specific profile.

    Returns True only when a fresh cooldown is written; an already-active
    cooldown for the profile is left to expire on its original schedule.
    """
    agent, profile, model = attempt_route(a, card)
    key = profile_key(agent, profile)
    if key is None or not isinstance(s, dict):
        return False
    now = int(now)
    stored = s.get("profileCooldowns") if isinstance(s.get("profileCooldowns"), dict) else {}
    existing = stored.get(key) if isinstance(stored.get(key), dict) else None
    if existing is not None:
        existing_until = _epoch_or_none(existing.get("until"))
        if existing_until is not None and existing_until > now:
            return False
    until = now + PROFILE_COOLDOWN_SECONDS
    rec = dict(agent=agent, profile=profile, model=model, since=int(first),
               lastSeen=int(last), detectedAt=now, until=until,
               reason="http_429_sustained")
    if isinstance(a.get("dispatch"), str) and a["dispatch"].strip():
        rec["dispatch"] = a["dispatch"]
    stored[key] = rec
    s["profileCooldowns"] = stored
    a["profileCooldownUntil"] = until
    a["rateLimitCooldown"] = dict(rec)
    return True


def _observe_rate_limit_429(s, a, parsed, now, card=None):
    """Track sustained HTTP 429 on one attempt; True on a reportable change.

    Reportable means the first 429 sighting was just recorded or a profile
    cooldown was just written, so ``pull_sync`` callers persist the state.
    A span is sustained only when first-to-last sightings exceed
    ``RATE_LIMIT_SUSTAINED_SECONDS`` -- a lone 429 mention never cools a
    profile.  Timestamps inside the worker-show payload count directly;
    otherwise sightings accumulate across polls via the attempt fields.
    """
    if not isinstance(a, dict) or not parsed or not parsed.get("rateLimited429"):
        return False
    now = int(now)
    existing_first = _epoch_or_none(a.get("rateLimit429Since"))
    existing_last = _epoch_or_none(a.get("rateLimit429LastSeen"))
    payload_first = _epoch_or_none(parsed.get("rateLimit429Since"))
    payload_last = _epoch_or_none(parsed.get("rateLimit429Last"))
    first_candidates = [v for v in (existing_first, payload_first) if v is not None]
    last_candidates = [v for v in (existing_last, payload_last) if v is not None]
    if payload_last is None:
        # No payload timestamp: this poll itself is the latest sighting.
        last_candidates.append(now)
    first = min(first_candidates) if first_candidates else now
    last = max(last_candidates) if last_candidates else now
    newly_seen = existing_first is None
    a["rateLimit429Since"] = first
    a["rateLimit429LastSeen"] = last
    a["rateLimit429Count"] = (a.get("rateLimit429Count") if type(a.get("rateLimit429Count")) is int else 0) + 1
    recorded = False
    if last - first > RATE_LIMIT_SUSTAINED_SECONDS:
        recorded = _record_profile_cooldown(s, a, now, first, last, card)
    return newly_seen or recorded


observe_rate_limit_429 = _observe_rate_limit_429


def _run_orca(cmd, timeout=15, runner=None):
    """Run one read-only Orca query through ``runner``/subprocess; None on failure."""
    try:
        if callable(runner):
            try:
                return runner(cmd, capture_output=True, text=True, timeout=timeout)
            except TypeError:
                return runner(cmd)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def fetch_worker_show(dispatch, environment="local", timeout=15, runner=None):
    """Run one read-only worker-show query; None on any failure (safe degrade)."""
    if not isinstance(dispatch, str) or not dispatch.strip() or dispatch.startswith("-"):
        return None
    try:
        env = label(environment if isinstance(environment, str) and environment.strip()
                    and not environment.startswith("-") else "local")
    except Exception:
        env = "local"
    cmd = [shutil.which("orca") or "orca", "orchestration", "worker-show",
           "--dispatch", dispatch, "--environment", env, "--json"]
    completed = _run_orca(cmd, timeout=timeout, runner=runner)
    if completed is None:
        return None
    if isinstance(completed, dict):
        data = completed
    else:
        if getattr(completed, "returncode", 0):
            return None
        data = _stdout_text(getattr(completed, "stdout", None))
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                return None
    try:
        return parse_worker_show(data, dispatch)
    except Exception:
        return None


def _find_messages(data):
    """Locate the message list in an inbox --json payload (liberal shapes)."""
    if isinstance(data, list):
        return data if all(isinstance(x, dict) for x in data) else []
    if isinstance(data, dict):
        for key in ("messages", "inbox", "rows", "items", "data", "result"):
            value = data.get(key)
            if isinstance(value, list) and all(isinstance(x, dict) for x in value):
                return value
        for value in data.values():
            found = _find_messages(value)
            if found:
                return found
    return []


def _collect_dispatch_ids(obj, keys, found, depth=0):
    """Collect string values of ``keys`` anywhere in obj, unpacking JSON strings."""
    if depth > 8:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key.lower() in keys:
                if isinstance(value, str):
                    text = value.strip()
                    if text[:1] in ("{", "["):
                        try:
                            _collect_dispatch_ids(json.loads(text), keys, found, depth + 1)
                            continue
                        except ValueError:
                            pass
                    if text:
                        found.append(text)
                elif isinstance(value, (dict, list, tuple)):
                    _collect_dispatch_ids(value, keys, found, depth + 1)
            else:
                _collect_dispatch_ids(value, keys, found, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            _collect_dispatch_ids(value, keys, found, depth + 1)
    elif isinstance(obj, str):
        text = obj.lstrip()
        if text[:1] in ("{", "["):
            try:
                _collect_dispatch_ids(json.loads(text), keys, found, depth + 1)
            except ValueError:
                pass


def _message_dispatches(msg):
    """Explicit dispatch identifiers win over ``from`` sender handles."""
    explicit = []
    _collect_dispatch_ids(msg, ("dispatchid", "dispatch_id", "dispatch"), explicit)
    explicit = list(dict.fromkeys(d for d in explicit if d))
    if explicit:
        return explicit
    senders = []
    _collect_dispatch_ids(msg, ("from", "from_handle", "fromhandle"), senders)
    return list(dict.fromkeys(d for d in senders if d))


def _inbox_verdicts(messages):
    """Map dispatchId -> verdict from worker_done bodies in inbox rows."""
    verdicts = {}
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        if isinstance(mtype, str) and mtype.strip() and mtype.strip() != "worker_done":
            continue
        dispatches = [d[9:] if d.startswith("dispatch:") else d
                      for d in _message_dispatches(msg) if d]
        if not dispatches:
            continue
        text = _priority_text(msg)
        verdict = _verdict_from_text(text) or _extract_verdict(msg, text)
        if not verdict:
            continue
        for dispatch in dispatches:
            verdicts.setdefault(dispatch, verdict)
    return verdicts


def fetch_inbox_verdicts(environment="local", timeout=15, runner=None):
    """Read-only inbox pull mapped dispatchId->VERDICT; {} on any failure."""
    try:
        env = label(environment if isinstance(environment, str) and environment.strip()
                    and not environment.startswith("-") else "local")
    except Exception:
        env = "local"
    cmd = [shutil.which("orca") or "orca", "orchestration", "inbox",
           "--environment", env, "--json", "--full"]
    completed = _run_orca(cmd, timeout=timeout, runner=runner)
    if completed is None or isinstance(completed, dict):
        data = completed
    else:
        if getattr(completed, "returncode", 0):
            return {}
        data = _stdout_text(getattr(completed, "stdout", None))
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                return {}
    try:
        return _inbox_verdicts(_find_messages(data))
    except Exception:
        return {}


def pull_sync(s, environment=None, timeout=15, runner=None, **kw):
    """Derive receipts from Orca for in-flight attempts; returns synced dispatches.

    Only a terminated-success worker-show state may settle an attempt to
    ``done``; body text never creates termination and never triggers accept.
    Review-node verdicts are copied onto the review attempt only.
    """
    if isinstance(environment, dict):
        q = environment
        environment = q.get("environment") or q.get("syncEnvironment") or kw.get("env")
    elif environment is None:
        environment = kw.get("env")
    if runner is None and callable(kw.get("run")):
        runner = kw["run"]
    ctx_only = kw.get("ctx_only") is True
    synced = []
    pending_verdicts = []
    now = int(time.time())
    for node in (s.get("nodes") or {}).values():
        if not isinstance(node, dict):
            continue
        card = node.get("card") if isinstance(node.get("card"), dict) else {}
        for a in node.get("attempts") or []:
            if not isinstance(a, dict) or a.get("result") not in _SYNC_RESULTS:
                continue
            dispatch = a.get("dispatch")
            if not isinstance(dispatch, str) or not dispatch.strip() or dispatch.startswith("-"):
                continue
            if ctx_only and not re.fullmatch(r"ctx[_A-Za-z0-9-]{1,120}", dispatch):
                continue
            env = environment if isinstance(environment, str) and environment.strip() else None
            parsed = fetch_worker_show(dispatch, env or _attempt_environment(a),
                                       timeout=timeout, runner=runner)
            if not parsed:
                continue
            # A still-running worker reporting sustained HTTP 429 cools its
            # specific profile (5 min) so the next dispatch/retry prefers an
            # uncooled sibling; termination still requires a success state.
            observed_429 = _observe_rate_limit_429(s, a, parsed, now, card)
            if not parsed.get("succeeded"):
                if parsed.get("failed"):
                    a["result"] = "failed"
                    a["stopped"] = True
                    a["end"] = now
                    a["evidence"] = parsed["evidence"]
                    if not a.get("message"):
                        suffix = re.sub(r"[^\w.-]", "-", dispatch)[:80]
                        a["message"] = f"orca-pull-{suffix}" if suffix else "orca-pull"
                    a["receiptSource"] = "orca-worker-show"
                    if isinstance(parsed.get("state"), str) and parsed["state"].strip():
                        a["failureState"] = parsed["state"]
                    synced.append(dispatch)
                elif observed_429:
                    synced.append(dispatch)
                continue
            if a.get("result") not in _SYNC_RESULTS:
                continue
            a["result"] = "done"
            a["stopped"] = True
            a["end"] = now
            a["dispatch"] = dispatch
            a["evidence"] = parsed["evidence"]
            if not a.get("message"):
                suffix = re.sub(r"[^\w.-]", "-", dispatch)[:80]
                a["message"] = f"orca-pull-{suffix}" if suffix else "orca-pull"
            a["receiptSource"] = "orca-worker-show"
            if card.get("role") == "review" and parsed.get("verdict"):
                a["verdict"] = parsed["verdict"]
            elif card.get("role") == "review" and not a.get("verdict"):
                # worker-show carries no body on this host: fall back to the
                # read-only inbox worker_done body (never auto-accepts).
                pending_verdicts.append((a, dispatch, env or _attempt_environment(a)))
            synced.append(dispatch)
    if pending_verdicts:
        by_env = {}
        for attempt, dispatch, env in pending_verdicts:
            by_env.setdefault(env, []).append((attempt, dispatch))
        for env, items in by_env.items():
            verdicts = fetch_inbox_verdicts(env, timeout=timeout, runner=runner)
            for attempt, dispatch in items:
                if dispatch in verdicts and not attempt.get("verdict"):
                    attempt["verdict"] = verdicts[dispatch]
                    attempt["verdictSource"] = "orca-inbox"
    return synced


sync_from_orca = pull_sync
derive_receipts = pull_sync
sync_receipts = pull_sync
pull_receipts = pull_sync
sync_run = pull_sync
_pull_sync = pull_sync
worker_show = fetch_worker_show
_worker_show = fetch_worker_show
_parse_worker_show = parse_worker_show


def _record_actual_costs(a, q):
    plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
    plan_cur = plan.get("currency") or plan.get("unit") or a.get("currency") or a.get("unit")
    plan_coord_cur = plan.get("coordCurrency") or plan_cur
    if q.get("currency") is not None and plan_cur is not None:
        require(q["currency"] == plan_cur, "currency_mismatch")
    if q.get("execCurrency") is not None and plan_cur is not None:
        require(q["execCurrency"] == plan_cur, "currency_mismatch")
    if q.get("coordCurrency") is not None and plan_coord_cur is not None:
        require(q["coordCurrency"] == plan_coord_cur, "currency_mismatch")
    if q.get("execCurrency") is not None and q.get("coordCurrency") is not None:
        require(q["execCurrency"] == q["coordCurrency"], "currency_mismatch")
    has_coord = "coordActual" in q and q["coordActual"] is not None
    has_exec = "execActual" in q and q["execActual"] is not None
    has_total = "actual" in q and q["actual"] is not None
    if has_total:
        require(_amount_value(q["actual"]), "invalid_field:actual")
    if has_coord:
        require(_amount_value(q["coordActual"]), "invalid_field:coordActual")
    if has_exec:
        require(_amount_value(q["execActual"]), "invalid_field:execActual")
    coord_a = amount(q["coordActual"]) if has_coord else None
    exec_a = amount(q["execActual"]) if has_exec else None
    total_a = amount(q["actual"]) if has_total else None
    if has_coord and has_exec:
        combined = round(coord_a + exec_a, 6)
        if has_total:
            require(abs(combined - total_a) <= 1e-6, "invalid_field:actual")
        else:
            total_a = combined
    if has_coord:
        a["coordActual"] = coord_a
    if has_exec:
        a["execActual"] = exec_a
    if total_a is not None:
        a["actual"] = total_a


def _unlock_mode(node):
    return node["card"].get("unlock", "accept")


def _remote_pr_card(card):
    if not isinstance(card, dict): return False
    source = card.get("source") if isinstance(card, dict) else None
    return (card.get("role") == "review" and card.get("permission") == "read"
            and isinstance(source, dict) and source.get("kind") == "remote-pr")


def _dep_done(s, dep):
    dep_node = s["nodes"][dep]
    attempts_list = dep_node.get("attempts") or []
    latest = attempts_list[-1] if attempts_list else None
    return bool(latest and latest.get("result") == "done" and not latest.get("invalidated")
                and dep_node.get("acceptance") not in ("returned", "void"))


def _dep_satisfied(s, node, dep):
    if _unlock_mode(node) == "receipt":
        return _dep_done(s, dep)
    return s["nodes"][dep].get("acceptance") in ("passed", "waived")


def _require_intent_deps(s, node):
    for dep in node["card"].get("deps", []):
        if _unlock_mode(node) == "receipt":
            require(_dep_done(s, dep), f"dep_not_done:{dep}")
        else:
            require(s["nodes"][dep].get("acceptance") in ("passed", "waived"),
                    f"dep_not_accepted:{dep}")


def _require_accept_deps(s, node):
    if _unlock_mode(node) != "accept":
        return
    for dep in node["card"].get("deps", []):
        require(s["nodes"][dep].get("acceptance") in ("passed", "waived"),
                f"dep_not_accepted:{dep}")


def _invalidate_dependents(s, seeds, changed_scope=None, invalidate_high_risk=False):
    invalid = set(seeds)
    if changed_scope:
        raw = [changed_scope] if isinstance(changed_scope, str) else changed_scope
        require(isinstance(raw, list) and raw and all(line(v) for v in raw),
                "invalid_field:changedScope")
        scope_set = set(raw)
        for name, child in s["nodes"].items():
            if name in seeds:
                continue
            c_scope = child["card"].get("scope")
            c_scopes = set([c_scope] if isinstance(c_scope, str) else (c_scope or []))
            if scope_set.intersection(c_scopes) or (invalidate_high_risk and child["card"]["risk"] == "high" and not c_scopes):
                invalid.add(name)
                if child["attempts"]:
                    child["attempts"][-1]["invalidated"] = True
                    child["acceptance"] = "void"
                elif child["acceptance"] == "passed":
                    child["acceptance"] = "void"
    changed = True
    while changed:
        changed = False
        for name, child in s["nodes"].items():
            if name not in invalid and invalid.intersection(child["card"]["deps"]):
                invalid.add(name)
                changed = True
                if child["attempts"]:
                    child["attempts"][-1]["invalidated"] = True
                    child["acceptance"] = "void"
                elif child["acceptance"] == "passed":
                    child["acceptance"] = "void"


def _latest_done(attempts):
    for a in reversed(attempts or []):
        if isinstance(a, dict) and a.get("result") == "done" and not a.get("invalidated"):
            return a
    return None


def _attempt_verdict(a):
    if not isinstance(a, dict):
        return None
    for key in ("verdict", "reviewVerdict", "review"):
        value = a.get(key)
        if isinstance(value, str) and value.strip().upper() in ("APPROVE", "REQUEST_CHANGES"):
            return value.strip().upper()
    for key in ("evidence", "message"):
        verdict = _verdict_from_text(a.get(key))
        if verdict:
            return verdict
    return None


def _review_names(s, node_name):
    return [name for name, n in (s.get("nodes") or {}).items()
            if name != node_name and isinstance(n, dict)
            and isinstance(n.get("card"), dict) and n["card"].get("role") == "review"]


def _related_reviewers(s, node_name):
    """Review nodes bound to ``node_name``: explicit links, direct deps
    downstream reviewers, and dependency-free independent reviewers.

    A review node that declares explicit review targets is bound only to those
    targets, never to unrelated nodes merely because it has no deps.
    """
    nodes = s.get("nodes") or {}
    matched = []
    for name in _review_names(s, node_name):
        card = nodes[name]["card"]
        deps = card.get("deps") or []
        targets = []
        declared = False
        for key in ("reviewOf", "reviews", "target", "subject", "for", "reviewFor"):
            if key not in card or card[key] is None:
                continue
            value = card[key]
            if isinstance(value, str):
                if value.strip():
                    declared = True
                    targets.append(value.strip())
            elif isinstance(value, (list, tuple)):
                values = [v.strip() for v in value if isinstance(v, str) and v.strip()]
                if values:
                    declared = True
                    targets.extend(values)
        if declared:
            if node_name in targets:
                matched.append(name)
        elif node_name in deps or not deps:
            matched.append(name)
    return matched


def _explicit_reviewer(s, node_name, q):
    explicit = q.get("reviewNode") if isinstance(q, dict) else None
    if explicit is None:
        return None
    nodes = s.get("nodes") or {}
    card = nodes.get(explicit, {}).get("card") if isinstance(explicit, str) else None
    require(isinstance(explicit, str) and explicit in nodes and explicit != node_name
            and isinstance(card, dict) and card.get("role") == "review",
            "invalid_field:reviewNode")
    return explicit


def _matched_reviewer(s, node_name, q):
    explicit = _explicit_reviewer(s, node_name, q)
    if explicit is not None:
        return explicit
    matched = _related_reviewers(s, node_name)
    return matched[0] if matched else None


def _reviewer_latest(s, name, history):
    latest = _latest_done(s["nodes"][name].get("attempts"))
    require(latest is not None, "accept_review_not_approved")
    dispatch = latest.get("dispatch")
    require(isinstance(dispatch, str) and dispatch.strip(),
            "accept_review_not_approved")
    for a in history:
        if a.get("result") == "done":
            require(dispatch != a.get("dispatch"), "reviewer_matches_implementer")
    return latest


def _source_review(s, node_name, node, history, q):
    """Return the reviewer node name if its sourced verdict approves.

    Any related reviewer's latest done REQUEST_CHANGES vetoes the accept;
    without an explicit ``reviewNode`` every related reviewer must approve.
    A review node accepting itself may not bypass its own REQUEST_CHANGES
    via the legacy self-filled fields.  When a review node exists in the
    DAG but none is related, the legacy fallback is forbidden.
    """
    target_card = node.get("card") if isinstance(node.get("card"), dict) else {}
    explicit = _explicit_reviewer(s, node_name, q)
    if explicit is not None:
        veto = _related_reviewers(s, node_name)
        for name in veto:
            latest = _latest_done(s["nodes"][name].get("attempts"))
            require(not latest or _attempt_verdict(latest) != "REQUEST_CHANGES",
                    "accept_review_not_approved")
        latest = _reviewer_latest(s, explicit, history)
        require(_attempt_verdict(latest) == "APPROVE", "accept_review_not_approved")
        return explicit
    if target_card.get("role") == "review":
        latest = _latest_done(node.get("attempts"))
        if latest is not None and _attempt_verdict(latest) == "REQUEST_CHANGES":
            require(False, "accept_review_not_approved")
        return node_name if latest is not None and _attempt_verdict(latest) == "APPROVE" else None
    matched = _related_reviewers(s, node_name)
    if not matched:
        require(not _review_names(s, node_name), "accept_review_not_approved")
        return None
    chosen = None
    for name in matched:
        latest = _reviewer_latest(s, name, history)
        require(_attempt_verdict(latest) == "APPROVE", "accept_review_not_approved")
        chosen = name if chosen is None else chosen
    return chosen


def _accept_author_check(s, node, history, q):
    """Block coordinator self-review and unreworked REQUEST_CHANGES acceptance."""
    owner = s.get("owner")
    for key in ("reviewerOwner", "reviewSession"):
        if key in q and q[key] is not None:
            require(label(q[key]) != owner, "reviewer_matches_coordinator")
    if q.get("reviewDispatch") is not None:
        reviewer = label(q["reviewDispatch"])
        for a in history:
            if a.get("result") == "done":
                require(reviewer != a.get("dispatch"), "reviewer_matches_implementer")
    if q["state"] == "waived":
        return
    waived = q.get("waived") is True or q.get("highRiskConfirmed") is True
    if waived:
        reason = q.get("waiveReason", q.get("reason"))
        require(isinstance(reason, str) and reason.strip(), "missing_field:waiveReason")
        return
    if q["state"] != "passed":
        return

    def _is_change(f):
        return isinstance(f, dict) and (
            f.get("state") in ("pending", "REQUEST_CHANGES")
            or f.get("review") == "REQUEST_CHANGES"
            or "REQUEST_CHANGES" in str(f.get("reason", "")))

    def _reworked(source):
        ref = source.get("attempt")
        at = source.get("time", 0)
        done = [(i, a) for i, a in enumerate(history)
                if a.get("result") == "done" and not a.get("invalidated")]
        if ref is not None:
            src = next((j for j, x in enumerate(history) if x.get("attempt") == ref), None)
            if src is not None:
                return any(i > src for i, _ in done)
        if not at:
            return False
        ref_time = next((x.get("end", x.get("start", 0)) for x in history
                         if x.get("attempt") == ref), at) if ref is not None else at
        return any(a.get("end", a.get("start", 0)) > ref_time for _, a in done)

    sources = [f for f in node.get("feedback", []) if _is_change(f)]
    sources += [r for r in node.get("reviews", []) if isinstance(r, dict)
                and (r.get("review") == "REQUEST_CHANGES" or r.get("state") == "returned")]
    for source in sources:
        if "attempt" not in source and "time" not in source:
            done = [a for a in history if a.get("result") == "done"]
            require(len(done) > 1, "rework_required_after_request_changes")
        else:
            require(_reworked(source), "rework_required_after_request_changes")


def event(op, s, q, runs):
    node = s["nodes"][q["node"]]
    history = node["attempts"]
    now = int(time.time())
    if op == "intent":
        require(not any(a["result"] in ("unknown", "launching") and a["epoch"] != s["epoch"] for a in history), "inflight_attempt")
        if "route" in node["card"]:
            plan = q["plan"]["route"]
            require([plan[k] for k in ("agent", "profile", "model")] == node["card"]["route"],
                    "route_mismatch")
        require(q.get("authorized") is True, "invalid_field:authorized")
        require(node["acceptance"] not in ("passed", "waived"), "invalid_field:acceptance")
        raw_skips = q.get("untrackFiles") or []
        require(isinstance(raw_skips, list) and all(isinstance(p, str) for p in raw_skips),
                "invalid_field:untrackFiles")
        _require_intent_deps(s, node)
        a = {k: label(q[k]) for k in ("action", "attempt", "pool")}
        a["target"] = label(q.get("target"), "invalid_field:target")
        for old in attempts(runs):
            require(old["attempt"] != a["attempt"], "duplicate_attempt")
            if old["target"] == a["target"]:
                require(old["result"] != "unknown", "target_conflict")
                if old["action"] == a["action"]:
                    require((old["result"] == "absent" or old["result"] in FAILED_RESULTS)
                            and old in history, "target_conflict")
        if history and history[-1]["result"] == "absent":
            require(q.get("takeover") is True and sum(x["result"] == "absent" for x in history) == 1,
                    "takeover_required")
            require(all(history[-1][k] == a[k] for k in ("action", "target")), "takeover_mismatch")
        elif history and history[-1]["result"] in ("unknown", "launching"):
            require(False, "inflight_attempt")
        elif history and history[-1]["result"] in FAILED_RESULTS:
            require(node["card"]["role"] != "operate", "lane_upgrade_required")
        elif history:
            require(history[-1]["result"] == "done" and node["acceptance"] in ("returned", "void"),
                    "invalid_field:acceptance")
            require(node["card"]["role"] != "operate", "lane_upgrade_required")
            require(q.get("reworkConfirmed") is True, "rework_not_confirmed")
            rounds = sum(x["result"] == "done" for x in history)
            require(rounds <= 3 and (rounds < 3 or q.get("fresh") is True),
                    "rework_required_after_request_changes")
        pools = q.get("pools")
        pool_cfg = pools.get(a["pool"]) if isinstance(pools, dict) and isinstance(pools.get(a["pool"]), dict) else None
        if pool_cfg is not None:
            pool_view = dict(pool_cfg)
            for k in ("balance", "closing", "expires", "sharedPool", "unit", "currency",
                      "reserves", "coordReserves", "coordPerWork", "coordBurnRate",
                      "burnUnit", "coordBurnUnit", "capacity", "capacityUnit",
                      "windowSeconds", "resetAt", "burnTrusted", "burnMeasured",
                      "burnSamples", "frozen", "rateLimitUntil", "rateLimit429"):
                if k in q and q[k] is not None:
                    pool_view[k] = q[k]
        else:
            pool_view = q
        exec_unit, exec_unit_ok = _pool_unit(pool_view)
        require(exec_unit_ok, "unit_mismatch")
        exec_unmetered = pool_view.get("unmetered") is True or (
            isinstance(pools, dict) and isinstance(pools.get(a["pool"]), dict)
            and pools[a["pool"]].get("unmetered") is True)

        def _pool_free(cfg, unmetered, pool_name):
            if unmetered:
                return float("inf")
            return remaining(pool_name, cfg, runs, pools=pools, s=s, node_name=q["node"])

        exec_res = amount(q["reserve"])
        coord_res = amount(q["coordReserve"]) if q.get("coordReserve") is not None else 0.0
        if "plan" in q and isinstance(q["plan"], dict):
            require(0 <= exec_res and 0 < exec_res + coord_res, "invalid_field:reserve")
            require(exec_res <= _pool_free(pool_view, exec_unmetered, a["pool"]),
                    "insufficient_pool_free")
            stage_free = stage_budget_remaining(s, q["node"], a["pool"], pools=pools, p=pool_view)
            if stage_free is not None:
                require(exec_res <= stage_free, "budget_exceeded")
            is_cross = bool(q.get("coordPool") and q.get("coordSharedPool") != q.get("sharedPool"))
            coord_pool = q.get("coordPool")
            coord_shared = q.get("coordSharedPool")
        else:
            exec_shared = actual_pool_id(a["pool"], pool_view)
            coord_pool = q.get("coordPool") or s.get("coordPool")
            is_cross = False
            coord_shared = None
            coord_cfg = None
            if coord_res > 0 and coord_pool is not None:
                coord_pool = label(coord_pool)
                if isinstance(pools, dict) and isinstance(pools.get(coord_pool), dict):
                    coord_cfg = pools[coord_pool]
                elif coord_pool == a["pool"]:
                    coord_cfg = pool_view
                require(isinstance(coord_cfg, dict), "invalid_field:coordPool")
                coord_unit, coord_unit_ok = _pool_unit(coord_cfg)
                require(coord_unit_ok, "unit_mismatch")
                coord_shared = label(q["coordSharedPool"]) if q.get("coordSharedPool") is not None else actual_pool_id(coord_pool, coord_cfg)
                if coord_shared != exec_shared:
                    is_cross = True
                    if exec_unit or coord_unit:
                        require(exec_unit == coord_unit, "currency_mismatch")
            if is_cross:
                require(0 <= exec_res and 0 < exec_res + coord_res, "invalid_field:reserve")
                require(exec_res <= _pool_free(pool_view, exec_unmetered, a["pool"]),
                    "insufficient_pool_free")
                coord_unmetered = coord_cfg.get("unmetered") is True if isinstance(coord_cfg, dict) else False
                require(coord_res <= _pool_free(coord_cfg, coord_unmetered, coord_pool),
                        "insufficient_pool_free")
                if isinstance(s.get("budget"), dict):
                    require(a["pool"] in s["budget"] and coord_pool in s["budget"],
                            "invalid_field:budget")
                    exec_spent = sum(_attempt_pool_spent(x, a["pool"]) for x in attempts({"run": s}))
                    coord_spent = sum(_attempt_pool_spent(x, coord_pool) for x in attempts({"run": s}))
                    require(exec_res <= amount(s["budget"][a["pool"]]) - exec_spent, "budget_exceeded")
                    require(coord_res <= amount(s["budget"][coord_pool]) - coord_spent, "budget_exceeded")
                stage_exec = stage_budget_remaining(s, q["node"], a["pool"], pools=pools, p=pool_view)
                if stage_exec is not None:
                    require(exec_res <= stage_exec, "budget_exceeded")
                stage_coord = stage_budget_remaining(s, q["node"], coord_pool, pools=pools, p=coord_cfg)
                if stage_coord is not None:
                    require(coord_res <= stage_coord, "budget_exceeded")
                cap_rem = stage_cap_remaining(s, q["node"], pool=a["pool"], pools=pools, p=pool_view)
                if cap_rem is not None:
                    require(exec_res + coord_res <= cap_rem, "budget_exceeded")
            else:
                require(0 < exec_res, "invalid_field:reserve")
                require(exec_res <= _pool_free(pool_view, exec_unmetered, a["pool"]),
                        "insufficient_pool_free")
                if isinstance(s.get("budget"), dict):
                    require(a["pool"] in s["budget"], "invalid_field:budget")
                    exec_spent = sum(_attempt_pool_spent(x, a["pool"]) for x in attempts({"run": s}))
                    require(exec_res <= amount(s["budget"][a["pool"]]) - exec_spent, "budget_exceeded")
                stage_free = stage_budget_remaining(s, q["node"], a["pool"], pools=pools, p=pool_view)
                if stage_free is not None:
                    require(exec_res <= stage_free, "budget_exceeded")
        # A new attempt owns its acceptance evidence. Preserve older evidence in reviews.
        node["acceptance"] = "pending"
        node.pop("evidence", None)
        rec = dict(a, reserve=q["reserve"], start=now, result="unknown", epoch=s["epoch"],
                   plan=q.get("plan"))
        if pool_view.get("sharedPool") is not None:
            rec["sharedPool"] = label(pool_view["sharedPool"])
        elif "sharedPool" in q and q["sharedPool"] is not None:
            rec["sharedPool"] = label(q["sharedPool"])
        if exec_unit is not None:
            rec["currency"] = exec_unit
        if is_cross and coord_res > 0:
            rec["coordPool"] = label(coord_pool)
            rec["coordSharedPool"] = label(coord_shared)
            rec["coordReserve"] = coord_res
        elif "coordReserve" in q and q["coordReserve"] is not None:
            rec["coordReserve"] = coord_res
        skips = list(raw_skips)
        if _remote_pr_card(node["card"]):
            skips = sorted(set(skips) | set(s.get("artifacts") or {}))
        if skips:
            rec["artifactSkips"] = skips
        history.append(rec)
    elif op == "bind":
        a = history[-1]
        require(q.get("attempt") == a["attempt"] and a["result"] == "unknown" and "dispatch" not in a,
                "attempt_mismatch")
        require(all(old.get("dispatch") != q.get("dispatch") for old in attempts(runs)),
                "duplicate_dispatch")
        a["dispatch"] = label(q["dispatch"])
        if isinstance(q.get("observed"), dict):
            a["observed"] = dict(q["observed"])
    elif op == "receipt":
        a = history[-1]
        require(q.get("attempt") == a["attempt"], "attempt_mismatch")
        require(q.get("result") in ("done", "absent", "failed"), "invalid_field:result")
        verdict = q.get("verdict")
        verdict_ok = isinstance(verdict, str) and verdict.strip().upper() in ("APPROVE", "REQUEST_CHANGES")
        if (a["result"] == "done" and q["result"] == "done" and node["card"].get("role") == "review"
                and a.get("verdict") is None and verdict_ok and a.get("dispatch") == q["dispatch"]):
            a["verdict"] = verdict.strip().upper()
            if isinstance(q.get("evidence"), str) and q["evidence"].strip():
                a["evidence"] = line(q["evidence"])
            return
        require(q.get("stopped") is True and a["result"] in ("unknown", "launching"),
                "attempt_mismatch")
        for old in attempts(runs):
            if old is a:
                require(old.get("dispatch", q["dispatch"]) == q["dispatch"], "attempt_mismatch")
                continue
            require(old.get("dispatch") != q["dispatch"], "duplicate_dispatch")
            require(old.get("message") != q["message"], "duplicate_message")
        a.update(result=q["result"], end=now, dispatch=label(q["dispatch"]),
                 message=label(q["message"]), evidence=line(q["evidence"]))
        if "executor" in q:
            a["executor"] = label(q["executor"])
        _record_actual_costs(a, q)
        obs = dict(a.get("observed") or {})
        for src_k, dst_k in (("actualModel", "model"), ("actualEffort", "effort"),
                             ("actualEnvironment", "environment"), ("actualVersion", "modelVersion"),
                             ("actualMode", "mode")):
            if isinstance(q.get(src_k), str) and q[src_k].strip():
                obs[dst_k] = line(q[src_k])
        if obs:
            a["observed"] = obs
        if q.get("majorError") is True:
            a["majorError"] = True
        verdict = q.get("verdict")
        if isinstance(verdict, str) and verdict.strip().upper() in ("APPROVE", "REQUEST_CHANGES"):
            a["verdict"] = verdict.strip().upper()
        elif node["card"].get("role") == "review":
            parsed = _verdict_from_text(q.get("evidence")) or _verdict_from_text(q.get("message"))
            if parsed:
                a["verdict"] = parsed
    elif op == "settle":
        found = [x for x in history if x["attempt"] == q.get("attempt")]
        require(len(found) == 1, "attempt_mismatch")
        a, = found
        require(a["result"] != "unknown" and "actual" not in a, "attempt_mismatch")
        _record_actual_costs(a, q)
        require("actual" in a, "invalid_field:actual")
        a["bill"] = line(q["bill"])
    elif op == "feedback":
        require(type(q.get("draft")) is int and q["draft"] == s["version"], "stale_owner_or_version")
        require(q.get("state") in ("pending", "accepted", "deferred", "rejected"), "invalid_field:state")
        node["feedback"].append(dict(draft=q["draft"], state=q["state"], reason=line(q["reason"]),
                                     impact=line(q["impact"]), retest=q.get("retest"), time=now,
                                     attempt=history[-1]["attempt"] if history else None))
        if q.get("invalidate") is True or (q["state"] == "accepted" and q.get("retest") and node["card"]["risk"] == "high"):
            if history:
                history[-1]["invalidated"] = True
            node["acceptance"] = "void"
            _invalidate_dependents(s, {q["node"]}, q.get("changedScope"), bool(q.get("invalidateHighRisk")))
    elif op == "accept":
        require(bool(history) and history[-1]["result"] == "done", "attempt_not_done")
        require(q.get("state") in ("passed", "returned", "void", "waived"), "invalid_field:state")
        _accept_author_check(s, node, history, q)
        if q["state"] in ("passed", "waived"):
            require(not history[-1].get("invalidated"), "attempt_invalidated")
            _require_accept_deps(s, node)
        binding = {}
        if "externalRef" in q and q["externalRef"] is not None:
            ref = q["externalRef"]
            require(isinstance(ref, dict), "invalid_field:externalRef")
            ref_rec = {"url": line(ref.get("url"), "invalid_field:externalRef.url")}
            if ref.get("headSha") is not None:
                require(isinstance(ref["headSha"], str)
                        and re.fullmatch(r"[0-9a-fA-F]{40}", ref["headSha"]),
                        "invalid_field:externalRef.headSha")
                ref_rec["headSha"] = ref["headSha"]
            binding["externalRef"] = ref_rec
        reviewer_node = None
        if q["state"] == "passed":
            if "reviewDispatch" in q:
                reviewer = label(q["reviewDispatch"])
                require(all(reviewer != a.get("dispatch") for a in history),
                        "reviewer_matches_implementer")
                binding["reviewDispatch"] = reviewer
            if "artifactFingerprint" in q:
                value = line(q["artifactFingerprint"])
                require(re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", value),
                        "invalid_field:artifactFingerprint")
                binding["artifactFingerprint"] = value
            # `waived`/`highRiskConfirmed` on a passed accept only waives the
            # feedback-rework ceremony; it never skips sourced review.  User
            # exemption from review verdicts goes through state="waived".
            reviewer_node = _source_review(s, q["node"], node, history, q)
            if reviewer_node is not None:
                binding["reviewNode"] = reviewer_node
                latest_review = _latest_done(s["nodes"][reviewer_node].get("attempts"))
                if latest_review is not None and latest_review.get("dispatch"):
                    binding["reviewDispatch"] = label(latest_review["dispatch"])
            else:
                require(q.get("screen") is True and q.get("review") == "APPROVE"
                        and q.get("independent") is True, "accept_screen_required")
            if q.get("incremental") is True:
                if node["card"]["risk"] == "high" or node["card"]["role"] in ("review", "operate"):
                    require(q.get("fullVerified") is True, "invalid_field:fullVerified")
                elif node["card"]["risk"] == "medium":
                    if q.get("fullVerified") is not True:
                        raw_scope = q.get("scope", q.get("changedScope"))
                        scopes = [raw_scope] if isinstance(raw_scope, str) else raw_scope
                        require(isinstance(scopes, list) and scopes and all(line(v) for v in scopes) and not q.get("scopeUncovered"),
                                "invalid_field:scope")
                        frozen_raw = node["card"].get("scope")
                        require(frozen_raw is not None, "missing_field:scope")
                        frozen_scopes = {frozen_raw} if isinstance(frozen_raw, str) else set(frozen_raw)
                        require(frozen_scopes <= set(scopes), "invalid_field:scope")
        if q["state"] == "waived":
            require(q.get("userConfirmed") is True, "invalid_field:userConfirmed")
        require(node["acceptance"] == "pending" or q["state"] in ("void", "returned", "waived"),
                "invalid_field:acceptance")
        node.update(acceptance=q["state"], evidence=line(q["evidence"]))
        review_rec = dict(
            attempt=history[-1]["attempt"], state=q["state"], evidence=q["evidence"], time=now,
            incremental=bool(q.get("incremental", False)), fullVerified=bool(q.get("fullVerified", False)),
            risk=node["card"]["risk"], **binding,
        )
        if reviewer_node:
            review_rec["review"] = "APPROVE"
            review_rec["reviewNode"] = reviewer_node
        elif q.get("review") is not None:
            review_rec["review"] = q["review"]
        node.setdefault("reviews", []).append(review_rec)
        if q["state"] in ("returned", "void") or q.get("invalidate") is True:
            _invalidate_dependents(s, {q["node"]}, q.get("changedScope"), bool(q.get("invalidateHighRisk")))
    else:
        raise ValueError(op)


def view(op, s, q, runs):
    if op == "handoff":
        a = s["nodes"][q["node"]]["attempts"][-1]
        require(all(n["acceptance"] in ("passed", "waived") for n in s["nodes"].values()),
                "handoff_not_ready")
        require(a["result"] == "done" and not any(x["result"] == "unknown" for x in attempts({"s": s})),
                "attempt_not_done")
        risks = {n["card"]["risk"] for n in s["nodes"].values()}
        max_risk = "high" if "high" in risks else ("medium" if "medium" in risks else "low")
        if max_risk in ("medium", "high"):
            def _has_pending_fb(n):
                latest = {}
                for f in n["feedback"]:
                    latest[f["reason"]] = f["state"]
                return any(st == "pending" for st in latest.values())
            require(not any(_has_pending_fb(n) for n in s["nodes"].values()), "handoff_not_ready")
            require(all(n.get("evidence") for n in s["nodes"].values() if n["acceptance"] == "passed"),
                    "handoff_not_ready")
            for path, sha in s["artifacts"].items():
                require(fingerprint(path) == sha, "artifact_fingerprint_mismatch")
        if max_risk == "high":
            require(not s.get("blocker"), "handoff_not_ready")
            for n in s["nodes"].values():
                if n["card"]["risk"] != "high":
                    continue
                if n["acceptance"] == "waived":
                    require(q.get("highRiskConfirmed") is True, "missing_field:highRiskConfirmed")
                if n["acceptance"] == "passed":
                    reviews = n.get("reviews") or []
                    require(not (reviews and reviews[-1].get("incremental") and not reviews[-1].get("fullVerified")),
                            "handoff_not_ready")
        return (f'# {s["title"]} v{s["version"]}\nID: {s["scope"][-1]}'
                f'\nRun: {s["run"]}\nTask: {q["node"]}\nDispatch: {a["dispatch"]}\nNext: {s["next"]}')
    data = {k: s[k] for k in "version epoch updated next blocker hash".split()}
    data["nodes"] = {}
    intervals = []
    for k, n in s["nodes"].items():
        records = [{key: v for key, v in a.items() if key not in ("plan", "evidence", "bill")}
                   for a in n["attempts"]]
        intervals.extend((a["start"], a["end"]) for a in records if "end" in a)
        data["nodes"][k] = dict(role=n["card"]["role"], deps=n["card"]["deps"],
            acceptance=n["acceptance"], attempts=records, evidence=bool(n.get("evidence")),
            feedback=[dict(state=f["state"], draft=f["draft"], retested=bool(f["retest"])) for f in n["feedback"]])
    end = busy = 0
    for start, stop in sorted(intervals):
        busy += max(0, stop - max(start, end))
        end = max(stop, end)
    data.update(work=sum(b - a for a, b in intervals), busy=busy, wall=s["updated"] - s["start"],
                passed=sum(n["acceptance"] == "passed" for n in s["nodes"].values()), total=len(s["nodes"]))
    if _is_stale_run(s):
        # Aged with no active worker: surfaced as a non-blocking warning so
        # callers close it cleanly instead of treating it as a live blocker.
        data["stale"] = True
        data["warnings"] = ["stale_frozen_run"]
    if op == "status":
        return s if q.get("private") is True else data
    require(op == "progress", "invalid_state")
    return progress(s, data)


def progress(s, data):
    def public(value):
        if not isinstance(value, str) or not re.fullmatch(r"[\w.-]{1,32}", value):
            return "隐藏"
        if re.search(r"token|secret|password|key|sk-|凭证|密钥|[a-z0-9]{16}", value, re.I):
            return "隐藏"
        return value.replace("_", r"\_")

    def public_text(value, limit=48):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            return "—"
        if re.search(r"token|secret|password|key|sk-|凭证|密钥|<|>|\||[\r\n]", value, re.I):
            return "隐藏"
        return value.replace("_", r"\_")

    def model_tier(a):
        plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
        req = plan.get("requested") if isinstance(plan.get("requested"), dict) else {}
        route = plan.get("route") if isinstance(plan.get("route"), dict) else {}
        obs = a.get("observed") if isinstance(a.get("observed"), dict) else {}
        model = req.get("model") or route.get("model")
        effort = req.get("effort", plan.get("effort"))
        if not model:
            return "—"
        text = public_text(model, 40)
        if effort:
            text += f" ({public(effort)})"
        obs_model = obs.get("model")
        if obs_model and obs_model != model:
            text += f" -> {public_text(obs_model, 32)}"
        return text

    def cost_pair_and_cred(a):
        if not a:
            return "—", "—", "未派单"
        plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
        costs = plan.get("costs") if isinstance(plan.get("costs"), dict) else {}
        cred = plan.get("credibility") if isinstance(plan.get("credibility"), dict) else {}
        has_coord = "coordActual" in a
        has_exec = "execActual" in a
        has_total = "actual" in a
        if has_coord:
            coord_cell = f'实测 {a["coordActual"]}'
        elif "coord" in costs:
            coord_cell = f'估 {costs["coord"]}'
        else:
            coord_cell = "未实测"
        pool_tag = f'{public(a["pool"])} 留 {a["reserve"]}'
        if has_exec:
            exec_cell = f'{pool_tag} 实测 {a["execActual"]}'
        elif has_total:
            exec_cell = f'{pool_tag} 总实测 {a["actual"]}'
        elif "exec" in costs:
            exec_cell = f'{pool_tag} 估 {costs["exec"]}'
        else:
            exec_cell = f'{pool_tag} 未实测'
        if has_coord and has_exec:
            cred_cell = "实测"
        elif has_total:
            cred_cell = "总实测"
        elif cred.get("overall"):
            cred_cell = public_text(cred["overall"], 16)
        else:
            cred_cell = "缺实测"
        return coord_cell, exec_cell, cred_cell

    def stamp(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%m-%d %H:%M:%S") if t else "未知"

    roles = dict(coordinate="协调", research="调研", design="设计", make="制作",
                 verify="验证", review="独立审阅", operate="操作")
    states = dict(pending="待核验", passed="通过", returned="打回", void="作废", waived="豁免",
                  done="已执行", absent="确认未发生", unknown="待对账", launching="启动中", accepted="已采纳",
                  rejected="已拒绝", deferred="暂缓", failed="失败")
    rows = [f"进度 v{s['version']} · 已通过 {data['passed']} / {data['total']} · "
            f"{stamp(s['updated'])} UTC · 历时 {data['wall']}s · 去重 {data['busy']}s",
            "", "| 阶段 | 执行者 | 模型/档位 | 依据 | 协调成本 | 执行成本 | 可信度 | 开始时间 | 结束时间 | 状态/反馈 | 验收证据 |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    by_cur = {}
    for name, node in s["nodes"].items():
        feedback = "、".join(f"反馈 v{f['draft']} " + ("待处理" if f["state"] == "pending" else states[f["state"]])
                            for f in node["feedback"]) or ""
        waiting = any(not _dep_satisfied(s, node, k) for k in node["card"]["deps"])
        for i, a in enumerate(node["attempts"] or [{}], 1):
            plan = a.get("plan") or {}
            agent = public(a["executor"]) if "executor" in a else "未回报"
            if agent == "未回报" and isinstance(plan, dict) and isinstance(plan.get("route"), dict):
                agent = public(plan["route"].get("agent")) + "(派)"
            phase = roles[node["card"]["role"]] + " " + public(name)
            tier = model_tier(a) if a else "—"
            basis = public_text(plan.get("reason"), 40) if isinstance(plan, dict) and plan.get("reason") else "—"
            coord_cell, exec_cell, cred_cell = cost_pair_and_cred(a)
            end_cell = stamp(a.get("end"))
            if a:
                phase += f" #{i} " + states.get(a["result"], a["result"])
                if "end" in a:
                    end_cell += f' ({a["end"] - a["start"]}s)'
                e_cur = (plan.get("currency") or plan.get("unit") or a.get("currency") or a.get("unit")) if isinstance(plan, dict) else (a.get("currency") or a.get("unit"))
                c_cur = (plan.get("coordCurrency") if isinstance(plan, dict) else None) or e_cur
                if "coordActual" in a:
                    b = by_cur.setdefault(c_cur, dict(c=0.0, e=0.0, t=0.0, hc=False, he=False, ht=False))
                    b["c"] += a["coordActual"]
                    b["hc"] = True
                if "execActual" in a:
                    b = by_cur.setdefault(e_cur, dict(c=0.0, e=0.0, t=0.0, hc=False, he=False, ht=False))
                    b["e"] += a["execActual"]
                    b["he"] = True
                if "actual" in a and not (c_cur != e_cur and ("coordActual" in a or "execActual" in a)):
                    b = by_cur.setdefault(e_cur, dict(c=0.0, e=0.0, t=0.0, hc=False, he=False, ht=False))
                    b["t"] += a["actual"]
                    b["ht"] = True
            block = "依赖未通过" if waiting else "结果未知" if a.get("result") == "unknown" else ""
            status_fb = "；".join(x for x in (block, feedback) if x) or "—"
            acceptance = states[node["acceptance"]] + (" 已登记" if node.get("evidence") else "")
            if i < len(node["attempts"]):
                acceptance = "历史尝试"
            rows.append("| " + " | ".join([phase, agent, tier, basis, coord_cell, exec_cell, cred_cell,
                                           stamp(a.get("start")), end_cell, status_fb, acceptance]) + " |")
    footer = "阻塞: " + ("有(受控查阅)" if s["blocker"] else "无")
    if data.get("stale"):
        footer += " · 陈旧运行(stale_frozen_run): 无在途worker，可关闭"
    if by_cur:
        def fmt(v):
            r = round(v, 6)
            return str(int(r)) if float(r).is_integer() else str(r)
        if len(by_cur) == 1:
            b = next(iter(by_cur.values()))
            c_txt = fmt(b["c"]) if b["hc"] else "未实测"
            e_txt = fmt(b["e"]) if b["he"] else "未实测"
            t_txt = fmt(b["t"]) if b["ht"] else "未实测"
            footer += f" · 实测累计: 协调 {c_txt} / 执行 {e_txt} / 总 {t_txt}"
        else:
            parts = []
            for cur_k, b in by_cur.items():
                cur_lbl = public(cur_k) if cur_k else "无单位"
                c_txt = fmt(b["c"]) if b["hc"] else "未实测"
                e_txt = fmt(b["e"]) if b["he"] else "未实测"
                t_txt = fmt(b["t"]) if b["ht"] else "未实测"
                parts.append(f"{cur_lbl}: 协调 {c_txt} / 执行 {e_txt} / 总 {t_txt}")
            footer += " · 实测累计(分币种): " + "；".join(parts)
    rows += ["", footer]
    return "\n".join(rows)
