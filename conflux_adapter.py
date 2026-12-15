"""Channel adapters and out-of-repo personal preference matching."""
import json
import os
import re
import tempfile
from pathlib import Path
from conflux_policy import unique_fields
from conflux_state import label, line, require

VALID_TIERS = ("preferred", "normal", "avoid", "disabled", "restricted")
TIER_STRICTNESS = {"disabled": 0, "restricted": 1, "avoid": 2, "preferred": 3, "normal": 4}
VALID_MODES = ("chat", "terminal")
VALID_ROLES = ("coordinate", "research", "design", "make", "verify", "review", "operate")


def validate_rule(rule):
    require(isinstance(rule, dict))
    agent = line(rule["agent"])
    require(not agent.startswith("-"))
    model = line(rule["model"]) if "model" in rule and rule["model"] is not None else None
    if model is not None:
        require(not model.startswith("-"))
    effort = label(rule["effort"]) if "effort" in rule and rule["effort"] is not None else None
    tier = rule.get("tier", "normal")
    require(tier in VALID_TIERS)
    priority = rule.get("priority", 10)
    require(type(priority) is int and priority >= 0)
    roles = rule.get("roles")
    if roles is not None:
        require(isinstance(roles, list) and all(r in VALID_ROLES for r in roles))
    domains = rule.get("domains")
    if domains is not None:
        require(isinstance(domains, list) and all(isinstance(d, str) and d.strip() for d in domains))
    modes = rule.get("modes")
    if modes is not None:
        require(isinstance(modes, list) and modes and all(m in VALID_MODES for m in modes))
    require_paid = rule.get("requirePaid", False)
    require(isinstance(require_paid, bool))
    out = dict(agent=agent, tier=tier, priority=priority, requirePaid=require_paid)
    if model is not None:
        out["model"] = model
    if effort is not None:
        out["effort"] = effort
    if roles is not None:
        out["roles"] = list(roles)
    if domains is not None:
        out["domains"] = list(domains)
    if modes is not None:
        out["modes"] = list(modes)
    return out


def validate_preferences(data):
    require(isinstance(data, dict) and type(data.get("version")) is int and data.get("version") == 1 and isinstance(data.get("rules"), list))
    return dict(version=1, rules=[validate_rule(r) for r in data["rules"]])


def _rule_key(rule):
    return (
        rule["agent"],
        rule.get("model"),
        rule.get("effort"),
        tuple(rule.get("roles") or ()),
        tuple(rule.get("domains") or ()),
    )


def merge_preferences(base, override):
    b = validate_preferences(base)
    o = validate_preferences(override)
    return dict(version=1, rules=b["rules"] + o["rules"])


def write_preferences(path, data):
    """Validate first, then atomically replace a preferences file."""
    validated = validate_preferences(data)
    content = json.dumps(validated, ensure_ascii=False, allow_nan=False).encode("utf-8")
    path = Path(path)
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            name = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


def load_preferences(q=None):
    explicit = os.getenv("CONFLUX_PREFERENCES")
    local = Path.home() / ".config/conflux/preferences.json"
    paths = [local]
    if explicit is not None and Path(explicit) != local:
        paths.append(Path(explicit))
    base = None
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            if explicit is not None and path == Path(explicit):
                raise
            continue
        require(path.is_file() and not path.is_symlink())
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        base = validate_preferences(data) if base is None else merge_preferences(base, data)
    if q is not None and "preferences" in q:
        extra = validate_preferences(q["preferences"])
        return dict(version=1, rules=(base["rules"] if base else []) + extra["rules"])
    return base


def match_preference(prefs, agent, model, effort, role, domain, resolved_model=None):
    if not prefs:
        return None
    matched = []
    for rule in prefs["rules"]:
        if rule["agent"] != agent:
            continue
        if "model" in rule and rule["model"] not in (model, resolved_model):
            continue
        if ("effort" in rule and rule["effort"] != effort
                and not (effort is None and (rule["tier"] in ("disabled", "restricted", "avoid")
                                              or rule.get("requirePaid")))):
            continue
        if "roles" in rule and role not in rule["roles"]:
            continue
        if "domains" in rule and domain not in rule["domains"]:
            continue
        specificity = (
            ("model" in rule) + ("effort" in rule)
            + ("roles" in rule) + ("domains" in rule)
        )
        matched.append((TIER_STRICTNESS[rule["tier"]], -specificity, rule["priority"], rule))
    if not matched:
        return None
    matched.sort(key=lambda item: (item[0], item[1], item[2]))
    chosen = dict(matched[0][3])
    if any(item[3].get("requirePaid") for item in matched):
        chosen["requirePaid"] = True
    mode_sets = [set(item[3]["modes"]) for item in matched if "modes" in item[3]]
    if mode_sets:
        chosen["modes"] = sorted(set.intersection(*mode_sets))
    return chosen


def has_tier_for_agent(prefs, agent, tier, role, domain):
    """Return True if any rule with the given tier applies to this agent/role/domain."""
    if not prefs:
        return False
    for rule in prefs["rules"]:
        if rule["agent"] != agent or rule["tier"] != tier:
            continue
        if "roles" in rule and role not in rule["roles"]:
            continue
        if "domains" in rule and domain not in rule["domains"]:
            continue
        return True
    return False


def has_disabled_for_agent(prefs, agent, role, domain):
    """Return True if any disabled rule applies to this agent/role/domain (blocks default downgrade)."""
    return has_tier_for_agent(prefs, agent, "disabled", role, domain)


def has_disabled_match(prefs, agent, model, resolved_model=None):
    """Return True if any disabled rule matches agent and model/resolvedModel.

    Unfrozen direct dispatch has no role/domain/effort context, so scoped
    disabled rules (roles/domains/effort/modes) still hard-block instead of
    being skipped; ``default`` conservatively matches any disabled rule for
    the agent.
    """
    for rule in (prefs or {}).get("rules", []):
        if rule.get("agent") != agent or rule.get("tier") != "disabled":
            continue
        if model == "default" or "model" not in rule or rule["model"] in (model, resolved_model):
            return True
    return False


def match_unfrozen_preference(prefs, agent, model, resolved_model=None):
    """Conservative match for unfrozen dispatch without role/domain/effort.

    Ignores roles/domains/effort/modes and selects the strictest matched tier
    while merging ``requirePaid``; ``default`` matches every rule for the
    agent, and concrete models match rules without a model or matching the
    model id/resolvedModel.
    """
    matched = []
    for rule in (prefs or {}).get("rules", []):
        if rule.get("agent") != agent:
            continue
        if model != "default" and "model" in rule and rule["model"] not in (model, resolved_model):
            continue
        matched.append(rule)
    if not matched:
        return None
    tier = min((rule["tier"] for rule in matched), key=TIER_STRICTNESS.__getitem__)
    return dict(tier=tier, requirePaid=any(rule.get("requirePaid") for rule in matched))


def has_avoid_for_agent(prefs, agent, role, domain):
    """Return True if any avoid rule applies to this agent/role/domain (blocks default bypass)."""
    return has_tier_for_agent(prefs, agent, "avoid", role, domain)


def default_pool_allowed(agent, card, measured):
    """Channel-specific eligibility for auto-enumerated pools (allows any authorized channel)."""
    if not isinstance(agent, str) or not agent.strip() or agent.startswith("-"):
        return False, "invalid_agent"
    if measured.get("available") is not True:
        return False, "pool_unavailable"
    if measured.get("allowed", True) is not True or measured.get("local", True) is not True:
        return False, "pool_not_allowed"
    if agent == "dsh" and card["role"] not in ("research", "verify"):
        return False, "dsh_default_role"
    return True, None


def check_channel(agent, model, effort, mode, card, candidate, policy_item, agy_ready_fn, agy_state,
                  user_directive=None):
    """Channel-specific constraints isolated in adapter layer."""
    if mode is not None and mode not in VALID_MODES:
        return False, "invalid_mode"
    directive = bool(user_directive) or bool(card.get("userDirective"))
    if agent == "dsh":
        if not directive and (card["role"] not in ("research", "verify", "make", "design")
                              or card["risk"] not in ("low", "medium")):
            return False, "dsh_role_or_risk"
        if not directive and candidate.get("poolQualified") is not True:
            return False, "dsh_unqualified"
    if agent == "antigravity" and not directive:
        if agy_state.get("ready") is None:
            agy_state["ready"] = bool(agy_ready_fn())
        if not agy_state["ready"]:
            return False, "agy_token_gate"
    if effort is not None and (model == "default" or label(effort).startswith("-")):
        return False, "invalid_effort"
    return True, None


def _safe_label(value):
    if isinstance(value, str) and re.fullmatch(r"[\w.-]{1,96}", value):
        return value
    return "unknown"


def _blocking_label(run):
    """Sanitized (project/task/run) for diagnostics: scope user/host and any
    host path never leak into the unfrozen-dispatch error."""
    scope = run.get("scope") if isinstance(run, dict) else None
    project = task = "unknown"
    if isinstance(scope, (list, tuple)) and len(scope) >= 4:
        project, task = _safe_label(scope[2]), _safe_label(scope[3])
    else:
        project, task = _safe_label(run.get("project")), _safe_label(run.get("task"))
    return f"{project}/{task}/{_safe_label(run.get('run'))}"


def check_unfrozen(cwd, root=None, user_directive=None):
    """Read the atomic V2 snapshot without initializing state on the draft path."""
    root = root or Path.home() / ".local/state/conflux/v2"
    path = root / "runs.json"
    lock = root / "lock"
    if any(p.is_symlink() for p in (root, path, lock)):
        raise ValueError("unsafe V2 state")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if lock.exists() and lock.stat().st_size:
            raise ValueError("missing_v2_state")
        return
    from conflux_state import Reason, digest
    try:
        envelope = json.loads(raw, object_pairs_hook=unique_fields)
        runs = envelope["data"]
        ok = isinstance(runs, dict) and envelope["sha"] == digest(runs)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        if user_directive:
            return
        raise Reason("runs_corrupted")
    if not ok:
        if user_directive:
            return
        raise Reason("runs_corrupted")
    if user_directive:
        return
    targets = {Path.cwd().resolve(), cwd.resolve(strict=True)}
    identities = {(s.st_dev, s.st_ino) for s in map(Path.stat, targets)}
    blockers = []
    for run in runs.values():
        if not isinstance(run, dict) or run.get("successor"):
            continue
        if run.get("status") in ("archived", "closed") or any(
            run.get(flag) is True for flag in ("sealed", "archived", "closed")
        ):
            continue
        ws = run.get("workspace")
        if isinstance(ws, str):
            ws = {"path": ws}
        if not isinstance(ws, dict):
            continue
        name = ws.get("path")
        identity = (ws.get("device"), ws.get("inode"))
        if not (isinstance(name, str) and Path(name) in targets) and identity not in identities:
            continue
        nodes = run.get("nodes")
        if not nodes or any(n.get("acceptance") not in ("passed", "waived") for n in nodes.values()):
            blockers.append(_blocking_label(run))
    if blockers:
        raise ValueError(
            "active frozen task requires conflux v2 dispatch; blocking_runs=" + ",".join(blockers))
