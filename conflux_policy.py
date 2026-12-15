import os
from pathlib import Path
import json

ROUTE_KEY = ("agent", "profile", "model")
ROUTE_FIELDS = {*ROUTE_KEY, "billing", "keep_open_default"}
ROUTE_OPTIONAL_FIELDS = {"pool", "unmetered"}
BILLING = ("subscription", "low_cost", "paid")


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def requires_paid(agent, model, resolved_model=None):
    text = f"{model or ''} {resolved_model or ''}".lower()
    return str(agent or "").casefold() == "claude" or any(k in text for k in ("claude", "opus"))


def load_policy(path):
    policy = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(policy, dict) or not {"routes"} <= set(policy) <= {"routes", "pools"} or not isinstance(policy["routes"], list):
        raise ValueError("policy must contain only a routes list")
    pools = policy.get("pools", {})
    if not isinstance(pools, dict) or any(not isinstance(k, str) or not k.strip() or not isinstance(v, dict) or not set(v) <= {"unmetered", "billing"} or ("unmetered" in v and not isinstance(v["unmetered"], bool)) or ("billing" in v and v["billing"] not in BILLING) for k, v in pools.items()):
        raise ValueError("invalid policy pools")
    routes = {}
    for route in policy["routes"]:
        if (not isinstance(route, dict) or not ROUTE_FIELDS <= set(route) <= ROUTE_FIELDS | ROUTE_OPTIONAL_FIELDS
                or any(not isinstance(route[field], str) or not route[field].strip() for field in ROUTE_KEY)
                or route["billing"] not in BILLING or not isinstance(route["keep_open_default"], bool)
                or ("pool" in route and (not isinstance(route["pool"], str) or not route["pool"].strip()))
                or ("unmetered" in route and not isinstance(route["unmetered"], bool))):
            raise ValueError("invalid policy route")
        key = tuple(route[field] for field in ROUTE_KEY)
        if key in routes:
            raise ValueError("duplicate policy route")
        routes[key] = route
    if any("*" in route[field] for route in routes.values() for field in ROUTE_KEY):
        from conflux_materialize import materialize_routes
        routes = materialize_routes(list(routes.values()))
    return routes, pools


def load_routes(path):
    return load_policy(path)[0]


def preflight(parser, args, loader=None):
    try:
        path = args.policy or Path(os.environ.get("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json")
        return list((loader or load_routes)(path).values())
    except (OSError, ValueError) as error:
        parser.error(f"cannot load policy: {error}")
