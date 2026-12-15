"""Local eligibility, reservation planning and Orca dispatch."""
import json, math, os, re, shutil, statistics, subprocess, sys, tempfile, time
from uuid import uuid4
from argparse import Namespace
from pathlib import Path
from conflux_adapter import (
    check_channel, default_pool_allowed, has_avoid_for_agent,
    has_disabled_for_agent, has_tier_for_agent, load_preferences, match_preference,
)
from conflux_catalog import is_entry_fresh, load_cache, verify_candidate_catalog
from conflux_perf import cell_key, evaluate_cell, trial_allowed, cold_trial_remaining, DEFAULT_COLD_TRIALS
from conflux_policy import load_policy, load_routes, unique_fields
from conflux_materialize import DirectiveUnmatched, model_requires_paid, prefixed_task_title, resolve_directive_model, validate_route_catalog
from conflux_state import require, label, line, workspace, FAILED_RESULTS


def amount(x):
    require(type(x) in (int, float) and math.isfinite(x) and x >= 0, "invalid_field:amount")
    return x


def attempts(runs):
    for s in runs.values():
        for node in s["nodes"].values():
            yield from node["attempts"]


def actual_pool_id(pool, p=None):
    if isinstance(p, dict) and p.get("sharedPool") is not None:
        return label(p["sharedPool"])
    return label(pool)


def _pool_unit(p):
    if not isinstance(p, dict):
        return None, True
    u = p.get("unit")
    c = p.get("currency")
    if u is not None and not (isinstance(u, str) and u.strip()):
        return None, False
    if c is not None and not (isinstance(c, str) and c.strip()):
        return None, False
    if u and c and u != c:
        return None, False
    return (u or c), True


# Sustained HTTP 429 handling: a worker still reporting rate limiting after
# more than RATE_LIMIT_SUSTAINED_SECONDS gets its specific profile cooled
# for PROFILE_COOLDOWN_SECONDS, and select() prefers an uncooled sibling
# profile of the same agent while that cooldown is active.
PROFILE_COOLDOWN_SECONDS = 300
RATE_LIMIT_SUSTAINED_SECONDS = 60
FAILURE_COOLDOWN_THRESHOLD = 2
RATE_LIMIT_429_RE = re.compile(
    r"HTTP\s*429\b|RESOURCE_EXHAUSTED|too many requests", re.I)
_EPOCH_KEYS = ("ts", "timestamp", "time", "at", "createdAt", "occurredAt", "observedAt")
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")


def _coerce_epoch(value):
    """Epoch seconds from a numeric/ISO timestamp value, else None."""
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        number = float(value)
        if number > 1e15:
            return number / 1e6
        if number > 1e12:
            return number / 1e3
        return number
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return _coerce_epoch(float(text))
        except ValueError:
            pass
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", text):
            from datetime import datetime, timezone
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
    return None


def rate_limit_429_observations(data):
    """Sorted epoch timestamps of HTTP 429 observations in a payload.

    Observations come from dicts whose text values report rate limiting and
    which carry a timestamp-ish field, plus ISO timestamps embedded in the
    rate-limit text itself.  Untimestamped mentions yield no observations:
    sustained-duration judgement needs a span, never a single mention.
    """
    found = []

    def walk(obj):
        if isinstance(obj, dict):
            texts = [v for v in obj.values() if isinstance(v, str)]
            if texts and RATE_LIMIT_429_RE.search("\n".join(texts)):
                for key in _EPOCH_KEYS:
                    stamp = _coerce_epoch(obj.get(key))
                    if stamp is not None:
                        found.append(stamp)
                for text in texts:
                    for raw in _ISO_TS_RE.findall(text):
                        stamp = _coerce_epoch(raw)
                        if stamp is not None:
                            found.append(stamp)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                walk(value)
        elif isinstance(obj, str) and RATE_LIMIT_429_RE.search(obj):
            for raw in _ISO_TS_RE.findall(obj):
                stamp = _coerce_epoch(raw)
                if stamp is not None:
                    found.append(stamp)

    walk(data)
    return sorted({int(stamp) for stamp in found})


def profile_key(agent, profile):
    """Cooldown identity for one specific (agent, profile), else None."""
    if (isinstance(agent, str) and isinstance(profile, str)
            and agent.strip() and profile.strip()
            and not agent.strip().startswith("-") and not profile.strip().startswith("-")):
        return f"{agent.strip()}:{profile.strip()}"
    return None


def _route_part(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def attempt_route(a, card=None):
    """(agent, profile, model) for an attempt from plan/requested/observed/card."""
    if not isinstance(a, dict):
        return (None, None, None)
    plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
    dict_sources = [
        plan.get("requested") if isinstance(plan.get("requested"), dict) else None,
        plan.get("route") if isinstance(plan.get("route"), dict) else None,
        a.get("observed") if isinstance(a.get("observed"), dict) else None,
        a,
    ]
    list_sources = [
        plan.get("route") if isinstance(plan.get("route"), (list, tuple)) else None,
        a.get("route") if isinstance(a.get("route"), (list, tuple)) else None,
        card.get("route") if isinstance(card, dict) else None,
    ]
    parts = [None, None, None]
    for source in dict_sources:
        if isinstance(source, dict):
            for idx, key in enumerate(("agent", "profile", "model")):
                if parts[idx] is None:
                    parts[idx] = _route_part(source.get(key))
    for source in list_sources:
        if isinstance(source, (list, tuple)):
            for idx in range(min(3, len(source))):
                if parts[idx] is None:
                    parts[idx] = _route_part(source[idx])
    return tuple(parts)


def failure_streak(node, card, agent):
    """Consecutive failed attempts of one agent on one node."""
    streak = 0
    for a in reversed((node or {}).get("attempts") or []):
        if not isinstance(a, dict) or attempt_route(a, card)[0] != agent:
            continue
        if a.get("result") in FAILED_RESULTS:
            streak += 1
        else:
            break
    return streak


def _cooldown_until(rec):
    if isinstance(rec, dict):
        for key in ("until", "cooldownUntil", "profileCooldownUntil", "rateLimitUntil", "expiresAt"):
            stamp = _coerce_epoch(rec.get(key))
            if stamp is not None:
                return stamp
    return _coerce_epoch(rec)


def active_profile_cooldowns(runs, now=None):
    """Map ``agent:profile`` -> cooldown-until for profiles cooled at ``now``.

    Sources, in any run: the run-level ``profileCooldowns`` records written
    by sustained-429 detection, and per-attempt cooldown fields.  Expired
    entries never appear.
    """
    moment = time.time() if now is None else now
    active = {}

    def offer(key, until):
        if key and until is not None and until > moment:
            active[key] = max(active.get(key, 0), until)

    def offer_rec(key_hint, rec):
        if isinstance(rec, dict):
            agent = _route_part(rec.get("agent"))
            profile = _route_part(rec.get("profile"))
            key = profile_key(agent, profile)
            if key is None and isinstance(key_hint, str) and ":" in key_hint:
                agent, _, profile = key_hint.partition(":")
                key = profile_key(agent, profile)
            offer(key, _cooldown_until(rec))
        else:
            offer(key_hint, _cooldown_until(rec))

    for s in (runs or {}).values():
        if not isinstance(s, dict):
            continue
        stored = s.get("profileCooldowns")
        if isinstance(stored, dict):
            for key_hint, rec in stored.items():
                offer_rec(key_hint, rec)
        elif isinstance(stored, list):
            for rec in stored:
                offer_rec(None, rec)
        for node in (s.get("nodes") or {}).values():
            if not isinstance(node, dict):
                continue
            card = node.get("card") if isinstance(node.get("card"), dict) else None
            for a in node.get("attempts") or []:
                if not isinstance(a, dict):
                    continue
                agent, profile, _model = attempt_route(a, card)
                key = profile_key(agent, profile)
                for field in ("rateLimitCooldown", "profileCooldown", "rateLimit429Cooldown"):
                    rec = a.get(field)
                    if isinstance(rec, dict):
                        offer_rec(key, rec)
                stamp = _coerce_epoch(a.get("profileCooldownUntil"))
                if stamp is not None:
                    offer(key, stamp)
    return active


def _measurement_path():
    """Path used by both read (routing) and write (CLI collection) sides."""
    return Path(os.environ.get("CONFLUX_POOL_MEASUREMENTS")
                or Path.home() / ".local/state/conflux/pool_measurements.json")


def _validate_measurement_file(path):
    """Refuse symlinks and >1 MiB files before any read or replace."""
    absolute = Path(path).absolute()
    if absolute.is_symlink() or any(p.is_symlink() for p in absolute.parents):
        raise ValueError("measurement path is a symlink")
    if absolute.exists() and (not absolute.is_file() or absolute.stat().st_size > 1024 * 1024):
        raise ValueError("measurement source is not a trusted regular file")
    return absolute


def _atomic_write_measurements(path, data):
    """Atomically replace a trusted measurements file, refusing symlinks/oversize."""
    absolute = _validate_measurement_file(path)
    payload = json.dumps(data, ensure_ascii=True, sort_keys=True).encode("utf-8")
    if len(payload) > 1024 * 1024:
        raise ValueError("measurement payload too large")
    absolute.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".pool-measurements-", dir=absolute.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, absolute)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def collect_pool_measurements(parser, args):
    """Explicit CLI capture of real pool snapshots; never invents or overrides values."""
    path = _measurement_path()
    try:
        safe_path = _validate_measurement_file(path)
        current = json.loads(safe_path.read_bytes(), object_pairs_hook=unique_fields)
        if not isinstance(current, dict):
            raise ValueError("measurement file is not an object")
    except FileNotFoundError:
        current = {}
    except (OSError, ValueError) as error:
        parser.error(f"cannot read pool measurements: {error}")
    # Collection is only a transport for snapshots of pools already configured
    # in local policy (or routes bound to them); it never registers new pools.
    try:
        policy_path = args.policy or Path(os.environ.get("CONFLUX_POLICY")
                                          or Path.home() / ".config/conflux/policy.json")
        raw_policy = json.loads(policy_path.read_bytes(), object_pairs_hook=unique_fields)
        configured = set(raw_policy.get("pools") or {}) | {
            r["pool"] for r in raw_policy.get("routes", []) if isinstance(r, dict)
            and isinstance(r.get("pool"), str) and r["pool"].strip()}
    except (OSError, ValueError, TypeError, AttributeError) as error:
        parser.error(f"cannot load policy for pool measurements: {error}")
    updated = dict(current)
    for raw in args.collect_measurement:
        if "=" not in raw:
            parser.error(f"invalid --collect-measurement: {raw}")
        pool, _, value = raw.partition("=")
        pool = pool.strip()
        if not pool:
            parser.error("invalid --collect-measurement: empty pool name")
        if pool not in configured:
            parser.error(f"pool measurement for unconfigured pool: {pool}")
        try:
            snapshot = json.loads(value)
        except ValueError:
            parser.error(f"invalid --collect-measurement JSON for {pool}")
        if not isinstance(snapshot, dict) or any(
                k not in ("balance", "closing", "expires", "available") for k in snapshot):
            parser.error(f"invalid --collect-measurement fields for {pool}")
        for field in ("balance", "closing", "expires"):
            if field in snapshot and not (type(snapshot[field]) in (int, float)
                                          and math.isfinite(snapshot[field]) and snapshot[field] >= 0):
                parser.error(f"invalid {field} in --collect-measurement for {pool}")
        if "available" in snapshot and not isinstance(snapshot["available"], bool):
            parser.error(f"invalid available in --collect-measurement for {pool}")
        existing = updated.get(pool)
        updated[pool] = dict(existing or {}, **snapshot)
    try:
        _atomic_write_measurements(path, updated)
    except (OSError, ValueError) as error:
        parser.error(f"cannot write pool measurements: {error}")
    return path.name


def _trusted_measurements():
    path = _measurement_path()
    try:
        absolute = path.absolute()
        if absolute.is_symlink() or any(p.is_symlink() for p in absolute.parents):
            return {}
        if not absolute.is_file() or absolute.stat().st_size > 1024 * 1024:
            return {}
        data = json.loads(absolute.read_bytes(), object_pairs_hook=unique_fields)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for pool, snap in data.items():
        if not isinstance(pool, str) or not pool.strip() or not isinstance(snap, dict):
            continue
        clean = {}
        for field in ("balance", "closing", "expires"):
            if field in snap and type(snap[field]) in (int, float) and math.isfinite(snap[field]) and snap[field] >= 0:
                clean[field] = snap[field]
        if isinstance(snap.get("available"), bool):
            clean["available"] = snap["available"]
        out[pool] = clean
    return out


def _policy_pool_trust(pool, measured, routes, pool_cfg):
    # Trust comes only from local policy: never from agent names the caller
    # declares inside the pools payload (`measured` is kept for signature
    # compatibility and deliberately ignored).
    matched = [r for r in (routes or {}).values() if isinstance(r, dict) and (r.get("pool") or r.get("agent")) == pool]
    cfg = (pool_cfg or {}).get(pool) if isinstance(pool_cfg, dict) else None
    configured = isinstance(cfg, dict) or bool(matched)
    billings = {r.get("billing") for r in matched if isinstance(r.get("billing"), str)}
    # A paid or mixed-binding pool is never trusted; an explicit pool config
    # must not launder a mixed/paid route binding into trusted.
    if "paid" in billings or len(billings) > 1:
        return configured, False
    if isinstance(cfg, dict):
        if cfg.get("billing") == "paid":
            return configured, False
        if cfg.get("unmetered") is True or cfg.get("billing") == "low_cost":
            return configured, True
    if matched and all(r.get("unmetered") is True or r.get("billing") == "low_cost" for r in matched):
        return configured, True
    return configured, False


def _pool_billing_tier(pool, routes, pool_cfg):
    """Policy billing tier for a pool: a pool binding any paid route is
    strictly ``paid`` (including mixed pools, which never masquerade as
    low_cost/unmetered); otherwise low_cost/unmetered, subscription or None."""
    cfg = (pool_cfg or {}).get(pool) if isinstance(pool_cfg, dict) else None
    matched = [r for r in (routes or {}).values()
               if isinstance(r, dict) and (r.get("pool") or r.get("agent")) == pool]
    tiers = {r.get("billing") for r in matched if isinstance(r.get("billing"), str)}
    if "paid" in tiers:
        return "paid"
    if len(tiers) > 1:
        return "mixed"
    if isinstance(cfg, dict) and isinstance(cfg.get("billing"), str) and cfg["billing"].strip():
        return cfg["billing"]
    if matched and all(r.get("billing") == "low_cost" or r.get("unmetered") is True for r in matched):
        return "low_cost"
    if matched and all(r.get("billing") == "subscription" for r in matched):
        return "subscription"
    return None


def _fill_trusted_pools(q, s, routes, pool_cfg, directive, missing_out=None):
    raw = q.get("pools")
    require(raw is None or isinstance(raw, dict), "invalid_field:pools")
    pools = {}
    for key, value in (raw or {}).items():
        pools[label(key, "invalid_field:pools")] = value
        require(isinstance(value, dict), "invalid_field:pools")
    managed = isinstance(s, dict) and s.get("protocol") == "2.3"
    budget = s.get("budget") if isinstance(s, dict) and isinstance(s.get("budget"), dict) else {}
    required = [k for k in budget if k != "stages"] if managed else list(pools)
    for pool in required:
        pools.setdefault(pool, {})
    measurements = _trusted_measurements()
    for pool, p in pools.items():
        configured, trusted = _policy_pool_trust(pool, p, routes, pool_cfg)
        meas = measurements.get(pool) or {}
        if p.get("unmetered") is True and not trusted:
            require(False, "invalid_field:pools.unmetered")
        if meas:
            for field in ("balance", "closing", "expires", "available"):
                if field in meas and p.get(field) is not None and p[field] != meas[field]:
                    require(False, f"pool_measurement_override_forbidden:{pool}")
        for field, value in meas.items():
            if p.get(field) is None:
                p[field] = value
        # Tiered measurement: a policy-trusted low-cost/unmetered pool (the
        # ``dsh`` default pool included) is unmetered whenever its snapshot
        # is incomplete -- a placeholder ``unmetered=False`` from a dispatch
        # template must not turn a trusted pool into a missing measurement.
        # A complete snapshot stays finite (never rewritten to unmetered).
        if trusted and any(p.get(f) is None for f in ("balance", "closing", "expires")):
            p["unmetered"] = True
        if p.get("unmetered") is True or pool not in required:
            continue
        tier = _pool_billing_tier(pool, routes, pool_cfg)
        for field in ("balance", "closing", "expires"):
            if p.get(field) is None:
                # Paid pools stay strictly fail-closed without explicit user
                # authorization: a missing paid snapshot hard-fails here and
                # is never deferred into a silent fallback selection.
                if tier in ("paid", "mixed") and not directive:
                    require(False, f"missing_measurement:{pool}.{field}")
                if missing_out is not None:
                    # Defer (select path): this pool's candidates are simply
                    # ineligible; an eligible unmetered pool can still win.
                    # select() re-raises missing_measurement when nothing
                    # eligible remains, preserving fail-closed totals.
                    missing_out.setdefault(pool, f"missing_measurement:{pool}.{field}")
                    break
                require(False, f"missing_measurement:{pool}.{field}")
        tiers = {r.get("billing") for r in (routes or {}).values()
                 if isinstance(r, dict) and (r.get("pool") or r.get("agent")) == pool
                 and isinstance(r.get("billing"), str)}
        mixed_pool = tier == "mixed" or (tier == "paid" and len(tiers) > 1)
        if mixed_pool and not directive:
            grant = q.get("paid")
            if not (isinstance(grant, dict) and grant.get("authorized") is True):
                require(False, f"missing_paid_authorization:{pool}")
    q["pools"] = pools


def _is_cross_pool(a):
    if a.get("coordReserve") is None:
        return False
    c_shared = a.get("coordSharedPool")
    c_pool = a.get("coordPool")
    if c_shared is None and c_pool is None:
        return False
    a_shared = a["sharedPool"] if a.get("sharedPool") is not None else a["pool"]
    if c_shared is not None:
        return c_shared != a_shared
    return c_pool != a["pool"]


def _run_closed(s):
    return isinstance(s, dict) and (
        s.get("status") in ("closed", "archived")
        or any(s.get(flag) is True for flag in ("sealed", "archived", "closed")))


def _attempt_open(a):
    return a.get("result") in (None, "unknown", "launching", "running")


def _active_pool_holds(runs, pool, p=None, pools=None):
    pool_cfg = pools.get(pool) if isinstance(pools, dict) else None
    if isinstance(p, dict) and p.get("sharedPool") is not None:
        target_shared = actual_pool_id(pool, p)
    elif isinstance(pool_cfg, dict) and pool_cfg.get("sharedPool") is not None:
        target_shared = actual_pool_id(pool, pool_cfg)
    else:
        target_shared = label(pool)
    seen_exec = set()
    seen_coord = set()
    for s in runs.values():
        # Terminal runs never hold pool balance: their unsettled attempts
        # (e.g. pull_sync-synthesized "done" receipts without actuals) must
        # not leak reserves forever.
        if _run_closed(s):
            continue
        for node in s["nodes"].values():
            role = node.get("card", {}).get("role")
            for a in node["attempts"]:
                aid = a.get("attempt")
                is_absent = a.get("result") == "absent"
                if _attempt_open(a) and "actual" not in a and "execActual" not in a and not is_absent:
                    if aid is None or aid not in seen_exec:
                        a_shared = a["sharedPool"] if a.get("sharedPool") is not None else a["pool"]
                        if a_shared == target_shared:
                            if aid is not None:
                                seen_exec.add(aid)
                            yield amount(a["reserve"]), role, "exec", a
                if _attempt_open(a) and "actual" not in a and "coordActual" not in a and not is_absent:
                    if a.get("coordReserve") is not None and _is_cross_pool(a):
                        if aid is None or aid not in seen_coord:
                            a_coord_shared = a["coordSharedPool"] if a.get("coordSharedPool") is not None else a.get("coordPool")
                            if a_coord_shared is not None and a_coord_shared == target_shared:
                                if aid is not None:
                                    seen_coord.add(aid)
                                yield amount(a["coordReserve"]), "coordinate", "coord", a


def _same_unit_credible(p, unit_key="burnUnit"):
    pool_unit, unit_ok = _pool_unit(p)
    if not unit_ok:
        return False, "unit_mismatch"
    if p.get("burnTrusted") is False or p.get("burnMeasured") is False or p.get("trendTrusted") is False:
        return False, "untrusted"
    if ("burnTrusted" in p and p["burnTrusted"] is not True) or ("burnMeasured" in p and p["burnMeasured"] is not True):
        return False, "untrusted"
    if "trendTrusted" in p and p["trendTrusted"] is not True:
        return False, "untrusted"
    for src_key in ("burnSource", "trendSource"):
        if src_key in p:
            src = p[src_key]
            if not isinstance(src, str) or not src.strip() or src.strip().lower() in (
                "unknown", "untrusted", "estimated", "guess", "fabricated", "none", "mock"
            ):
                return False, "untrusted"
    if "burnSamples" in p and amount(p["burnSamples"]) < 1:
        return False, "untrusted"
    other_unit = p.get(unit_key)
    if other_unit is not None:
        if not isinstance(other_unit, str) or not other_unit.strip():
            return False, "unit_mismatch"
        if not pool_unit or other_unit != pool_unit:
            return False, "unit_mismatch"
    if unit_key == "burnUnit" and p.get("burnRate") is not None:
        if other_unit is None or not pool_unit:
            return False, "unit_mismatch"
    if unit_key == "coordBurnUnit" and p.get("coordBurnRate") is not None:
        if other_unit is None or not pool_unit:
            return False, "unit_mismatch"
    return True, None


def _dedup_coord_reserves(p):
    items = p.get("coordReserves")
    if not isinstance(items, list):
        return 0.0
    pool_unit, unit_ok = _pool_unit(p)
    require(unit_ok, "unit_mismatch")
    dedup = {}
    for idx, item in enumerate(items):
        if isinstance(item, dict):
            if item.get("unit") and item.get("currency") and item["unit"] != item["currency"]:
                raise ValueError("unit mismatch")
            item_unit = item.get("unit") or item.get("currency")
            if item_unit is not None and (not pool_unit or item_unit != pool_unit):
                raise ValueError("unit mismatch")
            key = item.get("id") or item.get("node") or item.get("role") or f"#{idx}"
            val = amount(item.get("amount", item.get("reserve", 0)))
            dedup[key] = max(dedup.get(key, 0.0), val)
        else:
            dedup[f"#{idx}"] = amount(item)
    return sum(dedup.values())


def _remaining_work(s, node_name, p):
    if isinstance(p, dict) and p.get("remainingWork") is not None:
        return amount(p["remainingWork"])
    if not isinstance(s, dict):
        return 0
    count = 0
    for name, n in s.get("nodes", {}).items():
        if name == node_name:
            continue
        if n.get("acceptance") in ("passed", "waived"):
            continue
        if any(a.get("result") == "unknown" for a in n.get("attempts", [])):
            continue
        count += 1
    return count


def _attempt_pool_spent(a, pool):
    """Return cost attributed to `pool` for attempt `a` (0 for absent without actual)."""
    is_absent = a.get("result") == "absent"
    cross = _is_cross_pool(a)
    total = 0.0
    if a["pool"] == pool:
        if "execActual" in a:
            total += amount(a["execActual"])
        elif "actual" in a:
            if cross:
                coord_part = amount(a["coordActual"]) if "coordActual" in a else min(amount(a["actual"]), amount(a.get("coordReserve", 0.0)))
                total += round(max(0.0, amount(a["actual"]) - coord_part), 6)
            else:
                total += amount(a["actual"])
        elif not is_absent:
            total += amount(a["reserve"])
    if cross and a.get("coordPool") == pool:
        if "coordActual" in a:
            total += amount(a["coordActual"])
        elif "actual" in a:
            if "execActual" in a:
                total += round(max(0.0, amount(a["actual"]) - amount(a["execActual"])), 6)
            else:
                total += min(amount(a["actual"]), amount(a.get("coordReserve", 0.0)))
        elif not is_absent:
            total += amount(a.get("coordReserve", 0.0))
    return round(total, 6)


def _attempt_total_spent(a):
    """Return total cost across pools for attempt `a` (0 for absent without actual)."""
    if "actual" in a:
        return amount(a["actual"])
    has_e = "execActual" in a
    has_c = "coordActual" in a
    cross = _is_cross_pool(a)
    if has_e or has_c:
        e_val = amount(a["execActual"]) if has_e else (0.0 if a.get("result") == "absent" else amount(a["reserve"]))
        c_val = amount(a["coordActual"]) if has_c else (0.0 if a.get("result") == "absent" or not cross else amount(a.get("coordReserve", 0.0)))
        return round(e_val + c_val, 6)
    if a.get("result") == "absent":
        return 0.0
    return round(amount(a["reserve"]) + (amount(a.get("coordReserve", 0.0)) if cross else 0.0), 6)


def _attempt_unit(a, pools=None):
    plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
    u = plan.get("currency") or plan.get("unit") or a.get("currency") or a.get("unit")
    if u is None and isinstance(pools, dict) and a.get("pool") in pools:
        u = _pool_unit(pools[a["pool"]])[0]
    return u


def _stage_spec_for_node(s, node_name):
    stage_budgets = s.get("stageBudgets")
    if not isinstance(stage_budgets, dict) and isinstance(s.get("budget"), dict):
        stage_budgets = s["budget"].get("stages")
    if not isinstance(stage_budgets, dict):
        return None, None
    card = s["nodes"][node_name]["card"]
    stage = card.get("stage") or card["role"]
    if stage not in stage_budgets:
        return None, None
    return stage, stage_budgets[stage]


def stage_cap_remaining(s, node_name, pool=None, pools=None, p=None):
    """Return remaining stage-wide cap (None if no shared stage cap configured; -1 on currency conflict)."""
    stage, spec = _stage_spec_for_node(s, node_name)
    if stage is None:
        return None
    if isinstance(spec, dict):
        if "cap" not in spec:
            return None
        cap = amount(spec["cap"])
    else:
        cap = amount(spec)
    cur_unit = None
    if isinstance(p, dict):
        cur_unit, unit_ok = _pool_unit(p)
        if not unit_ok:
            return -1
    elif pool is not None and isinstance(pools, dict) and pool in pools:
        cur_unit, unit_ok = _pool_unit(pools[pool])
        if not unit_ok:
            return -1
    spent = 0.0
    for n in s["nodes"].values():
        if (n["card"].get("stage") or n["card"]["role"]) != stage:
            continue
        for a in n["attempts"]:
            cost = _attempt_total_spent(a)
            if cost > 0 or a.get("result") != "absent":
                a_unit = _attempt_unit(a, pools=pools)
                if cur_unit is not None and a_unit is not None and a_unit != cur_unit:
                    return -1
                if (cur_unit is not None) != (a_unit is not None) and a.get("plan") is not None:
                    return -1
            spent += cost
    return round(cap - spent, 6)


def stage_budget_remaining(s, node_name, pool, pools=None, p=None):
    """Return remaining stage budget enforcing both stage cap and per-pool cap simultaneously."""
    stage, spec = _stage_spec_for_node(s, node_name)
    if stage is None:
        return None
    cap_rem = stage_cap_remaining(s, node_name, pool=pool, pools=pools, p=p)
    if not isinstance(spec, dict):
        return cap_rem
    limits = []
    if cap_rem is not None:
        limits.append(cap_rem)
    if pool in spec:
        cap = amount(spec[pool])
        cur_unit = None
        if isinstance(p, dict):
            cur_unit, unit_ok = _pool_unit(p)
            if not unit_ok:
                return -1
        elif isinstance(pools, dict) and pool in pools:
            cur_unit, unit_ok = _pool_unit(pools[pool])
            if not unit_ok:
                return -1
        spent = 0.0
        for n in s["nodes"].values():
            if (n["card"].get("stage") or n["card"]["role"]) != stage:
                continue
            for a in n["attempts"]:
                cost = _attempt_pool_spent(a, pool)
                if cost > 0:
                    a_unit = _attempt_unit(a, pools=pools)
                    if cur_unit is not None and a_unit is not None and a_unit != cur_unit:
                        return -1
                spent += cost
        limits.append(round(cap - spent, 6))
    if not limits:
        return None
    return min(limits)


def remaining(pool, p, runs, pools=None, s=None, node_name=None, now=None):
    now = time.time() if now is None else now
    unmetered = p.get("unmetered") is True
    expired = (p.get("expires") is not None and amount(p["expires"]) <= now) if unmetered else amount(p["expires"]) <= now
    if expired or p.get("frozen", False) is not False or amount(p.get("rateLimitUntil", 0)) > now \
            or amount(p.get("rateLimit429", 0)) > 0:
        return 0
    pool_unit, unit_ok = _pool_unit(p)
    require(unit_ok, "unit_mismatch")
    if unmetered:
        return float("inf")
    active = list(_active_pool_holds(runs, pool, p=p, pools=pools))
    held = sum(amt for amt, _, _, _ in active)
    closing = amount(p["closing"])
    reserves = p.get("reserves")
    if isinstance(reserves, dict):
        for uk in ("unit", "currency"):
            if uk in reserves and reserves[uk] is not None:
                require(pool_unit and reserves[uk] == pool_unit, "unit_mismatch")
    by_role = {}
    coord_held_inline = 0.0
    for amt, role, kind, a in active:
        if kind == "coord":
            coord_held_inline += amt
        else:
            if role:
                by_role[role] = by_role.get(role, 0.0) + amt
            if role != "coordinate" and not _is_cross_pool(a) and a.get("coordReserve") is not None:
                coord_held_inline += min(amt, amount(a["coordReserve"]))
    coord_already_held = by_role.get("coordinate", 0.0) + coord_held_inline

    coord_static = amount(reserves["coordinate"]) if isinstance(reserves, dict) and "coordinate" in reserves else 0.0
    review_static = amount(reserves["review"]) if isinstance(reserves, dict) and "review" in reserves else 0.0
    recovery_static = amount(reserves["recovery"]) if isinstance(reserves, dict) and "recovery" in reserves else 0.0
    closing_bucket = amount(reserves["closing"]) if isinstance(reserves, dict) and "closing" in reserves else 0.0
    extra_coord = _dedup_coord_reserves(p)

    # Dynamic coordination reserve from credible same-unit trend and remaining work/time.
    rem_work = _remaining_work(s, node_name, p)
    coord_unit_key = "coordBurnUnit" if "coordBurnUnit" in p else "burnUnit"
    coord_unit_ok, _ = _same_unit_credible(p, coord_unit_key)
    if coord_unit_ok and p.get("coordPerWork") is not None and "coordWorkUnit" in p:
        coord_unit_ok, _ = _same_unit_credible(p, "coordWorkUnit")
    work_need = amount(p["coordPerWork"]) * rem_work if (coord_unit_ok and p.get("coordPerWork") is not None) else 0.0
    time_need = 0.0
    if coord_unit_ok and p.get("coordBurnRate") is not None:
        if p.get(coord_unit_key) is None or not pool_unit:
            time_need = 0.0
        else:
            reset_at = p.get("resetAt", p["expires"])
            horizon = p.get("coordHorizonSeconds")
            if horizon is None and isinstance(s, dict) and node_name:
                horizon = s["nodes"][node_name]["card"].get("deadline")
            if horizon is not None:
                rem_sec = min(max(0.0, amount(reset_at) - now), amount(horizon))
            else:
                rem_sec = max(0.0, amount(reset_at) - now)
            time_need = amount(p["coordBurnRate"]) * (rem_sec / 3600.0)
    coord_dynamic = max(work_need, time_need, extra_coord)
    if coord_static > 0 and rem_work > 0:
        base_free = max(0.0, amount(p["balance"]) - max(closing, closing_bucket) - held)
        t_info = trend_assessment(p, base_free, now)
        if t_info["credible"] and (t_info["pace"] or 0.0) > 1.0:
            uplift = min(0.5, (t_info["pace"] - 1.0) * 0.25)
            coord_dynamic = max(coord_dynamic, round(coord_static * (1.0 + uplift), 6))

    coord_target = max(coord_static, coord_dynamic)
    coord_need = max(0.0, coord_target - coord_already_held)
    review_need = max(0.0, review_static - by_role.get("review", 0.0))
    recovery_need = max(0.0, recovery_static - by_role.get("recovery", 0.0))
    sub_need = coord_need + review_need + recovery_need
    if isinstance(reserves, dict) or coord_dynamic > 0:
        static_need = max(closing, closing_bucket, sub_need)
    else:
        static_need = closing
    return amount(p["balance"]) - static_need - held


def trend_assessment(p, free, now):
    """Evaluate pool consumption trend only on credible same-unit inputs; never fabricate."""
    if isinstance(p, dict) and p.get("unmetered") is True:
        return dict(credible=False, status="unknown", pace=None, rate_per_hour=None, pressure=0.05, tag="未知保守")
    ok_burn, bad_reason = _same_unit_credible(p, "burnUnit")
    if not ok_burn:
        tag = "异单位保守" if bad_reason == "unit_mismatch" else "未知保守"
        return dict(credible=False, status=bad_reason, pace=None, rate_per_hour=None, pressure=0.05, tag=tag)
    ok_cap, cap_bad = _same_unit_credible(p, "capacityUnit")
    if not ok_cap:
        tag = "异单位保守" if cap_bad == "unit_mismatch" else "未知保守"
        return dict(credible=False, status=cap_bad, pace=None, rate_per_hour=None, pressure=0.05, tag=tag)
    capacity = p.get("capacity")
    window = p.get("windowSeconds")
    reset_at = p.get("resetAt", p.get("expires"))
    if capacity is not None and window is not None and reset_at is not None:
        cap = amount(capacity)
        win = amount(window)
        rst = amount(reset_at)
        if cap > 0 and win > 0 and rst > now:
            if free > cap:
                return dict(credible=False, status="conflict", pace=None, rate_per_hour=None, pressure=0.05, tag="未知保守")
            time_left = max(0.0, min(win, rst - now))
            elapsed_ratio = max(0.05, 1.0 - time_left / win)
            used_ratio = max(0.0, 1.0 - free / cap)
            pace = used_ratio / elapsed_ratio
            rate = amount(p["burnRate"]) if p.get("burnRate") is not None else round(max(0.0, cap - free) / (elapsed_ratio * win / 3600.0), 6)
            status = "measured" if p.get("burnRate") is not None else "derived"
            if pace > 1.0:
                return dict(credible=True, status=status, pace=pace, rate_per_hour=rate,
                            pressure=min(0.5, round((pace - 1.0) * 0.25, 4)), tag="跨池软避让")
            return dict(credible=True, status=status, pace=pace, rate_per_hour=rate,
                        pressure=0.0, tag="池裕度健康")
    burn_rate = p.get("burnRate")
    if burn_rate is not None and reset_at is not None and amount(reset_at) > now:
        rate = amount(burn_rate)
        hours_left = max(0.0, (amount(reset_at) - now) / 3600.0)
        projected = rate * hours_left
        pace = (projected / free) if free > 0 else (2.0 if projected > 0 else 1.0)
        if projected > free and free > 0:
            return dict(credible=True, status="measured", pace=pace, rate_per_hour=rate,
                        pressure=min(0.5, round((projected / free - 1.0) * 0.25, 4)), tag="消耗偏快软避让")
        return dict(credible=True, status="measured", pace=pace, rate_per_hour=rate,
                    pressure=0.0, tag="消耗平稳")
    return dict(credible=False, status="unknown", pace=None, rate_per_hour=None, pressure=0.05, tag="未知保守")


def pool_pressure(p, free, now):
    """Cross-pool soft penalty when quota burns faster than reset pace; unknown is conservative."""
    info = trend_assessment(p, free, now)
    return info["pressure"], info["tag"]


def replay(q):
    require(3 <= len(q["smoke"]) <= 5 and all(x is True for x in q["smoke"]), "invalid_field:smoke")
    for k in ("channel", "version", "effort", "tools", "role", "domain", "difficulty", "checker"):
        line(q[k])
    rows = q["pairs"]
    require(any(k.startswith("quality.") for k in q["tolerance"]), "invalid_field:tolerance")
    require(rows and len({label(r["input"]) for r in rows}) == len(rows), "invalid_field:pairs")
    safe = True
    improvements = []
    for r in rows:
        require(r["isolated"] is True and r["blind"] is True, "invalid_field:pairs")
        safe &= r["violations"] == [] and r["approved"] is True
        old, new = r["old"], r["new"]
        require(old.keys() == new.keys() == q["tolerance"].keys() and "seconds" in old,
                "invalid_field:pairs")
        better = set()
        for key in old:
            delta = amount(new[key]) - amount(old[key])
            safe &= delta <= (0 if key.startswith("quality.") else amount(q["tolerance"][key]))
            if delta < 0 and key.startswith(("seconds", "pool.", "fee.")):
                better.add(key)
        improvements.append(better)
    import statistics
    summary = {}
    for side in ("old", "new"):
        seconds = sorted(r[side]["seconds"] for r in rows)
        summary[side] = dict(median=statistics.median(seconds), p95=seconds[math.ceil(.95 * len(rows)) - 1])
    return dict(summary=summary, samples=len(rows), eligible=bool(safe and len(rows) >= max(3, amount(q["minimum"]))
                and set.intersection(*improvements)), defaultChanged=False, pairs=rows)


def agy_ready():
    from conflux_token_gate import token_gate, windows_sources
    from conflux_usage import utc, DATA_ERRORS
    args = Namespace(agy_brain_dir=[], agy_log_dir=[], codex_sessions_dir=None)
    try:
        windows_sources(args, strict=True)
        return token_gate(args.agy_brain_dir, args.agy_log_dir, args.codex_sessions_dir,
                          utc(None), utc, True)["agy_allowed_next"]
    except DATA_ERRORS:
        return False


EFFORT_RANK = {
    "none": 0, "off": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3, "med": 3, "default": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6, "ultra": 6, "ultracode": 6,
}

_ESTIMATE_KEYS = ("failure", "recovery", "review", "reserve",
                  "coldStart", "handoff", "cacheReuseCredit", "rework",
                  "coordCost", "coordSeconds", "coordCacheCredit", "costMeasured",
                  "currency", "unit")


def effort_tie_key(effort, difficulty):
    """Conservative intra-model effort tie-breaker by difficulty; never picks high lexicographically."""
    if effort is None:
        return (0, 0, "")
    key = effort.lower()
    rank = EFFORT_RANK.get(key)
    if rank is None:
        return (2, 0, key)
    if difficulty == "S":
        return (0, rank, key)
    if difficulty == "M":
        if rank == 3:
            return (0, 0, key)
        if rank < 3:
            return (0, 3 - rank, key)
        return (1, rank - 3, key)
    if rank == 4:
        return (0, 0, key)
    if rank == 3:
        return (0, 1, key)
    if rank > 4:
        return (0, rank - 2, key)
    return (1, 4 - rank, key)


def _pool_agents(pool, measured):
    agents = []
    if "agents" in measured:
        raw = measured["agents"]
        require(isinstance(raw, list) and all(isinstance(a, str) and a.strip() for a in raw),
                "invalid_field:agents")
        agents.extend(raw)
    if "agent" in measured and measured["agent"] is not None:
        require(isinstance(measured["agent"], str) and measured["agent"].strip(), "invalid_field:agent")
        agents.append(measured["agent"])
    profiles = measured.get("profiles")
    if profiles is not None:
        require(isinstance(profiles, list) and all(isinstance(item, dict) for item in profiles),
                "invalid_field:profiles")
        for item in profiles:
            if "agent" in item and item["agent"] is not None:
                require(isinstance(item["agent"], str) and item["agent"].strip(), "invalid_field:agent")
                agents.append(item["agent"])
    if not agents:
        agents.append(pool)
    return list(dict.fromkeys(agents))


def _effective_pool_profile(pool, measured, agent, profile_name, model, eff, mode):
    profiles = measured.get("profiles")
    if not profiles:
        return measured
    pool_default_agent = measured.get("agent", pool)
    matched = []
    for idx, item in enumerate(profiles):
        item_agent = item.get("agent", pool_default_agent)
        if item_agent != agent:
            continue
        if "profile" in item and item["profile"] != profile_name:
            continue
        if "model" in item and item["model"] != model:
            continue
        if "effort" in item and item["effort"] != eff:
            continue
        if item.get("mode", mode) != mode:
            continue
        spec = (("mode" in item), ("effort" in item), ("model" in item), ("profile" in item), ("agent" in item))
        matched.append((spec, idx, item))
    if not matched:
        return measured
    matched.sort(key=lambda x: (x[0], x[1]))
    merged = dict(measured)
    merged.update(matched[-1][2])
    return merged


def _build_default_candidate(pool, agent, route, eff, model_version, effective, card):
    if not default_pool_allowed(agent, card, effective)[0]:
        return None
    if "cost" not in effective or "seconds" not in effective:
        return None
    env = label(effective.get("environment", "local"))
    mode = effective.get("mode")
    estimates = {k: effective[k] for k in _ESTIMATE_KEYS if k in effective}
    cand = dict(
        **estimates,
        route=list(route),
        modelVersion=model_version,
        pool=pool,
        channel=effective.get("channel", agent),
        allowed=True,
        available=True,
        local=True,
        permissions=["read"],
        tools=[],
        risks=["low"],
        quality=effective.get("quality", 0),
        cost=effective["cost"],
        seconds=effective["seconds"],
        poolQualified=effective.get("poolQualified"),
        environment=env,
        ability=[card[k] for k in ("role", "domain", "difficulty")],
    )
    if eff is not None:
        cand["effort"] = eff
    if mode is not None:
        cand["mode"] = mode
    if effective.get("trial") is True:
        cand["trial"] = True
    return cand


def default_candidates(card, pools, policy, catalog_cache=None, prefs=None, now=None):
    """Auto-enumerate exact policy + catalog combinations for low-risk read tasks; default only when no exact policy."""
    if (card["role"] not in ("research", "design", "make", "verify")
            or card["difficulty"] not in ("S", "M") or card["permission"] != "read"
            or card["risk"] != "low" or card.get("tools") or card.get("independent", False) is not False):
        return []
    candidates = []
    for pool, measured in pools.items():
        if measured.get("available") is not True:
            continue
        if measured.get("allowed", True) is not True or measured.get("local", True) is not True:
            continue
        for agent in _pool_agents(pool, measured):
            if not default_pool_allowed(agent, card, measured)[0]:
                continue
            all_routes = [key for key, item in policy.items() if key[0] == agent
                          and item["billing"] != "paid"]
            exact_routes = [key for key in all_routes if key[2] != "default"]
            default_routes = [key for key in all_routes if key[:2] == (agent, "default") and key[2] == "default"]
            env = label(measured.get("environment", "local"))
            mode = measured.get("mode")
            modes = list(dict.fromkeys(p.get("mode", mode) for p in measured.get("profiles") or ()
                                       if p.get("agent", measured.get("agent", pool)) == agent))
            for mode in modes or [mode]:
                if exact_routes:
                    cat_entry = (catalog_cache or {}).get(f"{env}:{agent}")
                    if not is_entry_fresh(cat_entry, agent=agent, now=now)[0]:
                        continue
                    model_map = {m["id"]: m for m in cat_entry.get("models", [])
                                 if isinstance(m, dict) and isinstance(m.get("id"), str)}
                    for route in exact_routes:
                        m = model_map.get(route[2])
                        if m is None:
                            continue
                        if measured.get("effort") is not None:
                            effort_choices = [measured["effort"]]
                        else:
                            efforts = list(m.get("efforts") or [])
                            if mode == "chat":
                                for ce in m.get("chatEfforts") or []:
                                    if ce not in efforts:
                                        efforts.append(ce)
                            effort_choices = efforts if efforts else [None]
                        for eff in effort_choices:
                            effective = _effective_pool_profile(pool, measured, agent, route[1], route[2], eff, mode)
                            cand = _build_default_candidate(
                                pool, agent, route, eff, m.get("resolvedModel") or route[2], effective, card)
                            if cand is not None:
                                candidates.append(cand)
                elif len(default_routes) == 1:
                    route = default_routes[0]
                    effective = _effective_pool_profile(pool, measured, agent, route[1], route[2], None, mode)
                    cand = _build_default_candidate(pool, agent, route, None, "unmeasured-default", effective, card)
                    if cand is not None:
                        candidates.append(cand)
    return candidates


def candidates_for(q, card, policy, catalog_cache=None, prefs=None, now=None):
    if "candidates" in q:
        return q["candidates"]
    explicit = os.getenv("CONFLUX_ROUTING")
    config = Path(explicit) if explicit is not None else Path.home() / ".config/conflux/routing.json"
    try:
        config.lstat()
    except FileNotFoundError:
        if explicit is not None:
            raise
        return default_candidates(card, q["pools"], policy, catalog_cache=catalog_cache, prefs=prefs, now=now)
    require(config.is_file() and not config.is_symlink(), "unsafe_state_path")
    catalog = json.loads(config.read_bytes(), object_pairs_hook=unique_fields)
    return catalog["candidates"]


def local_metadata(*args):
    try:
        result = subprocess.run([shutil.which("orca") or "orca", *args, "--environment", "local", "--json"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("unverified parent") from exc
    require(result.returncode == 0, "unverified_parent")
    data = json.loads(result.stdout, object_pairs_hook=unique_fields)
    require(data["ok"] is True, "unverified_parent")
    return data["result"]


def placement(target, mode, sender):
    require(workspace() == target, "workspace_mismatch")
    selector = "path:" + target["path"]
    if mode == "current":
        return ["--worktree", selector]
    # Orca derives new-child ancestry from the coordinator, never from cwd.
    require(mode == "new-child" and sender and not sender.startswith("orca_session_id:"),
            "unverified_parent")
    terminal = local_metadata("terminal", "show", "--terminal", sender)["terminal"]
    tree = local_metadata("worktree", "show", "--worktree", selector)["worktree"]
    require(terminal["handle"] == sender and terminal["worktreeId"] == line(tree["id"]),
            "unverified_parent")
    require(tree["path"] == target["path"] and tree["identity"]["executionHostId"] == "local",
            "placement_mismatch")
    return ["--worktree", "new-child", "--repo", "id:" + label(tree["repoId"])]


COST_CALIBRATION_MIN_SAMPLES = 5
COST_CALIBRATION_MIN_FACTOR = 0.5
COST_CALIBRATION_MAX_FACTOR = 2.0
_MEASURED_COST_KEYS = ("measuredCost", "execCost", "actualCost", "cost", "actual")


def _valid_positive_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def measured_cost_samples(rows, agent=None, model=None, channel=None,
                          unit=None, currency=None, pool_unit=None):
    """Valid positive per-dispatch measured costs for one agent/model/channel.

    Rows match on agent and model (requested or resolved); a row carrying a
    channel must match it, legacy rows without one still count. Damaged rows
    and non-positive/non-numeric costs are skipped.

    Unit consistency: when the pool provides a unit (`unit`/`currency`/
    `pool_unit`, or a pool dict) and a row carries `unit`/`currency`, only
    samples whose unit matches the pool unit are collected; mismatched or
    internally conflicting units are skipped, never mixed into calibration.
    Legacy rows without any unit still count (no unit to contradict).
    """
    expected_unit = pool_unit if pool_unit is not None else (
        unit if unit is not None else currency)
    if isinstance(expected_unit, dict):
        expected_unit = _pool_unit(expected_unit)[0]
    if model is None:
        models = set()
    elif isinstance(model, str):
        models = {model}
    else:
        models = {m for m in model if isinstance(m, str)}
    samples = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        if agent is not None and row.get("agent") != agent:
            continue
        if models and not models.intersection((row.get("model"), row.get("resolvedModel"))):
            continue
        if channel is not None and row.get("channel") is not None and row.get("channel") != channel:
            continue
        row_units = [row[k] for k in ("unit", "currency") if row.get(k) is not None]
        if row_units:
            if len(set(row_units)) > 1:
                continue
            if expected_unit is not None and row_units[0] != expected_unit:
                continue
        for key in _MEASURED_COST_KEYS:
            if _valid_positive_number(row.get(key)):
                samples.append(float(row[key]))
                break
    return samples


def calibrate_cost_weight(static_weight, samples, reference_cost=None, enabled=True):
    """Guarded costWeight calibration; always falls back to the static weight.

    Only when enabled, the static baseline and the reference (pre-weight) cost
    are valid positive numbers, and at least COST_CALIBRATION_MIN_SAMPLES valid
    measured samples exist, is the median measured cost translated into a
    weight clamped to [0.5, 2.0] x static, so peaks or feedback loops cannot
    amplify beyond the guardrails. Returns (weight, "static"|"calibrated").
    """
    if not enabled or not _valid_positive_number(static_weight):
        return static_weight, "static"
    if not _valid_positive_number(reference_cost):
        return static_weight, "static"
    try:
        valid = [float(s) for s in (samples or ()) if _valid_positive_number(s)]
    except TypeError:
        return static_weight, "static"
    if len(valid) < COST_CALIBRATION_MIN_SAMPLES:
        return static_weight, "static"
    desired = statistics.median(valid) / float(reference_cost)
    low = COST_CALIBRATION_MIN_FACTOR * float(static_weight)
    high = COST_CALIBRATION_MAX_FACTOR * float(static_weight)
    return round(min(high, max(low, desired)), 6), "calibrated"


def _directive_candidates(candidates, picked, policy, pool_cfg, card):
    wanted = {tuple(match["route"]) for match in picked.get("matches", [])}
    chosen, seen = [], set()
    for candidate in candidates or []:
        route = candidate.get("route") if isinstance(candidate, dict) else None
        if isinstance(route, list) and tuple(route) in wanted:
            chosen.append(candidate)
            seen.add(tuple(route))
    for match in picked.get("matches", []):
        key = tuple(match["route"])
        if key in seen or key not in policy:
            continue
        item = policy[key]
        agent = key[0]
        pool = item.get("pool") or agent
        trusted = _policy_pool_trust(pool, {}, policy, pool_cfg)[1]
        review = card.get("role") == "review" or card.get("independent") is True
        candidate = dict(
            route=list(key), pool=pool, channel=pool, allowed=True, available=True,
            local=True, tools=list(card.get("tools") or []),
            ability=[card.get("role"), card.get("domain"), card.get("difficulty")],
            permissions=["read"] if review else ["read", "write"],
            risks=sorted({card.get("risk"), "low", "medium", "high"} - {None}),
            cost=1, seconds=600, quality=1,
        )
        if trusted:
            candidate["poolQualified"] = True
        chosen.append(candidate)
        seen.add(key)
    return chosen


def select(s, q, runs, perf=None):
    from conflux_state import fingerprint
    try:
        from conflux_usage import load_ledger_rows
    except Exception:
        load_ledger_rows = None
    node = s["nodes"][q["node"]]
    card = node["card"]
    history = node["attempts"]
    spec_hash = fingerprint(q["spec"], spec=True)
    worktree = card.get("worktree", "current")
    forbidden = {"cwd", "worktree", "repo", "baseBranch"}.intersection(q)
    require(not forbidden, f"invalid_field:{sorted(forbidden)[0]}" if forbidden else "invalid_field:dispatch")
    require(q.get("authorized") is True, "invalid_field:authorized")
    require(isinstance(s.get("budget"), dict), "invalid_field:budget")
    require(isinstance(q.get("paid", {}), dict), "invalid_field:paid")
    policy, pool_cfg = load_policy(Path(os.getenv("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json"))
    inline = [k for k in ("agent", "profile", "model", "plan", "pool", "reserve", "attempt", "takeover", "catalog") if k in q]
    require(not inline, f"invalid_field:{inline[0]}" if inline else "invalid_field:dispatch")
    now = time.time()
    # Profiles cooled by a sustained HTTP 429 (see active_profile_cooldowns)
    # lose to an uncooled sibling profile of the same agent below.
    cooled_profiles = active_profile_cooldowns(runs, now=now)
    for key, until in active_profile_cooldowns({"_run": s}, now=now).items():
        cooled_profiles[key] = max(cooled_profiles.get(key, 0), until)
    directive = q.get("userDirective") or card.get("userDirective")
    require(not directive or (isinstance(directive, str) and directive.strip()), "invalid_field:userDirective")
    missing_pools = {}
    _fill_trusted_pools(q, s, policy, pool_cfg, directive, missing_out=missing_pools)
    prefs = load_preferences(q)
    catalog_cache = load_cache()
    directive_pick = None
    if directive:
        try:
            directive_pick = resolve_directive_model(
                directive, policy, catalog=catalog_cache, environment="local",
                orca_bin=os.environ.get("CONFLUX_ORCA_BIN") or "orca")
        except DirectiveUnmatched:
            require(False, "directive_unmatched")
    # Never let a per-dispatch shortlist mask a configured registry.
    registry = Path(os.environ.get("CONFLUX_ROUTING", Path.home()/".config/conflux/routing.json"))
    managed = s.get("protocol") == "2.3"
    configured = "CONFLUX_ROUTING" in os.environ or registry.exists() or registry.is_symlink()
    if managed or configured:
        q.pop("candidates", None)
    if managed:
        require(set(q["pools"]) == set(s["budget"]), "invalid_field:pools")
        if s.get("coordPool"):
            require(q.get("coordPool", s["coordPool"]) == s["coordPool"], "invalid_field:coordPool")
        require(not q.get("coordPool") or q["coordPool"] in q["pools"], "invalid_field:coordPool")
        if history and history[-1]["result"] == "done":
            if q.get("difficulty", card["difficulty"]) != card["difficulty"]:
                require(q["difficulty"] in ("S","M","L","XL"), "invalid_field:difficulty")
                node.setdefault("difficultyHistory", []).append(dict(
                    previous=card["difficulty"], reason=line(q["difficultyReason"])))
                card["difficulty"] = q["difficulty"]
    q["candidates"] = candidates_for(q, card, policy, catalog_cache=catalog_cache, prefs=prefs, now=now)
    if managed and not configured:
        q["candidates"] = s["qualifications"] or q["candidates"]
    if directive_pick:
        q["candidates"] = _directive_candidates(q["candidates"], directive_pick, policy, pool_cfg, card)
    require(isinstance(q["candidates"], list), "invalid_field:candidates")
    require(isinstance(card.get("tools", []), list), "invalid_field:nodes.tools")
    if "from" in q:
        require(not line(q["from"], "invalid_field:from").startswith("-"), "invalid_field:from")
    previous = None
    require(not history or history[-1]["result"] not in ("unknown", "launching"), "inflight_attempt")
    if history and history[-1]["result"] == "absent":
        previous = history[-1]["plan"]
        require(previous and previous["specHash"] == spec_hash, "spec_fingerprint_mismatch")
    coord_pool = q.get("coordPool") or s.get("coordPool")
    coord_cfg = None
    coord_actual = None
    coord_unknown = False
    if coord_pool is not None:
        coord_pool = label(coord_pool)
        coord_cfg = q["pools"].get(coord_pool) if isinstance(q.get("pools"), dict) else None
        if isinstance(coord_cfg, dict) and coord_pool not in missing_pools and coord_cfg.get("sharedPoolUnknown") is not True:
            coord_actual = actual_pool_id(coord_pool, coord_cfg)
        else:
            coord_unknown = True
            coord_actual = actual_pool_id(coord_pool, coord_cfg) if isinstance(coord_cfg, dict) else None
    # Guarded costWeight calibration is opt-in (request flag, pool flag, or env);
    # the static profiles.costWeight stays the baseline and fallback.
    cost_calibrate_requested = (
        q.get("costCalibrate") is True
        or str(os.environ.get("CONFLUX_COST_CALIBRATE", "")).lower() in ("1", "true", "yes"))
    cost_ledger_rows = None
    from collections import Counter
    rejects = Counter()
    reject_details = Counter()
    def reject(reason, detail=None):
        rejects[reason] += 1
        if detail:
            reject_details[f"{reason}.{detail}"] += 1
        return False
    eligible = []
    agy_state = {}
    missing_hit = None
    for c in q["candidates"]:
        if not isinstance(c.get("route"), list) or len(c["route"]) != 3:
            reject("route"); continue
        route = tuple(c["route"])
        if route not in policy or not all(c.get(k) is True for k in ("allowed", "available", "local")):
            reject("route"); continue
        agent, profile, model = route
        profile_cooled = profile_key(agent, profile) in cooled_profiles
        failures = failure_streak(node, card, agent)
        failure_cooled = failures >= FAILURE_COOLDOWN_THRESHOLD
        if not all(isinstance(v, str) and v.strip() and not v.startswith("-") for v in route):
            reject("route"); continue
        if c["ability"] != [card[k] for k in ("role", "domain", "difficulty")]:
            reject("capability"); continue
        if not all(isinstance(c[k], list) for k in ("tools", "permissions", "risks")):
            reject("capability"); continue
        if card["permission"] not in c["permissions"] or card["risk"] not in c["risks"]:
            reject("capability"); continue
        if not set(card.get("tools", [])) <= set(c["tools"]) or card.get("route", list(route)) != list(route):
            reject("capability"); continue
        if (card["role"] == "review" or card.get("independent", False) is not False) and (
                c.get("independent") is not True or card["permission"] != "read"):
            reject("capability"); continue
        effort = c.get("effort")
        env = label(c.get("environment", "local"))
        mode = c.get("mode")
        ok_chan, chan_reason = check_channel(agent, model, effort, mode, card, c, policy[route], agy_ready, agy_state,
                                  user_directive=directive)
        if not ok_chan:
            reject("channel", chan_reason if isinstance(chan_reason, str) else None); continue
        cat_entry = catalog_cache.get(f"{env}:{agent}")
        ok_cat, resolved_model, cat_reason = verify_candidate_catalog(agent, model, effort, mode, cat_entry, now=now)
        if not ok_cat or not isinstance(resolved_model, str):
            reject("catalog", cat_reason or "invalid_model"); continue
        pool, channel = label(c["pool"]), label(c["channel"])
        if previous and (channel == previous["channel"] or pool == history[-1]["pool"]
                         or all(policy[route][k] == previous["route"][k] for k in ("agent", "model"))):
            reject("route"); continue
        if pool not in s["budget"] or pool not in q["pools"]:
            reject("pool"); continue
        if pool in missing_pools:
            missing_hit = missing_hit or missing_pools[pool]
            reject("pool"); continue
        p = q["pools"][pool]
        pool_unit, pool_unit_ok = _pool_unit(p)
        if not pool_unit_ok:
            reject("pool"); continue
        if c.get("unit") and c.get("currency") and c["unit"] != c["currency"]:
            reject("unit"); continue
        cand_unit = c.get("currency") or c.get("unit")
        if cand_unit is not None and (not pool_unit or cand_unit != pool_unit):
            reject("unit"); continue
        actual_pool = actual_pool_id(pool, p)
        try:
            pool_free = remaining(pool, p, runs, pools=q["pools"], s=s, node_name=q["node"], now=now)
        except ValueError:
            reject("pool"); continue
        spent = sum(_attempt_pool_spent(a, pool) for a in attempts({"run": s}))
        free = min(pool_free, amount(s["budget"][pool]) - spent)
        stage_free = stage_budget_remaining(s, q["node"], pool, pools=q["pools"], p=p)
        if stage_free is not None:
            free = min(free, stage_free)
        pref_rule = match_preference(prefs, agent, model, effort, card["role"], card["domain"], resolved_model)
        if pref_rule and pref_rule["tier"] == "disabled":
            reject("preference"); continue
        if model == "default" and has_disabled_for_agent(prefs, agent, card["role"], card["domain"]):
            reject("preference"); continue
        if model == "default" and has_tier_for_agent(prefs, agent, "restricted", card["role"], card["domain"]):
            reject("preference"); continue
        default_avoid = (model == "default" and has_avoid_for_agent(prefs, agent, card["role"], card["domain"]))
        if pref_rule:
            if pref_rule["tier"] == "avoid" and q.get("allowAvoid") is False and not directive:
                reject("preference"); continue
            if "modes" in pref_rule and (mode is None or mode not in pref_rule["modes"]) and not directive:
                reject("preference"); continue
            if pref_rule["tier"] == "restricted" and not directive:
                grant = q.get("restrictedAuthorized", q.get("paid"))
                scope = dict(authorized=True, run=s["run"], node=q["node"], owner=s["owner"],
                             epoch=s["epoch"], version=s["version"], route=list(route),
                             channel=channel, effort=effort, environment=env, mode=mode)
                if not isinstance(grant, dict) or any(
                        k not in grant or type(grant[k]) is not type(v) or grant[k] != v
                        for k, v in scope.items()):
                    reject("preference"); continue
        if default_avoid and q.get("allowAvoid") is False and not directive:
            reject("preference"); continue
        if pref_rule and pref_rule.get("requirePaid") and policy[route]["billing"] != "paid":
            reject("paid"); continue
        tier = _pool_billing_tier(pool, policy, pool_cfg)
        paid = (policy[route]["billing"] == "paid"
                or tier in ("paid", "mixed")
                or model_requires_paid(model, resolved_model))
        grant = q.get("paid", {})
        if paid and not directive:
            paid_bad = None
            if grant.get("authorized") is not True:
                paid_bad = "missing_authorized"
            elif type(grant.get("version")) is not int or grant.get("version") != s["version"]:
                paid_bad = "version_mismatch"
            elif type(grant.get("epoch")) is not int or grant.get("epoch") != s["epoch"]:
                paid_bad = "epoch_mismatch"
            elif grant.get("node") != q["node"]:
                paid_bad = "node_mismatch"
            elif grant.get("run") != s["run"]:
                paid_bad = "run_mismatch"
            elif grant.get("owner") != s["owner"]:
                paid_bad = "owner_mismatch"
            elif grant.get("route") != list(route):
                paid_bad = "route_mismatch"
            elif grant.get("channel") != channel:
                paid_bad = "channel_mismatch"
            elif not isinstance(grant.get("purpose"), str) or not grant["purpose"].strip():
                paid_bad = "missing_purpose"
            elif not isinstance(p.get("currency"), str) or not p["currency"].strip():
                paid_bad = "missing_pool_currency"
            elif "expires" in grant and amount(grant["expires"]) <= now:
                paid_bad = "grant_expired"
            elif grant.get("currency") != p["currency"]:
                paid_bad = "currency_mismatch"
            if paid_bad is not None:
                reject("paid", paid_bad); continue
        if any(
            (a["pool"] == pool or (a.get("sharedPool") or a["pool"]) == actual_pool)
            and ((a.get("plan") or {}).get("currency") is not None)
            and pool_unit is not None
            and (a.get("plan") or {}).get("currency") != pool_unit
            for a in attempts({"run": s})
        ):
            reject("currency"); continue
        if paid and any(a["pool"] == pool and (a.get("plan") or {}).get("currency") != p["currency"]
                        for a in attempts({"run": s})):
            reject("currency"); continue
        seconds = amount(c["seconds"])
        coord_seconds = amount(c.get("coordSeconds", 0))
        total_seconds = seconds + coord_seconds
        if total_seconds > amount(card.get("deadline", total_seconds)) or amount(c["quality"]) < amount(card.get("minimum", 0)):
            reject("capability"); continue
        failure = amount(c.get("failure", 0))
        require(failure <= 1, "invalid_field:failure")
        weights = {amount(item["costWeight"]) for item in p.get("profiles", [])
                   if item.get("model") == model and "costWeight" in item
                   and item.get("agent", p.get("agent", pool)) == agent}
        require(len(weights) <= 1, "invalid_field:costWeight")
        weight = next(iter(weights), 1)
        require(weight > 0, "invalid_field:costWeight")
        weight_source = "static"
        if cost_calibrate_requested or p.get("costCalibrate") is True:
            if cost_ledger_rows is None:
                ledger_path = Path(os.environ.get("CONFLUX_LEDGER")
                                   or Path.home() / ".local/state/conflux/ledger.jsonl")
                try:
                    cost_ledger_rows = load_ledger_rows(ledger_path)
                except Exception:
                    cost_ledger_rows = []
            samples = measured_cost_samples(cost_ledger_rows, agent=agent,
                                            model=(model, resolved_model), channel=channel,
                                            unit=pool_unit)
            weight, weight_source = calibrate_cost_weight(weight, samples, amount(c["cost"]))
        exec_base = amount(c["cost"]) * weight
        coord_base = (amount(c.get("coordCost", 0)) + amount(c.get("review", 0))
                      + amount(c.get("coldStart", 0)) + amount(c.get("handoff", 0)))
        total_base = exec_base + coord_base
        cache_credit = amount(c.get("cacheReuseCredit", 0))
        coord_credit = amount(c.get("coordCacheCredit", 0))
        total_credit = min(cache_credit, total_base * 0.5)
        exec_deduct = min(exec_base, total_credit)
        coord_deduct = min(coord_base, (total_credit - exec_deduct) + min(coord_credit, coord_base * 0.5))
        recovery_cost = (amount(c["recovery"]) if failure else 0) + amount(c.get("rework", 0))
        exec_expected = round(max(0.0, exec_base - exec_deduct) + failure * recovery_cost, 6)
        coord_expected = round(max(0.0, coord_base - coord_deduct), 6)
        expected = round(exec_expected + coord_expected, 6)
        hold = amount(c.get("reserve", expected))
        if not 0 < expected <= hold:
            reject("budget", "invalid_hold"); continue
        if paid and (not directive or "cap" in grant) and hold > amount(grant.get("cap", 0)):
            reject("budget", "cap_exceeded"); continue
        is_cross_coord = False
        exec_hold = hold
        coord_hold = 0.0
        coord_unit = pool_unit
        if coord_pool is not None and coord_expected > 0:
            if coord_pool in missing_pools:
                missing_hit = missing_hit or missing_pools[coord_pool]
                reject("pool"); continue
            if not isinstance(coord_cfg, dict):
                reject("pool"); continue
            c_unit, c_unit_ok = _pool_unit(coord_cfg)
            if not c_unit_ok:
                reject("pool"); continue
            cand_coord_unit = c.get("coordCurrency") or c.get("coordUnit")
            if c.get("coordUnit") and c.get("coordCurrency") and c["coordUnit"] != c["coordCurrency"]:
                reject("currency"); continue
            if cand_coord_unit is not None and (not c_unit or cand_coord_unit != c_unit):
                reject("currency"); continue
            if actual_pool != coord_actual:
                if (pool_unit or c_unit) and pool_unit != c_unit:
                    reject("currency"); continue
                if coord_pool not in s["budget"]:
                    reject("pool"); continue
                try:
                    coord_pool_free = remaining(coord_pool, coord_cfg, runs, pools=q["pools"], s=s, node_name=q["node"], now=now)
                except ValueError:
                    reject("pool"); continue
                coord_spent = sum(_attempt_pool_spent(a, coord_pool) for a in attempts({"run": s}))
                coord_avail = min(coord_pool_free, amount(s["budget"][coord_pool]) - coord_spent)
                coord_stage_free = stage_budget_remaining(s, q["node"], coord_pool, pools=q["pools"], p=coord_cfg)
                if coord_stage_free is not None:
                    coord_avail = min(coord_avail, coord_stage_free)
                if coord_expected > coord_avail:
                    reject("pool"); continue
                cap_rem = stage_cap_remaining(s, q["node"], pool=pool, pools=q["pools"], p=p)
                if cap_rem is not None and hold > cap_rem:
                    reject("budget"); continue
                is_cross_coord = True
                coord_hold = coord_expected
                exec_hold = round(max(0.0, hold - coord_hold), 6)
                coord_unit = c_unit
        if free <= 0 or exec_hold > free:
            reject("pool", f"insufficient_free(free={round(free, 4)},hold={round(exec_hold, 4)})"); continue
        model_version = "unmeasured-default" if model == "default" else (
            c.get("modelVersion") or resolved_model or "unknown")
        is_trial = bool(c.get("trial", False))
        perf_delta = 0.0
        perf_tag = "new"
        if perf is not None:
            identity = (agent, model, model_version, effort, env, card["domain"], card["role"], card["difficulty"])
            # An unspecified mode overlaps both concrete runtime modes.
            overlapping = (None,) if mode else ("chat", "terminal")
            if any(not evaluate_cell(perf, cell_key(*identity, other))[0] for other in overlapping):
                reject("perf"); continue
            ck = cell_key(*identity, mode)
            ok_perf, perf_delta, perf_tag = evaluate_cell(perf, ck)
            if not ok_perf:
                reject("perf"); continue
        if is_trial:
            trial_route = dict(policy[route], model=resolved_model)
            if paid or model == "default" or perf is None:
                reject("trial"); continue
            cold_trials = q.get("trialColdStartCount", DEFAULT_COLD_TRIALS)
            if type(cold_trials) is not int or not 0 < cold_trials <= DEFAULT_COLD_TRIALS:
                reject("trial"); continue
            if not cold_trial_remaining(perf, trial_route, cold_trials):
                # Billing-only input selects trial_allowed's global ratio gate.
                trial_route = {"billing": trial_route["billing"]}
            if not trial_allowed(perf, card, trial_route, hold,
                                 max_ratio=q.get("trialMaxRatio", 0.05),
                                 trial_budget=q.get("trialBudget"), cold_trials=cold_trials):
                reject("trial"); continue
        trend_info = trend_assessment(p, max(0.0, pool_free), now)
        pressure, pressure_tag = trend_info["pressure"], trend_info["tag"]
        same_pool_penalty = 0.0
        same_pool_tag = None
        if coord_pool is not None:
            if pool == coord_pool or (not coord_unknown and coord_actual is not None and actual_pool == coord_actual and p.get("sharedPoolUnknown") is not True):
                same_pool_penalty = 0.08
                same_pool_tag = "同池避让"
            elif p.get("sharedPoolUnknown") is True:
                same_pool_penalty = 0.05
                same_pool_tag = "未知池保守"
            elif coord_unknown:
                same_pool_penalty = 0.02
                same_pool_tag = "未知池保守"
        cost_measured = bool(c.get("costMeasured") is True or p.get("costMeasured") is True)
        perf_cred = "active" if perf_tag == "active" else ("sparse" if perf is not None and perf_tag in ("new", "trial", "reverify") else "unmeasured")
        if model == "default":
            overall_cred = "缺实测"
        elif not trend_info["credible"] and not cost_measured and perf_tag != "active":
            overall_cred = "缺实测"
        elif perf_tag == "active" or (cost_measured and trend_info["credible"]):
            overall_cred = "高(实测)"
        else:
            overall_cred = "估算"
        tier = pref_rule["tier"] if pref_rule else "normal"
        if default_avoid and tier in ("normal", "preferred"):
            tier = "avoid"
        priority = pref_rule["priority"] if pref_rule else 10
        requested = dict(resolvedModel=resolved_model, agent=agent, profile=profile, model=model, effort=effort,
                         channel=channel, environment=env, mode=mode, modelVersion=model_version)
        plan = dict(route=policy[route], channel=channel, specHash=spec_hash, worktree=worktree,
                    expected=expected, costs=dict(coord=coord_expected, exec=exec_expected, total=expected),
                    credibility=dict(overall=overall_cred, cost="measured" if cost_measured else "estimated",
                                     trend=trend_info["status"], perf=perf_cred,
                                     costWeightSource=weight_source),
                    costWeightSource=weight_source,
                    currency=pool_unit, effort=effort, environment=env,
                    mode=mode, modelVersion=model_version, trial=is_trial, requested=requested)
        if is_cross_coord and coord_unit is not None:
            plan["coordCurrency"] = coord_unit
        if paid:
            cap_val = grant["cap"] if "cap" in grant else hold
            purpose_val = (line(grant["purpose"])
                           if isinstance(grant.get("purpose"), str) and grant["purpose"].strip()
                           else line(f"userDirective:{directive}"))
            plan.update(cap=cap_val, purpose=purpose_val)
        eligible.append(dict(
            paid=paid, tier=tier, priority=priority, expected=expected, free=free, pool_free=max(0.0, pool_free),
            pressure=pressure, pressure_tag=pressure_tag, same_pool_penalty=same_pool_penalty,
            same_pool_tag=same_pool_tag, perf_delta=perf_delta, perf_tag=perf_tag,
            cache_credit=cache_credit, is_trial=is_trial, seconds=total_seconds, route=route,
            profile_cooled=profile_cooled, failure_streak=failures,
            failure_cooled=failure_cooled,
            effort=effort, channel=channel, env=env, pool=pool, actual_pool=actual_pool,
            coord_expected=coord_expected, is_cross_coord=is_cross_coord,
            exec_hold=exec_hold, coord_hold=coord_hold, coord_actual=coord_actual,
            plan=plan, hold=hold, p=p,
        ))
    downgraded_agents = set()
    if eligible:
        uncooled_failure_agents = {item["route"][0] for item in eligible
                                   if not item["failure_cooled"]}
        if uncooled_failure_agents:
            downgraded_agents = {item["route"][0] for item in eligible if item["failure_cooled"]}
            eligible = [item for item in eligible if not item["failure_cooled"]]
    if eligible:
        # Prefer an uncooled sibling profile of the same agent over a cooled
        # one (e.g. claude/yunshu cooled -> claude/beichen), whatever the
        # cost ranking says; a cooled profile with no uncooled sibling stays
        # as the fallback so a fully-cooled agent never deadlocks dispatch.
        uncooled_agents = {item["route"][0] for item in eligible if not item["profile_cooled"]}
        if uncooled_agents:
            eligible = [item for item in eligible
                        if not item["profile_cooled"] or item["route"][0] not in uncooled_agents]
    if not eligible:
        if missing_hit is not None:
            require(False, missing_hit)
        summary = ",".join(f"{k}:{v}" for k, v in sorted(rejects.items()))
        print("rejected=" + (summary or "none"), file=sys.stderr)
        if reject_details:
            detail_summary = ",".join(f"{k}:{v}" for k, v in sorted(reject_details.items()))
            print("rejected_detail=" + detail_summary, file=sys.stderr)
    require(eligible, "no_eligible_candidate")
    has_preferred = any(item["tier"] == "preferred" for item in eligible)
    ranked = []
    for item in eligible:
        tier = item["tier"]
        avoid_rank = 1 if tier == "avoid" else 0
        if tier == "preferred":
            pref_bonus = -round(max(0.05, 0.08 - min(item["priority"], 10) * 0.003), 4)
            eff_perf_delta = 0.0
            pref_tie = (0, item["priority"])
        else:
            pref_bonus = 0.0
            eff_perf_delta = max(-0.04, item["perf_delta"]) if has_preferred else item["perf_delta"]
            pref_tie = (1, 10)
        reasons = []
        if tier == "preferred":
            reasons.append("偏好优先")
        elif tier == "avoid":
            reasons.append("避让兜底")
        if item["is_trial"]:
            reasons.append("低风险试用")
        if item["cache_credit"] > 0:
            reasons.append("缓存复用")
        if item["perf_tag"] == "active" and eff_perf_delta < 0:
            reasons.append("实绩调优")
        if item["same_pool_tag"]:
            reasons.append(item["same_pool_tag"])
        if item["profile_cooled"]:
            reasons.append("429冷却兜底")
        if item["failure_cooled"]:
            reasons.append("连败冷却兜底")
        reasons.append(item["pressure_tag"])
        item["plan"]["reason"] = "·".join(reasons[:3])
        score_denom = item["pool_free"] if item["pool_free"] > 0 else item["free"]
        score_val = round(item["expected"] / score_denom + item["pressure"] + item["same_pool_penalty"] + pref_bonus + eff_perf_delta, 6)
        ranked.append((
            (item["paid"], avoid_rank, score_val, pref_tie, item["seconds"],
             item["route"], effort_tie_key(item["effort"], card["difficulty"]),
             item["channel"], item["env"], item["pool"]),
            item["plan"], item["exec_hold"], item["p"], item["actual_pool"],
            item["coord_expected"], item["is_cross_coord"], item["coord_hold"], item["coord_actual"],
        ))
    score, plan, exec_hold, p, chosen_shared, chosen_coord, chosen_cross, chosen_coord_hold, chosen_coord_shared = min(ranked, key=lambda item: item[0])
    count = len({(i["route"], i["effort"], i["env"], i["pool"]) for i in eligible})
    source = "目录" if configured else "冻结资格" if s.get("qualifications") else "自动" if managed else "兼容"
    reason = "用户指定" if card.get("route") and card.get("userDirective") else (
        "唯一合格" if count == 1 and source != "兼容" else "来源受限" if count == 1 else "综合排序")
    warning = "" if coord_actual is not None and not coord_unknown else "协调池未知"
    plan["selection"] = dict(count=count, source=source, basis=reason, warning=warning,
                             difficulty=card["difficulty"])
    plan["reason"] = "·".join(filter(None, [str(count)+"候选", source, reason, warning, plan["reason"]]))
    if downgraded_agents:
        plan["selection"]["failureDowngrade"] = sorted(downgraded_agents)
        plan["reason"] = "·".join(filter(None, ["连败降级", plan["reason"]]))
    plan["role"] = card["role"]
    base_title = {"make":"制作","verify":"核验","review":"独审","design":"设计",
                  "research":"调研","operate":"操作"}.get(card["role"],"协调") + "-" + str(list(s["nodes"]).index(q["node"])+1)
    plan["title"] = prefixed_task_title(card["role"], base_title)
    plan["workspace"] = s["workspace"]
    plan["placement"] = placement(s["workspace"], worktree, q.get("from"))
    q.update(attempt=uuid4().hex, plan=plan, pool=score[-1], sharedPool=chosen_shared,
             reserve=exec_hold, balance=p.get("balance"), closing=p.get("closing"),
             expires=p.get("expires") if p.get("expires") is not None else q.get("expires"),
             takeover=previous is not None)
    # Only the selected plan can supply derived reservation identity.
    for key in ("coordPool", "coordSharedPool", "coordReserve"):
        q.pop(key, None)
    if chosen_cross and chosen_coord_hold > 0:
        q["coordPool"] = coord_pool
        q["coordSharedPool"] = chosen_coord_shared
        q["coordReserve"] = chosen_coord_hold
    elif chosen_coord > 0:
        q["coordReserve"] = chosen_coord


def pull_sync(s, environment=None, timeout=15, runner=None, **kw):
    """Lazy re-export of the Orca pull-sync derivation (see conflux_events)."""
    from conflux_events import pull_sync as _pull_sync

    return _pull_sync(s, environment, timeout=timeout, runner=runner, **kw)


sync_from_orca = pull_sync
derive_receipts = pull_sync
sync_receipts = pull_sync
pull_receipts = pull_sync
sync_run = pull_sync


_TRANSIENT_LAUNCH_RE = re.compile(
    r"\b(?:429|502|503|504)\b|too many requests|bad gateway|service unavailable"
    r"|gateway timeout|timed?\s*out|outcome_unknown", re.I)
_REQUEST_ID_RE = re.compile(r"[\w.-]{1,128}")


def _walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk_dicts(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _walk_dicts(value)


def _extract_request_id(data):
    for node in _walk_dicts(data):
        for key in ("requestId", "request_id", "retryRequestId"):
            value = node.get(key)
            if isinstance(value, str) and value.strip() and not value.startswith("-"):
                return value.strip()
    return None


def _extract_dispatch_id(data):
    for node in _walk_dicts(data):
        for key in ("dispatchId", "dispatch_id"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _extract_request_status(data):
    """Normalize request-show status to completed/pending/absent, else None."""
    for node in _walk_dicts(data):
        if node.get("present") is False or node.get("exists") is False:
            return "absent"
        for key in ("status", "state", "outcome", "requestStatus"):
            value = node.get(key)
            if not isinstance(value, str):
                continue
            text = value.strip().lower()
            if text in ("completed", "complete", "succeeded", "success", "done", "ok"):
                return "completed"
            if text in ("absent", "not_found", "notfound", "not found", "missing", "never_arrived"):
                return "absent"
            if text in ("pending", "running", "in_progress", "in-progress"):
                return "pending"
    return None


def _request_show(request_id, env):
    """Read-only request-show probe; (status, dispatchId) or (None, None) if unknown.

    Real Orca semantics: ``completed`` means the mutation landed (replay with
    ``--retry-request`` instead of starting a second one), ``pending`` means
    still running/outcome unrecorded, ``absent`` means no receipt is held.
    Absent is not proof nothing happened, so callers may only retry through
    ``--retry-request <id>`` (an idempotent replay), never as a fresh start,
    and any failure here must fail closed as unknown -- never blind-retry.
    """
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        return None, None
    cmd = [shutil.which("orca") or "orca", "orchestration", "request-show",
           "--request", request_id, "--environment", env, "--json"]
    try:
        result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except Exception:
        return None, None
    if getattr(result, "returncode", 1) != 0:
        return None, None
    try:
        data = json.loads(result.stdout, object_pairs_hook=unique_fields)
    except Exception:
        return None, None
    return _extract_request_status(data), _extract_dispatch_id(data)


def _is_operate_launch(q):
    plan = q.get("plan") if isinstance(q.get("plan"), dict) else {}
    route = plan.get("route") if isinstance(plan.get("route"), dict) else {}
    card = plan.get("card") if isinstance(plan.get("card"), dict) else {}
    return any(value == "operate" for value in
               (q.get("action"), q.get("role"), plan.get("role"), plan.get("action"),
                route.get("role"), card.get("role")))


def _launch_retry_delay(attempt):
    try:
        base = float(os.environ.get("CONFLUX_LAUNCH_RETRY_DELAY", "1"))
    except (TypeError, ValueError):
        base = 1.0
    if not math.isfinite(base) or base < 0:
        base = 1.0
    return min(base * (2 ** attempt), 30.0)


def _is_transient_launch(result):
    parts = []
    for raw in (getattr(result, "stdout", None), getattr(result, "stderr", None)):
        if isinstance(raw, bytes):
            parts.append(raw.decode("utf-8", "replace"))
        elif isinstance(raw, str):
            parts.append(raw)
    return bool(_TRANSIENT_LAUNCH_RE.search("\n".join(parts)))


def _launch_receipt_dispatch(result, q, route, ledger):
    from conflux import append_receipt
    from conflux_usage import utc
    try:
        data = json.loads(result.stdout, object_pairs_hook=unique_fields)
    except ValueError:
        require(False, "invalid_launch_receipt")
    require(isinstance(data, dict) and data.get("ok", True) is True and data.get("success", True) is True and not data.get("error"), "invalid_launch_receipt")
    sources = [x for x in (data, data.get("result")) if isinstance(x, dict)]
    ids = {x["dispatchId"] for x in sources if "dispatchId" in x}
    require(len(ids) == 1 and isinstance(next(iter(ids), None), str), "invalid_launch_receipt")
    dispatch, = ids
    label(dispatch)
    observed = {}
    for src in sources:
        if isinstance(src.get("model"), str) and src["model"].strip():
            observed["model"] = src["model"]
        if isinstance(src.get("modelVersion"), str) and src["modelVersion"].strip():
            observed["modelVersion"] = src["modelVersion"]
        if isinstance(src.get("effort"), str) and src["effort"].strip():
            observed["effort"] = src["effort"]
        if isinstance(src.get("runtimeMode"), str) and src["runtimeMode"].strip():
            observed["mode"] = src["runtimeMode"]
        if isinstance(src.get("environment"), str) and src["environment"].strip():
            observed["environment"] = src["environment"]
    resolved = [src["resolvedModel"] for src in sources
                if isinstance(src.get("resolvedModel"), str) and src["resolvedModel"].strip()]
    if resolved:
        observed["model"] = resolved[-1]
    if observed:
        q["observed"] = observed
    append_receipt(ledger, result.stdout, utc(None), route)
    return dispatch


def launch(q):
    from conflux import append_receipt
    from conflux_usage import utc
    from conflux_state import fingerprint
    plan = q["plan"]
    route = plan["route"]
    require(fingerprint(q["spec"], spec=True) == plan["specHash"], "spec_fingerprint_mismatch")
    expires = q.get("expires")
    if expires is None:
        pools = q.get("pools") if isinstance(q.get("pools"), dict) else {}
        pool_cfg = pools.get(q.get("pool"))
        require(isinstance(pool_cfg, dict) and pool_cfg.get("unmetered") is True, "missing_expires")
    else:
        require(type(expires) in (int, float) and math.isfinite(expires), "invalid_field:expires")
        require(expires > time.time(), "expires_expired")
    cmd = [shutil.which("orca") or "orca", "orchestration", "worker-start", "--agent", route["agent"]]
    if route["model"] != "default":
        cmd += ["--model", route["model"]]
    if plan.get("effort"):
        require(route["model"] != "default", "invalid_effort")
        cmd += ["--effort", label(plan["effort"])]
    if route["keep_open_default"]:
        cmd.append("--keep-open")
    if "from" in q:
        sender = line(q["from"])
        require(not sender.startswith("-"), "invalid_field:from")
        cmd += ["--from", sender]
    require(plan["placement"] == placement(plan["workspace"], plan["worktree"], q.get("from")), "placement_mismatch")
    env = label(plan.get("environment", "local"))
    title = prefixed_task_title(plan.get("role") or "worker", plan.get("title", "Conflux"))
    cmd += ["--task-title", title, "--spec-file", q["spec"], *plan["placement"], "--environment", env, "--json"]
    ledger = Path(os.getenv("CONFLUX_LEDGER") or Path.home() / ".local/state/conflux/ledger.jsonl")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    # Idempotency: operate (external-write) nodes are never auto-retried.
    # Other nodes retry at most twice on transient failures, and only after
    # request-show proves the first attempt did not land (absent) -- the
    # retry replays via --retry-request, never as a fresh blind start.  A
    # failed/ambiguous request-show fails closed as launch_timeout_unknown,
    # keeping the attempt unknown for manual reconciliation.
    operate = _is_operate_launch(q)
    request_id = q.get("launchRequestId")
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        request_id = "conflux-" + uuid4().hex
    q["launchRequestId"] = request_id
    max_tries = 1 if operate else 3
    for attempt in range(max_tries):
        try:
            result = subprocess.run(cmd if attempt == 0 else cmd + ["--retry-request", request_id],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        except subprocess.TimeoutExpired:
            if operate:
                require(False, "launch_timeout_unknown")
            status, landed = _request_show(request_id, env)
            if status == "completed" and landed:
                label(landed)
                return landed
            if status == "absent" and attempt + 1 < max_tries:
                time.sleep(_launch_retry_delay(attempt))
                continue
            require(False, "launch_timeout_unknown")
        if result.returncode == 0:
            return _launch_receipt_dispatch(result, q, route, ledger)
        code = result.returncode if isinstance(result.returncode, int) and 1 <= result.returncode <= 255 else 255
        if operate or not _is_transient_launch(result):
            require(False, f"orca_exit_{code}")
        try:
            failed_data = json.loads(result.stdout, object_pairs_hook=unique_fields)
        except Exception:
            failed_data = None
        failed_id = _extract_request_id(failed_data) or request_id
        request_id = failed_id
        q["launchRequestId"] = failed_id
        status, landed = _request_show(failed_id, env)
        if status == "completed" and landed:
            label(landed)
            return landed
        if status == "absent":
            if attempt + 1 < max_tries:
                time.sleep(_launch_retry_delay(attempt))
                continue
            require(False, f"orca_exit_{code}")
        require(False, "launch_timeout_unknown")
    require(False, "launch_timeout_unknown")
