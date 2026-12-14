"""Orca model catalog discovery, local TTL cache and exact policy intersection."""
import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from conflux_policy import unique_fields
from conflux_state import atomic, line, require

# Strong-validation (dispatch) freshness default, preserved for
# is_entry_fresh/verify_candidate_catalog callers that pass no ttl.
DEFAULT_TTL = 300
# Preflight/catalog display default: discovery and intersection reuse a
# catalog entry for up to 30 minutes unless CONFLUX_CATALOG_TTL overrides.
PREFLIGHT_TTL = 1800


def _grace():
    raw = os.getenv("CONFLUX_CATALOG_STALE_GRACE", "60")
    return int(raw) if raw.isdecimal() and len(raw) <= 6 else 0


def _cache_path(explicit=None):
    if explicit is not None:
        return Path(explicit)
    env = os.getenv("CONFLUX_CATALOG_CACHE")
    return Path(env) if env else Path.home() / ".local/state/conflux/v2/catalog_cache.json"


def _ttl(explicit=None, default=DEFAULT_TTL):
    if explicit is not None:
        return int(explicit)
    raw = os.getenv("CONFLUX_CATALOG_TTL")
    return int(raw) if raw and raw.isdigit() else default


def parse_orca_models(raw):
    data = json.loads(raw, object_pairs_hook=unique_fields) if isinstance(raw, (str, bytes)) else raw
    require(isinstance(data, dict) and data.get("ok") is True and isinstance(data.get("result"), dict))
    res = data["result"]
    agent = line(res["agent"])
    models = []
    for item in res.get("models") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            continue
        efforts = [e["value"] for e in (item.get("efforts") or [])
                   if isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()]
        chat_efforts = [e["value"] for e in (item.get("chatEfforts") or [])
                        if isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()]
        entry = dict(
            id=item["id"],
            resolvedModel=item.get("resolvedModel") or item["id"],
            label=item.get("label") or item["id"],
            isDefault=bool(item.get("isDefault", False)),
            efforts=efforts,
            chatEfforts=chat_efforts,
            effortsKnown=bool(item.get("effortsKnown", False)),
            defaultEffort=item.get("defaultEffort"),
        )
        models.append(entry)
    return dict(
        agent=agent,
        origin=res.get("origin") or "unknown",
        fetchedAt=res.get("fetchedAt"),
        models=models,
        status="ok",
    )


def load_cache(cache_path=None):
    path = _cache_path(cache_path)
    try:
        path.lstat()
    except FileNotFoundError:
        return {}
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache, cache_path=None):
    path = _cache_path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        return
    atomic(path.parent, path, json.dumps(cache, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _discover_one(agent, environment, cached, ttl_sec, now, orca_bin):
    """Fetch one agent's catalog entry. Returns (entry, cache_entry) where
    cache_entry is None when the cache must not be updated for this agent."""
    cmd = [shutil.which(orca_bin) or orca_bin, "agent", "models", "--agent", agent, "--environment", environment, "--json"]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        if proc.returncode == 0:
            parsed = parse_orca_models(proc.stdout)
            require(parsed["agent"] == agent)
            parsed["cachedAt"] = int(time.time())
            parsed["environment"] = environment
            return parsed, parsed
        error = f"orca_exit_{proc.returncode}"
    except subprocess.TimeoutExpired:
        error = "orca_timeout"
    except OSError as exc:
        error = f"{type(exc).__name__}:{exc.errno}"
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        error = f"invalid_catalog:{type(exc).__name__}"
    # Never expose command arguments, stdout or stderr in diagnostics.
    if (isinstance(cached, dict) and cached.get("status") == "ok"
            and cached.get("environment", environment) == environment
            and (not cached.get("stale") or "staleUntil" in cached)):
        stale = dict(cached, stale=True, error=error)
        stamp = cached.get("cachedAt")
        if type(stamp) in (int, float) and 0 < stamp <= now:
            deadline = stamp + min(ttl_sec, _ttl()) + _grace()
            stale["staleUntil"] = min(deadline, cached.get("staleUntil", deadline))
        if is_entry_fresh(stale, agent, ttl=ttl_sec)[0]:
            return stale, stale
        return stale, None
    return dict(agent=agent, environment=environment, status="unavailable",
                models=[], error=error), None


def discover_catalog(agents, environment="local", cache_path=None, ttl=None, refresh=False, orca_bin="orca"):
    """Query `orca agent models --json` (read-only, never launches a worker) with local TTL cache.

    ttl=None resolves to the preflight TTL (1800s, or CONFLUX_CATALOG_TTL);
    pass an explicit ttl to override. Cache misses are fetched concurrently
    (one thread per pending agent, no background process) while result order,
    timeout and stale-fallback semantics match the previous serial loop.
    """
    now = int(time.time())
    ttl_sec = _ttl(ttl, PREFLIGHT_TTL)
    cache = load_cache(cache_path)
    changed = False
    result = {}
    pending = []
    for agent in dict.fromkeys(agents):
        cached = cache.get(f"{environment}:{agent}")
        if not refresh and not (isinstance(cached, dict) and cached.get("stale")) and is_entry_fresh(cached, agent=agent, now=now, ttl=ttl_sec)[0]:
            result[agent] = cached
        else:
            pending.append((agent, cached))
    if pending:
        def fetch(item):
            agent, cached = item
            entry, cache_entry = _discover_one(agent, environment, cached, ttl_sec, now, orca_bin)
            return agent, entry, cache_entry

        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            fetched = list(pool.map(fetch, pending))
        for agent, entry, cache_entry in fetched:
            result[agent] = entry
            if cache_entry is not None:
                cache[f"{environment}:{agent}"] = cache_entry
                changed = True
    result = {agent: result[agent] for agent in dict.fromkeys(agents)}
    if changed:
        try:
            _save_cache(cache, cache_path)
        except OSError:
            pass
    return result


def is_entry_fresh(entry, agent=None, now=None, ttl=None):
    if not isinstance(entry, dict) or entry.get("status") != "ok":
        return False, "catalog_unavailable"
    if agent is not None and entry.get("agent") != agent:
        return False, "catalog_agent_mismatch"
    cached_at = entry.get("cachedAt")
    ttl_sec = _ttl(ttl)
    now_ts = int(time.time()) if now is None else now
    if type(cached_at) not in (int, float) or not 0 < cached_at <= now_ts:
        return False, "catalog_expired"
    if entry.get("stale") is True:
        deadline = entry.get("staleUntil")
        if (not entry.get("error") or type(deadline) not in (int, float)
                or not now_ts <= deadline or now_ts > cached_at + ttl_sec + _grace()):
            return False, "catalog_stale"
    elif now_ts - cached_at > ttl_sec:
        return False, "catalog_expired"
    return True, None


def intersect_policy(policy, catalog, environment="local", now=None, ttl=None, with_unlisted=False):
    """Exact intersection of policy routes and discovered Orca catalog. Never auto-expands policy.

    By default the unauthorized discovered models are reported only as
    `discovered_unlisted_count`; pass with_unlisted=True to also include the
    full `discovered_unlisted` array. ttl=None resolves to the preflight TTL
    (1800s, or CONFLUX_CATALOG_TTL); explicit ttl overrides.
    """
    ttl_sec = _ttl(ttl, PREFLIGHT_TTL)
    routes = list(policy.values()) if isinstance(policy, dict) else list(policy)
    policy_models = {(r["agent"], r["model"]) for r in routes}
    verified = []
    default_routes = []
    missing = []
    for r in routes:
        agent, model = r["agent"], r["model"]
        if model == "default":
            default_routes.append(dict(route=[agent, r["profile"], model], billing=r["billing"],
                                       unmeasured=True, efforts=[]))
            continue
        entry = catalog.get(agent)
        ok_entry, reason = is_entry_fresh(entry, agent=agent, now=now, ttl=ttl_sec)
        if not ok_entry:
            missing.append(dict(route=[agent, r["profile"], model], reason=reason))
            continue
        found = next((m for m in entry.get("models", []) if isinstance(m, dict) and model in (m.get("id"), m.get("resolvedModel"))), None)
        if found is None:
            missing.append(dict(route=[agent, r["profile"], model], reason="not_in_catalog"))
        else:
            verified.append(dict(
                route=[agent, r["profile"], model],
                billing=r["billing"],
                resolvedModel=found.get("resolvedModel") or model,
                efforts=found.get("efforts", []),
                chatEfforts=found.get("chatEfforts", []),
                effortsKnown=found.get("effortsKnown", False),
                defaultEffort=found.get("defaultEffort"),
            ))
    unlisted = []
    for agent, entry in catalog.items():
        if not is_entry_fresh(entry, agent=agent, now=now, ttl=ttl_sec)[0]:
            continue
        for m in entry.get("models", []):
            if isinstance(m, dict) and isinstance(m.get("id"), str) and (agent, m["id"]) not in policy_models:
                unlisted.append(dict(agent=agent, id=m["id"], label=m.get("label", m["id"]),
                                     efforts=m.get("efforts", []), authorized=False))
    result = dict(
        environment=environment,
        diagnostics={agent: dict(error=e["error"], stale=e.get("stale", False),
                                 staleUntil=e.get("staleUntil"))
                     for agent, e in catalog.items() if isinstance(e, dict) and e.get("error")},
        verified=verified,
        default_routes=default_routes,
        discovered_unlisted_count=len(unlisted),
        missing_from_catalog=missing,
    )
    if with_unlisted:
        result["discovered_unlisted"] = unlisted
    return result


def verify_candidate_catalog(agent, model, effort, mode, catalog_entry, now=None, ttl=None):
    """Fail-closed validation of candidate (model, effort, mode) against fresh catalog entry."""
    if model == "default":
        if effort is not None:
            return False, None, "default_forbids_effort"
        return True, "unmeasured-default", None
    ok_entry, reason = is_entry_fresh(catalog_entry, agent=agent, now=now, ttl=ttl)
    if not ok_entry:
        return False, None, reason
    found = next((m for m in catalog_entry.get("models", []) if isinstance(m, dict) and model in (m.get("id"), m.get("resolvedModel"))), None)
    if found is None:
        return False, None, "model_not_in_catalog"
    allowed = set(found.get("efforts") or ())
    if mode == "chat":
        allowed |= set(found.get("chatEfforts") or ())
    if effort is None and found.get("effortsKnown", False) and len(allowed) > 1:
        return False, None, "effort_required"
    if effort is not None:
        if effort not in allowed:
            return False, None, "effort_not_supported" if found.get("effortsKnown", False) else "efforts_unknown"
    return True, found.get("resolvedModel") or model, None


def preflight_info(routes, environment="local", refresh=False, ttl=None, orca_bin="orca", with_unlisted=False):
    """Read-only preflight helper for `conflux usage --preflight` with auto discovery.

    ttl=None uses the preflight TTL (1800s); with_unlisted=True expands the
    full discovered_unlisted array instead of only its count.
    """
    info = dict(policy_routes=routes)
    agents = list(dict.fromkeys(r["agent"] for r in routes))
    if agents:
        catalog = discover_catalog(agents, environment=environment, ttl=ttl, refresh=refresh, orca_bin=orca_bin)
        info["catalog_intersection"] = intersect_policy(routes, catalog, environment, ttl=ttl,
                                                        with_unlisted=with_unlisted)
    return info
