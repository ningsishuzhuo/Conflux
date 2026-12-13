import os
from pathlib import Path
import json

ROUTE_KEY = ("agent", "profile", "model")
ROUTE_FIELDS = {*ROUTE_KEY, "billing", "keep_open_default"}
BILLING = ("subscription", "low_cost", "paid")


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def load_routes(path):
    policy = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(policy, dict) or set(policy) != {"routes"} or not isinstance(policy["routes"], list):
        raise ValueError("policy must contain only a routes list")
    routes = {}
    for route in policy["routes"]:
        if (
            not isinstance(route, dict)
            or set(route) != ROUTE_FIELDS
            or any(not isinstance(route[field], str) or not route[field].strip()
                   for field in ROUTE_KEY)
            or route["billing"] not in BILLING
            or not isinstance(route["keep_open_default"], bool)
        ):
            raise ValueError("invalid policy route")
        key = tuple(route[field] for field in ROUTE_KEY)
        if key in routes:
            raise ValueError("duplicate policy route")
        routes[key] = route
    return routes



def preflight(parser, args, loader=None):
    try:
        path = args.policy or Path(os.environ.get("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json")
        return list((loader or load_routes)(path).values())
    except (OSError, ValueError) as error:
        parser.error(f"cannot load policy: {error}")


def requires_paid(agent, model):
    return agent.casefold() == "claude" or any(k in model.lower() for k in ("claude", "opus"))
