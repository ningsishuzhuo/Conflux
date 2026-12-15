"""Single-source load-time materialization of policy model wildcards,
catalog-backed model checks and dispatch task-title helpers."""
import os
import re
import time

ROUTE_KEY = ("agent", "profile", "model")
ROUTE_FIELDS = {*ROUTE_KEY, "billing", "keep_open_default"}
ROUTE_OPTIONAL_FIELDS = {"pool", "unmetered"}
BILLING = ("subscription", "low_cost", "paid")
MODEL_WILDCARD_RE = re.compile(r"^[a-z0-9*._-]+$")
_DIRECTIVE_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._\-\[\]]*")


class DirectiveUnmatched(ValueError):
    """A userDirective precisely named a model that did not hit the catalog."""

    code = "directive_unmatched"

    def __init__(self):
        super().__init__("directive_unmatched")


def requires_paid(agent, model, resolved_model=None):
    """True when a paid channel/model is required (id and resolvedModel both checked)."""
    if str(agent or "").casefold() == "claude":
        return True
    for value in (model, resolved_model):
        if isinstance(value, str) and any(k in value.lower() for k in ("claude", "opus")):
            return True
    return False


def model_requires_paid(model, resolved_model=None):
    for value in (model, resolved_model):
        if isinstance(value, str) and any(k in value.lower() for k in ("claude", "opus")):
            return True
    return False

def route_requires_paid(agent, model, billing, pool=None, routes=None, pool_cfg=None):
    """Paid gate helper: policy billing, pool tier, live catalog resolvedModel/id evidence.

    Non-default models fail closed (treated as paid) when the catalog entry is
    missing, stale/expired, or omits the model.  A local explicit literal
    non-paid route (including legacy claude agent subscriptions) is honored
    only after a fresh catalog confirms the resolved model is not Claude/Opus.
    When ``pool``/``routes`` are supplied, a pool bound to any paid route or
    mixed billings requires paid authorization as well.
    """
    if billing == "paid" or model_requires_paid(model):
        return True
    if pool is not None and routes is not None:
        from conflux_routing import _pool_billing_tier
        if _pool_billing_tier(pool, routes, pool_cfg) in ("paid", "mixed"):
            return True
    if model == "default":
        return False
    from conflux_catalog import load_cache
    entry = _fresh_entry(load_cache(), "local", agent)
    if entry is None:
        return True
    resolved = None
    for item in _models(entry):
        if model in (item.get("id"), item.get("resolvedModel")):
            resolved = item.get("resolvedModel") or model
            break
    if resolved is None:
        return True
    return model_requires_paid(model, resolved)




def wildcard_match(pattern, value):
    if not isinstance(pattern, str) or not isinstance(value, str):
        return False
    regex = "^" + re.escape(pattern.lower()).replace(r"\*", ".*") + "$"
    return re.match(regex, value.lower()) is not None


def _route_error():
    raise ValueError("invalid policy route")


def _validate_route(route):
    if (
        not isinstance(route, dict)
        or not ROUTE_FIELDS <= set(route) <= ROUTE_FIELDS | ROUTE_OPTIONAL_FIELDS
        or any(not isinstance(route[field], str) or not route[field].strip()
               for field in ROUTE_KEY)
        or route["billing"] not in BILLING
        or not isinstance(route["keep_open_default"], bool)
        or ("pool" in route and (not isinstance(route["pool"], str) or not route["pool"].strip()))
        or ("unmetered" in route and not isinstance(route["unmetered"], bool))
    ):
        _route_error()
    for field in ("agent", "profile"):
        if "*" in route[field]:
            raise ValueError("wildcard is only allowed in policy route model")


def materialize_routes(raw_routes):
    """Validate routes and expand model wildcards from the Orca catalog at load."""
    if isinstance(raw_routes, dict):
        raw_routes = list(raw_routes.values())
    if not isinstance(raw_routes, (list, tuple)):
        raise ValueError("policy must contain only a routes list")
    routes, wildcards = {}, []
    for route in raw_routes:
        _validate_route(route)
        if "*" in route["model"]:
            if not MODEL_WILDCARD_RE.fullmatch(route["model"]):
                raise ValueError("invalid policy model wildcard")
            if route["billing"] == "paid":
                raise ValueError("paid policy route cannot use model wildcard")
            if requires_paid(route["agent"], route["model"]):
                raise ValueError("wildcard policy route requires paid billing")
            wildcards.append(route)
            continue
        key = tuple(route[field] for field in ROUTE_KEY)
        if key in routes:
            raise ValueError("duplicate policy route")
        routes[key] = route
    if not wildcards:
        return routes
    agents = list(dict.fromkeys(route["agent"] for route in wildcards))
    environment = os.getenv("CONFLUX_ENVIRONMENT", "local")
    from conflux_catalog import discover_catalog, is_entry_fresh
    catalog = discover_catalog(agents, environment=environment)
    now = int(time.time())
    for route in wildcards:
        agent = route["agent"]
        entry = catalog.get(agent)
        ok, why = is_entry_fresh(entry, agent=agent, now=now)
        if not ok or not isinstance(entry, dict) or entry.get("stale") is True:
            raise ValueError(f"catalog unavailable for wildcard policy route: {why or 'catalog_stale'}")
        matched = []
        for model in entry.get("models") or []:
            if not isinstance(model, dict):
                continue
            mid = model.get("id")
            if not isinstance(mid, str) or not mid.strip():
                continue
            resolved = model.get("resolvedModel")
            resolved = resolved if isinstance(resolved, str) and resolved.strip() else None
            if not (wildcard_match(route["model"], mid)
                    or (resolved and wildcard_match(route["model"], resolved))):
                continue
            if requires_paid(agent, mid, resolved):
                raise ValueError("wildcard policy route matched a paid model")
            if mid not in matched:
                matched.append(mid)
        if not matched:
            raise ValueError("wildcard policy route matched no catalog model")
        for mid in matched:
            key = (agent, route["profile"], mid)
            if key in routes:
                continue
            routes[key] = dict(route, model=mid)
    return routes


def _cache_entry(catalog, environment, agent):
    if not isinstance(catalog, dict):
        return None
    if f"{environment}:{agent}" in catalog:
        return catalog[f"{environment}:{agent}"]
    return catalog.get(agent)


def _fresh_entry(catalog, environment, agent, now=None):
    from conflux_catalog import is_entry_fresh
    entry = _cache_entry(catalog, environment, agent)
    if not isinstance(entry, dict) or entry.get("stale") is True:
        return None
    ok, _ = is_entry_fresh(entry, agent=agent, now=now)
    return entry if ok else None


def _models(entry):
    return [m for m in (entry.get("models") or [])
            if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()]


def _ordered_tokens(text):
    out = []
    for raw in _DIRECTIVE_TOKEN_RE.findall(str(text or "").lower()):
        token = raw.strip(".-")
        if token and token not in out:
            out.append(token)
    return out


def _authorized_routes(routes, agent, model_id, resolved):
    found = []
    for key in routes:
        if not (isinstance(key, tuple) and len(key) == 3 and key[0] == agent):
            continue
        model = key[2]
        if (model == model_id or (resolved and model == resolved)
                or ("*" in model and (wildcard_match(model, model_id)
                                      or (resolved and wildcard_match(model, resolved))))):
            found.append(key)
    return found


def resolve_directive_model(directive, routes, catalog=None, environment="local",
                            now=None, orca_bin="orca", allow_discover=True):
    """Resolve a precisely named directive model against the live Orca catalog.

    Returns None when the directive does not precisely name a model (free text),
    otherwise {"tokens": [...], "matches": [{route, agent, model, resolvedModel}]}.
    Raises DirectiveUnmatched when a named model misses policy+catalog.
    """
    tokens = _ordered_tokens(directive)
    if not tokens or not isinstance(routes, dict):
        return None
    keys = [key for key in routes if isinstance(key, tuple) and len(key) == 3]
    literal = {str(key[2]).lower() for key in keys if "*" not in str(key[2])}
    agents = {str(key[0]).lower() for key in keys}
    profiles = {str(key[1]).lower() for key in keys}
    cache = catalog if isinstance(catalog, dict) else None
    if cache is None:
        from conflux_catalog import load_cache
        cache = load_cache()
    prefixes = set()
    for key in keys:
        value = str(key[2]).lower()
        if "*" in value:
            stem = value.split("*", 1)[0].rstrip("._-")
            if len(stem) >= 2 and stem.replace("_", "").isalnum():
                prefixes.add(stem)
            continue
        if "-" in value:
            head = value.split("-", 1)[0]
            if len(head) >= 2 and head.isalnum():
                prefixes.add(head)
    catalog_models = set()
    for key in keys:
        entry = _fresh_entry(cache, environment, key[0], now=now)
        if not entry:
            continue
        for model in _models(entry):
            mid = model["id"].lower()
            resolved = (model.get("resolvedModel") or model["id"]).lower()
            catalog_models.update((mid, resolved))
            for value in (mid, resolved):
                if "-" in value:
                    head = value.split("-", 1)[0]
                    if len(head) >= 2 and head.isalnum():
                        prefixes.add(head)
    precise = []
    for token in tokens:
        if token in literal or token in catalog_models:
            precise.append(token)
        elif token in agents or token in profiles:
            continue
        elif (not token[0].isdigit() and any(ch in token for ch in "-.[")
              and token.split("-", 1)[0].split(".", 1)[0].split("[", 1)[0] in prefixes):
            precise.append(token)
    if not precise:
        return None

    def hits():
        found = []
        seen = set()
        for token in precise:
            for key in keys:
                agent = key[0]
                entry = _fresh_entry(cache, environment, agent, now=now)
                if not entry:
                    continue
                for model in _models(entry):
                    mid = model["id"]
                    resolved = model.get("resolvedModel")
                    resolved = resolved if isinstance(resolved, str) and resolved.strip() else mid
                    if token != mid.lower() and token != resolved.lower():
                        continue
                    for route_key in _authorized_routes(routes, agent, mid, resolved):
                        if route_key in seen:
                            continue
                        seen.add(route_key)
                        found.append(dict(route=route_key, agent=agent, model=mid,
                                          resolvedModel=resolved))
        return found

    found = hits()
    if found:
        return dict(tokens=precise, matches=found)
    if not allow_discover:
        raise DirectiveUnmatched()
    needed = []
    for token in precise:
        for key in keys:
            model = str(key[2])
            if model.lower() == token or ("*" in model and wildcard_match(model, token)):
                if key[0] not in needed:
                    needed.append(key[0])
    if not needed:
        raise DirectiveUnmatched()
    from conflux_catalog import discover_catalog
    fresh = discover_catalog(needed, environment=environment, refresh=True, orca_bin=orca_bin)
    for agent, entry in fresh.items():
        cache[f"{environment}:{agent}"] = entry
    found = hits()
    if found:
        return dict(tokens=precise, matches=found)
    raise DirectiveUnmatched()


def lookup_resolved_model(agent, model, catalog=None, environment="local", now=None):
    """Best-effort resolvedModel from a fresh catalog entry (no fail-closed)."""
    if model == "default":
        return "unmeasured-default"
    if catalog is None:
        from conflux_catalog import load_cache
        catalog = load_cache()
    entry = _fresh_entry(catalog, environment, agent, now=now)
    if not entry:
        return None
    for model_entry in _models(entry):
        if model in (model_entry.get("id"), model_entry.get("resolvedModel")):
            return model_entry.get("resolvedModel") or model
    return None


def validate_route_catalog(agent, model, catalog=None, environment="local", now=None,
                           orca_bin="orca", discover_stale=True):
    """Fail-closed catalog check for one concrete policy route model.

    ``default`` passes as ``unmeasured-default``; a missing cache entry or a
    present unavailable/expired entry fails closed (stale, expired, or
    unavailable entries get an optional refresh attempt when
    ``discover_stale`` is true), and a fresh entry that omits the model also
    fails closed.
    """
    if model == "default":
        return True, "unmeasured-default", None
    if catalog is None:
        from conflux_catalog import load_cache
        catalog = load_cache()
    entry = _cache_entry(catalog, environment, agent)
    if entry is None:
        return False, None, "catalog_unavailable"
    fresh = _fresh_entry(catalog, environment, agent, now=now)
    if fresh is None and discover_stale:
        from conflux_catalog import discover_catalog
        result = discover_catalog([agent], environment=environment, orca_bin=orca_bin)
        if isinstance(result.get(agent), dict):
            catalog[f"{environment}:{agent}"] = result[agent]
            fresh = _fresh_entry(catalog, environment, agent, now=now)
    if fresh is None:
        from conflux_catalog import is_entry_fresh
        _, why = is_entry_fresh(entry, agent=agent, now=now)
        if isinstance(entry, dict) and entry.get("stale") is True:
            why = "catalog_stale"
        return False, None, why or "catalog_stale"
    for model_entry in _models(fresh):
        if model in (model_entry.get("id"), model_entry.get("resolvedModel")):
            return True, model_entry.get("resolvedModel") or model, None
    return False, None, "model_not_in_catalog"


def prefixed_task_title(role, title, default="Conflux"):
    """Force a single [<role>] prefix on an Orca --task-title value."""
    role_text = str(role or "").strip() or "worker"
    text = str(title or "").strip() or default
    prefix = f"[{role_text}]"
    if text.lower().startswith(prefix.lower()):
        return text
    return f"{prefix} {text}"
