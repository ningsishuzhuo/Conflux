"""New-model lifecycle and isolated local real-task performance store."""
import json
import hashlib
import math
import time
import threading
from contextlib import contextmanager
from conflux_handoff import exclusive_lock
from pathlib import Path
from conflux_policy import unique_fields
from conflux_state import Reason, atomic, require

MIN_SAMPLES = 5
DEFAULT_TRIAL_RATIO = 0.05
MAX_ADJUST = 0.15
DEFAULT_COLD_TRIALS = 3
MAX_SCORED_ATTEMPTS = 4096


_perf_mutex = threading.RLock()
_perf_local = threading.local()


@contextmanager
def perf_lock(root):
    root = Path(root)
    lock = root / "perf.lock"
    require(not lock.is_symlink())
    with _perf_mutex:
        held = getattr(_perf_local, "held", set())
        if str(lock) in held:
            yield
        else:
            with exclusive_lock(lock):
                _perf_local.held = held | {str(lock)}
                try:
                    yield
                finally:
                    _perf_local.held = held


def cell_key(agent, model, version, effort, environment, domain, role, difficulty, mode=None):
    return json.dumps(
        [agent, model, version or "unknown", effort or "", environment or "local", domain, role, difficulty] + ([mode] if mode else []),
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _scope_prefix(agent, model, effort, environment, domain, role, difficulty):
    return (agent, model, effort or "", environment or "local", domain, role, difficulty)


def empty_perf():
    return dict(version=2, total_dispatches=0, trial_dispatches=0, trial_spent=0.0, cells={}, scored_attempts={}, trial_models={}, aliases={}, scored_history="")


def load_perf(root):
    if not Path(root).exists():
        return empty_perf()
    with perf_lock(root):
        return _load_perf(root)


def _load_perf(root):
    path = Path(root) / "perf.json"
    try:
        path.lstat()
    except FileNotFoundError:
        return empty_perf()
    require(path.is_file() and not path.is_symlink())
    try:
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    except (ValueError, UnicodeDecodeError):
        raise Reason("perf_corrupted")
    original = json.dumps(data, sort_keys=True, ensure_ascii=False)
    require(isinstance(data, dict) and data.get("version") in (1, 2) and isinstance(data.get("cells"), dict),
            "perf_corrupted")
    data["version"] = 2
    for field, default in (("total_dispatches", 0), ("trial_dispatches", 0), ("trial_spent", 0.0),
                           ("scored_attempts", {}), ("trial_models", {}), ("aliases", {}), ("scored_history", "")):
        data.setdefault(field, default)
    cells = {}
    for key, cell in data["cells"].items():
        parts = json.loads(key)
        require(isinstance(parts, list) and len(parts) in (8, 9) and isinstance(cell, dict))
        parts[3] = parts[3] or ""
        normalized = json.dumps(parts, separators=(",", ":"), ensure_ascii=False)
        require(normalized not in cells)
        for field, default in (("samples", 0), ("passed", 0), ("failed", 0), ("majorErrors", 0),
                               ("reworkCount", 0), ("totalSeconds", 0.0), ("totalCost", 0.0),
                               ("state", "new"), ("lastSeen", 0), ("driftCount", 0)):
            cell.setdefault(field, default)
        cells[normalized] = cell
    data["cells"] = cells
    scored = data["scored_attempts"]
    require(isinstance(scored, dict) and isinstance(data["trial_models"], dict))
    _compact_scored(data)
    if json.dumps(data, sort_keys=True, ensure_ascii=False) != original:
        save_perf(root, data)
    return data


def save_perf(root, data):
    with perf_lock(root):
        _compact_scored(data)
        path = Path(root) / "perf.json"
        require(not path.is_symlink())
        atomic(Path(root), path, json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"))


# A bounded bloom filter conservatively rejects old attempt IDs after compaction.
# False positives fail closed instead of allowing duplicate scoring.
def _history_positions(attempt_id):
    h = hashlib.sha256(str(attempt_id).encode()).digest()
    return [int.from_bytes(h[i:i+4], "big") % 524288 for i in (0, 4, 8, 12)]


def _history_contains(perf, attempt_id):
    raw = bytes.fromhex(perf.get("scored_history", ""))
    return bool(raw) and all(raw[p // 8] & (1 << (p % 8)) for p in _history_positions(attempt_id))


def _compact_scored(perf):
    scored = perf.setdefault("scored_attempts", {})
    if len(scored) <= MAX_SCORED_ATTEMPTS:
        return
    raw = bytearray.fromhex(perf.get("scored_history", "")) or bytearray(65536)
    require(len(raw) == 65536)
    for attempt_id in list(scored)[:len(scored) - MAX_SCORED_ATTEMPTS]:
        for p in _history_positions(attempt_id):
            raw[p // 8] |= 1 << (p % 8)
        del scored[attempt_id]
    perf["scored_history"] = raw.hex()


def _alias_key(agent, model):
    return json.dumps([agent, model], separators=(",", ":"), ensure_ascii=False)


def _merge_alias_cells(perf, agent, aliases, canonical):
    cells = perf.setdefault("cells", {})
    for old_key in list(cells):
        parts = json.loads(old_key)
        if parts[0] != agent or parts[1] not in aliases or parts[1] == canonical:
            continue
        parts[1] = canonical
        new_key = json.dumps(parts, separators=(",", ":"), ensure_ascii=False)
        old = cells.pop(old_key)
        if new_key not in cells:
            cells[new_key] = old
            continue
        target = cells[new_key]
        for field in ("samples", "passed", "failed", "majorErrors", "reworkCount", "totalSeconds", "totalCost", "driftCount"):
            target[field] = target.get(field, 0) + old.get(field, 0)
        target["lastSeen"] = max(target.get("lastSeen", 0), old.get("lastSeen", 0))
        if "suspended" in (target.get("state"), old.get("state")):
            target["state"] = "suspended"
        else:
            target["state"] = "reverify"


def record_dispatch(perf, is_trial, reserve, route=None):
    perf["total_dispatches"] = int(perf.get("total_dispatches", 0)) + 1
    if is_trial:
        if route and route.get("agent") and route.get("model"):
            key = json.dumps([route["agent"], route["model"]], separators=(",", ":"), ensure_ascii=False)
            counts = perf.setdefault("trial_models", {})
            counts[key] = int(counts.get(key, 0)) + 1
        perf["trial_dispatches"] = int(perf.get("trial_dispatches", 0)) + 1
        perf["trial_spent"] = round(float(perf.get("trial_spent", 0.0)) + float(reserve), 6)


def cold_trial_remaining(perf, policy_item, limit=DEFAULT_COLD_TRIALS):
    require(type(limit) is int and 0 < limit <= 100)
    agent, model = policy_item.get("agent"), policy_item.get("model")
    require(isinstance(agent, str) and isinstance(model, str))
    key = json.dumps([agent, model], separators=(",", ":"), ensure_ascii=False)
    return int(perf.get("trial_models", {}).get(key, 0)) < limit


def trial_allowed(perf, card, policy_item, hold, max_ratio=DEFAULT_TRIAL_RATIO, trial_budget=None, cold_trials=DEFAULT_COLD_TRIALS):
    """Trial is strictly limited to authorized low-risk non-paid tasks with required independent budget and <=5% cap."""
    if perf is None or not isinstance(perf, dict):
        return False
    if (card.get("risk") != "low" or card.get("role") in ("review", "operate", "coordinate")
            or card.get("independent", False) is not False or policy_item.get("billing") == "paid"):
        return False
    if type(max_ratio) not in (int, float) or not math.isfinite(max_ratio) or not (0 < max_ratio <= DEFAULT_TRIAL_RATIO):
        return False
    if type(trial_budget) not in (int, float) or not math.isfinite(trial_budget) or trial_budget <= 0:
        return False
    if type(hold) not in (int, float) or not math.isfinite(hold) or hold <= 0:
        return False
    total = int(perf.get("total_dispatches", 0))
    trials = int(perf.get("trial_dispatches", 0))
    agent, model = policy_item.get("agent"), policy_item.get("model")
    if agent and model:
        if model == "default" or not cold_trial_remaining(perf, policy_item, cold_trials):
            return False
    elif (trials + 1) > math.floor((total + 1) * max_ratio):
        return False
    if float(perf.get("trial_spent", 0.0)) + float(hold) > float(trial_budget):
        return False
    return True


# Hierarchical fallback dimensions over stored fine-grained keys
# [agent, model, version, effort, environment, domain, role, difficulty[, mode]]:
# tier B pins (agent, model, version, effort, domain, role) and pools across
# environment/difficulty/mode; tier C drops version as well, but only ever
# pools cells that are already active. Fine-grained storage and isolation
# (drift reverify, majorError suspension) are unchanged on the write path.
_CORE_WITH_VERSION = (0, 1, 2, 3, 5, 6)
_CORE = (0, 1, 3, 5, 6)


def _canonical_model(perf, agent, model):
    return perf.get("aliases", {}).get(_alias_key(agent, model), model)


def _core_matching_cells(perf, target_parts, dimensions):
    wanted = tuple(target_parts[i] for i in dimensions)
    matched = []
    for stored_key, cell in perf.get("cells", {}).items():
        try:
            parts = json.loads(stored_key)
        except (ValueError, TypeError):
            continue
        if not isinstance(parts, list) or len(parts) < 8 or not isinstance(cell, dict):
            continue
        parts[3] = parts[3] or ""
        parts[1] = _canonical_model(perf, parts[0], parts[1])
        if tuple(parts[i] for i in dimensions) == wanted:
            matched.append(cell)
    return matched


def _bounded_delta(samples, passed, rework):
    raw = (0.7 - passed / samples) * 0.25 + (rework / samples) * 0.1
    return max(-MAX_ADJUST, min(MAX_ADJUST, round(raw, 4)))


def _aggregate_delta(cells):
    samples = sum(int(c.get("samples", 0)) for c in cells)
    if samples < MIN_SAMPLES or sum(int(c.get("majorErrors", 0)) for c in cells):
        return None
    passed = sum(int(c.get("passed", 0)) for c in cells)
    rework = sum(int(c.get("reworkCount", 0)) for c in cells)
    return _bounded_delta(samples, passed, rework)


def _fallback_evaluate(perf, parts):
    """Pooled core-dimension evaluation when the fine cell is below threshold.

    Returns None when no pooled verdict applies. A suspended same-version
    sibling still blocks (majorError pause is never pooled away within a
    version); a reverify/drifted sibling only suppresses the bonus, it never
    blocks and never lends its pre-drift history to another version.
    """
    if len(parts) < 8:
        return None
    tier = _core_matching_cells(perf, parts, _CORE_WITH_VERSION)
    if any(c.get("state") == "suspended" for c in tier):
        return False, 0.0, "suspended"
    if tier and not any(c.get("state") == "reverify" for c in tier):
        delta = _aggregate_delta(tier)
        if delta is not None:
            return True, delta, "active"
    core = _core_matching_cells(perf, parts, _CORE)
    if core and all(c.get("state") == "active" for c in core):
        delta = _aggregate_delta(core)
        if delta is not None:
            return True, delta, "active"
    return None


def evaluate_cell(perf, key, fallback=True):
    """Return (allowed, bounded_delta, state). Below 5 valid samples gives 0.0 adjustment.

    The fine-grained cell wins when it is active with >= MIN_SAMPLES. Otherwise,
    unless fallback=False, samples are pooled over the compact core dimensions
    so a single-person workflow can reach the threshold; a drifted (reverify)
    fine cell keeps its own accumulation duty and gains nothing from pooling.
    """
    parts = json.loads(key)
    aliases = perf.get("aliases", {})
    if len(parts) >= 2:
        parts[1] = aliases.get(_alias_key(parts[0], parts[1]), parts[1])
    if len(parts) >= 4:
        parts[3] = parts[3] or ""
    key = json.dumps(parts, separators=(",", ":"), ensure_ascii=False)
    cell = perf.get("cells", {}).get(key)
    if cell:
        state = cell.get("state", "new")
        if state == "suspended":
            return False, 0.0, "suspended"
        samples = int(cell.get("samples", 0))
        if state == "active" and samples >= MIN_SAMPLES:
            return True, _bounded_delta(samples, int(cell.get("passed", 0)),
                                         int(cell.get("reworkCount", 0))), "active"
        if state == "reverify":
            return True, 0.0, state
        if fallback:
            pooled = _fallback_evaluate(perf, parts)
            if pooled is not None:
                return pooled
        return True, 0.0, state
    if fallback:
        pooled = _fallback_evaluate(perf, parts)
        if pooled is not None:
            return pooled
    return True, 0.0, "new"


def _effective_identity(attempt):
    plan = attempt.get("plan") or {}
    req = plan.get("requested") or {}
    route = plan.get("route") or {}
    obs = attempt.get("observed") or {}
    agent = obs.get("agent") or req.get("agent") or route.get("agent")
    requested = req.get("model") or route.get("model")
    observed = obs.get("model")
    if not agent or not observed or observed in ("unknown", "default", "unmeasured-default"):
        return None
    expected = req.get("modelVersion") or plan.get("modelVersion")
    alias = req.get("resolvedModel") or plan.get("resolvedModel") or expected
    matched = observed in (requested, alias) and requested != "default"
    model = requested if matched else observed
    version = obs.get("modelVersion") or (expected if matched else observed) or "unknown"
    effort = obs.get("effort", req.get("effort", plan.get("effort")))
    env = obs.get("environment") or req.get("environment") or "local"
    mode = req.get("mode") or plan.get("mode")
    if mode:
        mode = obs.get("mode") or mode
    drift = (not matched or any(req.get(k) is not None and req[k] != value
                                for k, value in (("agent", agent), ("effort", effort),
                                                 ("environment", env), ("mode", mode)))
             or (expected not in (None, "unknown", "unmeasured-default") and version != expected))
    return agent, model, version, effort, env, mode, drift


def record_outcome(perf, attempt, card, event_data, is_accept=False):
    ident = _effective_identity(attempt)
    if ident is None:
        return False
    agent, model, version, effort, env, mode, runtime_drifted = ident
    req = (attempt.get("plan") or {}).get("requested") or {}
    resolved = req.get("resolvedModel") or (attempt.get("plan") or {}).get("resolvedModel")
    aliases = perf.setdefault("aliases", {})
    if resolved and not runtime_drifted:
        canonical = aliases.get(_alias_key(agent, resolved), aliases.get(_alias_key(agent, model), model))
        aliases[_alias_key(agent, resolved)] = canonical
        aliases[_alias_key(agent, model)] = canonical
        _merge_alias_cells(perf, agent, (resolved, model), canonical)
        model = canonical
    key = cell_key(agent, model, version, effort, env, card["domain"], card["role"], card["difficulty"], mode)
    cells = perf.setdefault("cells", {})
    scored = perf.setdefault("scored_attempts", {})
    attempt_id = attempt.get("attempt")
    if attempt_id and attempt_id not in scored and _history_contains(perf, attempt_id):
        return False
    rec = scored.setdefault(attempt_id, dict(sampled=False, metrics=False, majorError=False)) if attempt_id else dict(sampled=False, metrics=False, majorError=False)
    existing = cells.get(key)
    if existing is None:
        # Check for version drift on same (agent, model, effort, env, domain, role, difficulty)
        prefix = _scope_prefix(agent, model, effort, env, card["domain"], card["role"], card["difficulty"])
        drifted = runtime_drifted or any(
            tuple(parts[:2] + parts[3:8]) == prefix
            and parts[8:] == ([mode] if mode else []) and parts[2] != version
            for parts in map(json.loads, cells)
        )
        existing = dict(
            samples=0, passed=0, failed=0, majorErrors=0, reworkCount=0,
            totalSeconds=0.0, totalCost=0.0,
            state="reverify" if drifted else ("trial" if (attempt.get("plan") or {}).get("trial") else "new"),
            lastSeen=int(time.time()), driftCount=0,
        )
        cells[key] = existing
        if drifted and not runtime_drifted:
            existing["driftCount"] = 1
    elif runtime_drifted and existing.get("state") != "suspended" and not rec.get("drift"):
        existing["state"] = "reverify"
    if runtime_drifted:
        if not rec.get("drift"):
            existing["driftCount"] = int(existing.get("driftCount", 0)) + 1
        rec["drift"] = True
    existing["lastSeen"] = int(time.time())
    if event_data.get("majorError") is True:
        existing["state"] = "suspended"
        if not rec["majorError"]:
            existing["majorErrors"] += 1
            rec["majorError"] = True
        if not rec["sampled"]:
            existing["failed"] += 1
            existing["samples"] += 1
            rec["sampled"] = True
        return True
    if rec.get("drift"):
        return not is_accept
    if is_accept:
        state = event_data.get("state")
        if state not in ("passed", "returned", "void"):
            return False
        if rec["sampled"]:
            return False
        rec["sampled"] = True
        if state == "passed":
            if existing.get("state") == "suspended":
                existing["majorErrors"] = 0
                existing["state"] = "reverify"
            existing["samples"] += 1
            existing["passed"] += 1
        else:
            existing["samples"] += 1
            existing["failed"] += 1
            existing["reworkCount"] += 1
    else:
        if event_data.get("result") == "done":
            if not rec["metrics"]:
                rec["metrics"] = True
                if "end" in attempt and "start" in attempt:
                    existing["totalSeconds"] = round(existing["totalSeconds"] + max(0, attempt["end"] - attempt["start"]), 3)
                if "actual" in attempt:
                    existing["totalCost"] = round(existing["totalCost"] + float(attempt["actual"]), 6)
            return True
        return False
    if existing["state"] in ("new", "trial", "reverify") and existing["samples"] >= MIN_SAMPLES and existing["majorErrors"] == 0:
        existing["state"] = "active"
    return True
