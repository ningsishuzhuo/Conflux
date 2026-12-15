"""Local cooperative checkpoint store. All writes serialize across runs and pools."""
import argparse, getpass, hashlib, json, math, os, platform, re, subprocess, sys, tempfile, time
from pathlib import Path
from conflux_handoff import exclusive_lock
from conflux_policy import load_policy, load_routes, unique_fields

FAILED_RESULTS = frozenset(("failed", "failure", "error", "stopped", "cancelled", "canceled", "abandoned"))


class Reason(ValueError):
    """Sanitized, machine-readable rejection reason (never carries host data)."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def reason(error):
    code = getattr(error, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]*(?::[A-Za-z0-9_.-]{1,64})?", code):
        return code
    return "invalid_json" if isinstance(error, (TypeError, KeyError)) else "invalid_state"


def require(ok, code="invalid_state"):
    if not ok:
        raise Reason(code)


def label(x, code="invalid_state"):
    require(isinstance(x, str) and re.fullmatch(r'[\w.-]{1,96}', x), code)
    return x


def line(x, code="invalid_state"):
    require(isinstance(x, str) and x.strip() and x.splitlines() == [x], code)
    return x


def _session_id():
    for key in ("ORCA_AGENT_SESSION_ID", "CONFLUX_COORD_HANDLE"):
        value = os.environ.get(key)
        if value:
            return line(value, "invalid_field:session")
    return None


def _session_owner(session):
    return "session:" + session


def _sync_write_allowed(s):
    """Derived-receipt persistence obeys the same ownerSession fencing as
    ``mutate``: a bound run is writable only by its persisted session.
    Read-only views skip the write instead of bypassing the fence."""
    bound = s.get("ownerSession") or None
    session = _session_id()
    return bool((bound is not None and session == bound)
                or (bound is None and session is None))


def _owner_label(x, code="invalid_field:owner"):
    require(isinstance(x, str) and re.fullmatch(r'[\w.:-]{1,160}', x), code)
    return x


def _field_value(q, name):
    require(name in q, f"missing_field:{name}")
    return q[name]


def _label_field(q, name):
    return label(_field_value(q, name), f"invalid_field:{name}")


def _line_field(q, name):
    return line(_field_value(q, name), f"invalid_field:{name}")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def identity(q):
    return [getpass.getuser(), platform.node(), _label_field(q, "project"), _label_field(q, "task")]


def workspace():
    root = Path.cwd().resolve(strict=True)
    stat = root.stat()
    return dict(path=str(root), device=stat.st_dev, inode=stat.st_ino)


def _workspace_path(ws):
    if isinstance(ws, str):
        return ws or None
    if isinstance(ws, dict):
        path = ws.get("path")
        return path if isinstance(path, str) and path else None
    return None


def _workspace_path_matches(ws, current):
    """Same-path reopening after a directory rebuild (new inode) still
    identifies the same workspace for claim/close/archive."""
    stored = _workspace_path(ws)
    if stored is None or not isinstance(current, dict):
        return False
    current_path = current.get("path")
    if not isinstance(current_path, str) or not current_path:
        return False
    if stored == current_path:
        return True
    try:
        return str(Path(stored).resolve(strict=False)) == str(Path(current_path).resolve(strict=False))
    except (OSError, RuntimeError):
        return False


def _nonneg(x):
    require(_amount_value(x), "invalid_field:stageBudgets")
    return x


def _validate_stage_budgets(raw):
    require(isinstance(raw, dict) and raw, "invalid_field:stageBudgets")
    out = {}
    for stage, spec in raw.items():
        key = label(stage)
        if isinstance(spec, dict):
            require(spec, "invalid_field:stageBudgets")
            out[key] = {label(k): _nonneg(v) for k, v in spec.items()}
        else:
            out[key] = _nonneg(spec)
    return out


def _base_state(q):
    require(q.get("confirmed") is True, "missing_field:confirmed")
    require(isinstance(q.get("nodes"), dict) and q["nodes"], "invalid_field:nodes")
    require(isinstance(q.get("decisions"), list), "invalid_field:decisions")
    contract = _field_value(q, "contract")
    require(contract and isinstance(contract, (str, dict)), "invalid_field:contract")
    _field_value(q, "budget")
    nodes = {}
    for name, card in q["nodes"].items():
        require(isinstance(card, dict), "invalid_field:nodes.card")
        stored = dict(card)
        for k in "goal output evidence risk permission domain difficulty".split():
            value = card.get(k)
            require(isinstance(value, str) and value.strip() and value.splitlines() == [value],
                    f"invalid_field:nodes.{k}")
        raw_inputs = card.get("inputs")
        if isinstance(raw_inputs, list):
            require(raw_inputs and all(isinstance(v, str) and v.strip() and v.splitlines() == [v]
                                       for v in raw_inputs), "invalid_field:nodes.inputs")
            stored["inputs"] = "；".join(raw_inputs)
        else:
            require(isinstance(raw_inputs, str) and raw_inputs.strip()
                    and raw_inputs.splitlines() == [raw_inputs], "invalid_field:nodes.inputs")
        if "stage" in card:
            line(card["stage"], "invalid_field:nodes.stage")
        if "scope" in card:
            scopes = [card["scope"]] if isinstance(card["scope"], str) else card["scope"]
            require(isinstance(scopes, list) and scopes
                    and all(line(v, "invalid_field:nodes.scope") for v in scopes),
                    "invalid_field:nodes.scope")
        require("route" not in card or (isinstance(card["route"], list) and len(card["route"]) == 3
                                        and all(line(v, "invalid_field:nodes.route") for v in card["route"])),
                "invalid_field:nodes.route")
        require(card.get("worktree", "current") in ("current", "new-child"), "invalid_field:nodes.worktree")
        require(card.get("role") in "coordinate research design make verify review operate".split(), "invalid_field:nodes.role")
        require(isinstance(card.get("deps"), list) and all(isinstance(d, str) and d in nodes for d in card["deps"]),
                "invalid_field:nodes.deps")
        unlock = card.get("unlock", "accept")
        require(unlock in ("accept", "receipt"), "invalid_field:nodes.unlock")
        if unlock == "receipt":
            require(card.get("role") in ("research", "design", "make", "verify")
                    or (card.get("role") == "review" and card.get("permission") == "read"),
                    "invalid_field:nodes.unlock")
            for dep in card["deps"]:
                require(not (nodes[dep]["card"].get("risk") == "high"
                             and card.get("permission") != "read"), "invalid_field:nodes.unlock")
        if "source" in card:
            source = card["source"]
            require(isinstance(source, dict), "invalid_field:nodes.source")
            require(source.get("kind") in ("remote-pr", "local"), "invalid_field:nodes.source.kind")
            line(source.get("url"), "invalid_field:nodes.source.url")
            if source.get("headSha") is not None:
                require(isinstance(source["headSha"], str)
                        and re.fullmatch(r"[0-9a-fA-F]{40}", source["headSha"]),
                        "invalid_field:nodes.source.headSha")
        nodes[label(name)] = dict(card=stored, acceptance="pending", attempts=[], feedback=[])
    state = dict(workspace=workspace(), scope=identity(q), run=_label_field(q, "run"),
                 owner=_owner_label(_field_value(q, "owner")), epoch=1,
                 version=0, title=_line_field(q, "title"), contract=contract, nodes=nodes,
                 budget=q["budget"], decisions=q["decisions"], next=_line_field(q, "next"),
                 start=int(time.time()), blocker="", artifacts={})
    if "stageBudgets" in q:
        state["stageBudgets"] = _validate_stage_budgets(q["stageBudgets"])
    if "coordPool" in q and q["coordPool"] is not None:
        state["coordPool"] = label(q["coordPool"], "invalid_field:coordPool")
    return state


def _amount_value(x):
    return (type(x) is int and 0 <= x <= sys.float_info.max
            or type(x) is float and math.isfinite(x) and x >= 0)


def _validate_qualifications(items):
    require(isinstance(items, list), "invalid_field:qualifications")
    for i, candidate in enumerate(items):
        prefix = f"invalid_field:qualifications.{i}"
        require(isinstance(candidate, dict), prefix)
        for key in ("route", "ability", "tools", "permissions", "risks"):
            values = candidate.get(key)
            require(isinstance(values, list)
                    and (key not in ("route", "ability") or len(values) == 3)
                    and all(isinstance(v, str) and v.strip() and
                            (key != "route" or not v.startswith("-")) for v in values),
                    f"{prefix}.{key}")
        for key in ("allowed", "available", "local"):
            require(isinstance(candidate.get(key), bool), f"{prefix}.{key}")
        for key in ("pool", "channel"):
            label(candidate.get(key), f"{prefix}.{key}")
        for key in ("cost", "seconds", "quality"):
            require(_amount_value(candidate.get(key)), f"{prefix}.{key}")
        if "independent" in candidate:
            require(isinstance(candidate["independent"], bool), f"{prefix}.independent")
        for key in ("effort", "environment"):
            if key in candidate:
                label(candidate[key], f"{prefix}.{key}")
        if "mode" in candidate:
            require(candidate["mode"] in ("chat", "terminal"), f"{prefix}.mode")
        ability = candidate["ability"]
        require(ability[0] in "coordinate research design make verify review operate".split(),
                f"{prefix}.ability")
        require(ability[2] in ("S", "M", "L", "XL"), f"{prefix}.ability")


def _trusted_routing_candidates():
    explicit = os.environ.get("CONFLUX_ROUTING")
    path = Path(explicit) if explicit else Path.home() / ".config/conflux/routing.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    except Exception:
        return None
    candidates = data.get("candidates") if isinstance(data, dict) else None
    return candidates if isinstance(candidates, list) else None


def _static_match(candidate, card, budget):
    if not isinstance(candidate, dict):
        return False
    route = candidate.get("route")
    if not (isinstance(route, list) and len(route) == 3
            and all(isinstance(v, str) and v.strip() and not v.startswith("-") for v in route)):
        return False
    if candidate.get("ability") != [card.get(k) for k in ("role", "domain", "difficulty")]:
        return False
    tools, permissions, risks = candidate.get("tools"), candidate.get("permissions"), candidate.get("risks")
    if not all(isinstance(v, list) for v in (tools, permissions, risks)):
        return False
    card_tools = card.get("tools", [])
    if not isinstance(card_tools, list) or not set(card_tools) <= set(tools):
        return False
    if card.get("permission") not in permissions or card.get("risk") not in risks:
        return False
    if "route" in card and card["route"] != route:
        return False
    if (card.get("role") == "review" or card.get("independent", False) is not False) and (
            candidate.get("independent") is not True or card.get("permission") != "read"):
        return False
    # dsh channel rules depend on a dispatch-time userDirective, so they are
    # not statically decidable at freeze and never hard-block here.
    if candidate.get("mode") is not None and candidate["mode"] not in ("chat", "terminal"):
        return False
    if not all(candidate.get(k) is True for k in ("allowed", "available", "local")):
        return False
    pool = candidate.get("pool")
    return isinstance(budget, dict) and pool != "stages" and pool in budget


def _qualification_preflight(state, explicit):
    candidates = []
    if explicit and isinstance(state.get("qualifications"), list):
        candidates += state["qualifications"]
    trusted = _trusted_routing_candidates()
    if trusted:
        candidates += trusted
    if not candidates:
        return ["qualifications:no_static_candidates"]
    for node_id, node in state["nodes"].items():
        if not any(_static_match(c, node["card"], state.get("budget")) for c in candidates):
            raise Reason(f"invalid_field:qualifications.node.{node_id}")
    return []


def _load_local_policy():
    path = Path(os.environ.get("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json")
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return load_policy(path)
    except Exception:
        return None


def _auto_qualifications(state, loaded):
    """Static candidates from the local policy; paid routes skipped, pools returned."""
    if loaded is None:
        return [], None
    from conflux_routing import _policy_pool_trust
    routes, pool_cfg = loaded
    budget = state.get("budget") or {}
    pools, quals = set(pool_cfg), []
    for route in sorted(routes):
        item = routes[route]
        pool = item.get("pool") or route[0]
        pools.add(pool)
        if item.get("billing") == "paid" or pool not in budget:
            continue
        trusted = route[0] == "dsh" and _policy_pool_trust(pool, {}, routes, pool_cfg)[1]
        for node in state["nodes"].values():
            card = node["card"]
            review = card.get("role") == "review" or card.get("independent") is True
            candidate = dict(
                route=list(route), tools=list(card.get("tools") or []),
                ability=[card.get(k) for k in ("role", "domain", "difficulty")],
                permissions=["read"] if review else ["read", "write"],
                risks=sorted({card.get("risk"), "low", "medium", "high"} - {None}),
                allowed=True, available=True, local=True, pool=pool, channel=pool,
                cost=1, seconds=60, quality=1)
            if route[0] == "dsh":
                candidate["poolQualified"] = bool(trusted)
            if review:
                candidate["independent"] = True
            quals.append(candidate)
    return quals, pools


def initial(q):
    require(q.get("protocol", "2.3") == "2.3", "invalid_field:protocol")
    state = _base_state(q)
    state["protocol"] = "2.3"
    explicit_quals = "qualifications" in q
    state["qualifications"] = q.get("qualifications", [])
    _validate_qualifications(state["qualifications"])
    raw_budget = state["budget"]
    require(isinstance(raw_budget, dict) and raw_budget, "invalid_field:budget")
    budget = dict(raw_budget)
    for key, value in budget.items():
        if key == "stages":
            try:
                budget[key] = _validate_stage_budgets(value)
            except Reason:
                raise Reason("invalid_field:budget") from None
        else:
            require(_amount_value(value), "invalid_field:budget")
    state["budget"] = budget
    if state.get("coordPool") is not None:
        require(state["coordPool"] != "stages" and state["coordPool"] in budget, "invalid_field:coordPool")
    for node in state["nodes"].values():
        card = node["card"]
        if "route" in card:
            require(isinstance(card.get("userDirective"), str) and card["userDirective"].strip()
                    and card["userDirective"].splitlines() == [card["userDirective"]], "invalid_field:userDirective")
    generated, policy_pools = _auto_qualifications(state, _load_local_policy())
    if not explicit_quals:
        state["qualifications"] = generated
        _validate_qualifications(state["qualifications"])
    state["warnings"] = _qualification_preflight(
        state, explicit_quals or bool(state["qualifications"]))
    if policy_pools is not None and os.environ.get("CONFLUX_POLICY"):
        names = [k for k in state["budget"] if k != "stages"]
        if state.get("coordPool"):
            names.append(state["coordPool"])
        for pool in dict.fromkeys(names):
            if pool not in policy_pools:
                state["warnings"].append(f"unconfigured_pool:{pool}")
    return state


def _is_closed(s):
    return s.get("status") in ("closed", "archived") or any(
        s.get(flag) is True for flag in ("sealed", "archived", "closed"))


def _inflight(s):
    for node in s.get("nodes", {}).values():
        for a in node.get("attempts", []) or []:
            if isinstance(a, dict) and (a.get("result") in ("unknown", "launching", "running")
                                        or (not a.get("result") and not a.get("plan"))):
                return True
    return False


STALE_RUN_SECONDS_DEFAULT = 24 * 60 * 60


def _stale_run_seconds():
    raw = os.environ.get("CONFLUX_STALE_RUN_SECONDS")
    if raw is None or not str(raw).strip():
        return STALE_RUN_SECONDS_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return STALE_RUN_SECONDS_DEFAULT
    return max(0, int(value)) if math.isfinite(value) else STALE_RUN_SECONDS_DEFAULT


def _is_stale_run(s, now=None):
    """Aged run with no plausibly active worker: terminal for blocking
    purposes (non-blocking ``stale_frozen_run`` warning, clean close), but
    never a license to fabricate receipts for its attempts."""
    if not isinstance(s, dict) or _is_closed(s):
        return False
    now = int(time.time()) if now is None else int(now)
    threshold = _stale_run_seconds()
    stamps = []
    for key in ("updated", "start"):
        value = s.get(key)
        if type(value) in (int, float) and math.isfinite(value):
            stamps.append(value)
    open_recent = False
    for node in (s.get("nodes") or {}).values():
        if not isinstance(node, dict):
            continue
        for a in node.get("attempts", []) or []:
            if not isinstance(a, dict):
                continue
            for key in ("start", "end", "time"):
                value = a.get(key)
                if type(value) in (int, float) and math.isfinite(value):
                    stamps.append(value)
            if a.get("result") in ("unknown", "launching", "running") or (
                    not a.get("result") and not a.get("plan")):
                started = a.get("start")
                if type(started) in (int, float) and math.isfinite(started) and now - started < threshold:
                    open_recent = True
                elif started is None and not stamps:
                    open_recent = True
    if open_recent or not stamps:
        return False
    return now - max(stamps) >= threshold


is_stale_run = _is_stale_run


def _select_once(s, q, runs, perf, root):
    """Under the V2 lock, suppress unchanged failed routes across CLI processes."""
    from conflux_routing import select
    if root is None or s.get("protocol") != "2.3":
        return select(s, q, runs, perf=perf)
    node = q["node"]
    require(isinstance(node, str) and node in s["nodes"], "invalid_field:node")
    marker = root / ("blocked-" + digest([s["scope"], s["run"], node]))
    require(not marker.is_symlink(), "unsafe_state_path")
    config = Path.home() / ".config/conflux"
    small_files = [config / "preferences.json", config / "policy.json", config / "routing.json",
                   Path.home() / ".local/state/conflux/pool_measurements.json"]
    for key in ("CONFLUX_PREFERENCES", "CONFLUX_POLICY", "CONFLUX_ROUTING", "CONFLUX_POOL_MEASUREMENTS"):
        if os.getenv(key):
            small_files.append(Path(os.environ[key]))
    catalog_files = [root / "catalog_cache.json"]
    if os.getenv("CONFLUX_CATALOG_CACHE"):
        catalog_files.append(Path(os.environ["CONFLUX_CATALOG_CACHE"]))

    def _content_stamp(p):
        try:
            return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
        except OSError:
            return None

    def _catalog_stamp(p):
        try:
            stat = p.stat() if p.is_file() else None
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size) if stat else None

    stamps = [(str(p), _content_stamp(p)) for p in small_files]
    stamps += [(str(p), _catalog_stamp(p)) for p in catalog_files]
    pools = q.get("pools", {})
    require(isinstance(pools, dict) and all(isinstance(p, dict) for p in pools.values()), "invalid_field:pools")
    fields = ("balance", "closing", "expires", "available", "frozen", "capacity", "unit", "currency",
              "sharedPool", "sharedPoolUnknown", "windowSeconds", "unmetered")
    snapshot = {k: {field: p.get(field) for field in fields}
                for k, p in pools.items()}
    progress = {
        k: (n.get("acceptance"), [(a.get("result"), a.get("verdict"))
                                  for a in (n.get("attempts") or ()) if isinstance(a, dict)])
        for k, n in sorted((s.get("nodes") or {}).items())
    }
    signature = digest([s["epoch"], progress, snapshot, stamps,
                        q.get("difficulty"), bool(q.get("userDirective"))])
    if marker.exists() and 0 <= time.time() - marker.stat().st_mtime < 300:
        require(marker.read_bytes() != signature.encode(), "dispatch_paused")
    try:
        select(s, q, runs, perf=perf)
    except Reason as exc:
        if exc.code == "no_eligible_candidate":
            atomic(root, marker, signature.encode())
        raise
    marker.unlink(missing_ok=True)


def mutate(op, s, q, runs, perf=None, root=None):
    session = _session_id()
    bound = s.get("ownerSession") or None
    if q.get("owner"):
        owner = q["owner"]
    elif op == "claim" and session is not None:
        # Takeover by a (possibly new) session: an omitted owner denotes the
        # persisted pre-claim owner read via status, not the caller's own
        # session-derived alias (which would never match a stopped run
        # bound to a previous session).
        owner = s["owner"]
    elif op in ("close", "archive") and _is_stale_run(s):
        # Clean stale close: the bound session is gone by definition, so an
        # omitted owner denotes the persisted owner (read via status).
        owner = s["owner"]
    else:
        owner = _session_owner(session) if session else None
    require(owner is not None, "missing_field:owner")
    require(owner == s["owner"], "stale_owner_or_version")
    if op == "claim":
        # A bound run may be claimed from a new session once the previous
        # session has stopped, but never anonymously: a bound claim still
        # requires some session. Unbound legacy runs keep the no-session
        # path (test_claim_bound_run_without_session_rejected).
        require(bound is None or session is not None, "stale_owner_or_version")
    elif op in ("close", "archive") and _is_stale_run(s):
        # A stale run may be closed by a successor session without the dead
        # bound session; explicit owner above still must match the record.
        pass
    else:
        require(not bound or (session is not None and session == bound), "stale_owner_or_version")
        # An unbound run may only be written without a session (legacy/test
        # compatibility); in a session environment it must first be claimed so
        # the caller's session becomes the persisted binding.
        require(bound is not None or session is None, "stale_owner_or_version")
    for k in ("epoch", "version"):
        if k in q:
            require(type(q[k]) is int and q[k] == s[k], "stale_owner_or_version")
    q.update(owner=owner, epoch=s["epoch"], version=s["version"])
    if op in ("dispatch", "intent") or (op == "receipt" and "retry" in q):
        require(s.get("workspace") == workspace(), "workspace_mismatch")
    elif op in ("claim", "close", "archive"):
        require(_workspace_path_matches(s.get("workspace"), workspace()), "workspace_mismatch")
    if op in ("close", "archive"):
        require(not _is_closed(s), "already_closed")
        require(q.get("force") is True or not _inflight(s) or _is_stale_run(s), "inflight_attempt")
    elif _is_closed(s):
        require(False, "already_closed")
    skip = set()
    if op in ("receipt", "settle", "feedback", "bind", "close", "archive"):
        skip = set(s["artifacts"])
    elif op == "checkpoint":
        require(isinstance(q.get("files", []), list), "invalid_field:files")
        require(isinstance(q.get("untrackFiles", []), list), "invalid_field:untrackFiles")
        skip = {p for p in q.get("files", []) if isinstance(p, str)}
        skip |= {p for p in q.get("untrackFiles", []) if isinstance(p, str)}
    elif op in ("dispatch", "intent"):
        raw_skips = q.get("untrackFiles") or []
        require(isinstance(raw_skips, list) and all(isinstance(p, str) for p in raw_skips),
                "invalid_field:untrackFiles")
        skip = set(raw_skips)
        node_name = q.get("node") if isinstance(q.get("node"), str) else None
        card = s.get("nodes", {}).get(node_name, {}).get("card", {}) if node_name else {}
        source = card.get("source") if isinstance(card, dict) else None
        if (card.get("role") == "review" and card.get("permission") == "read"
                and isinstance(source, dict) and source.get("kind") == "remote-pr"):
            skip |= set(s["artifacts"])
    for path, sha in s["artifacts"].items():
        if path in skip:
            continue
        require(fingerprint(path) == sha, "artifact_fingerprint_mismatch")
    if op == "claim":
        require(q["stopped"] is True and q["reconciled"] is True and q["new"] != s["owner"],
                "invalid_field:claim")
        require(not _inflight(s) or _is_stale_run(s), "inflight_attempt")
        s["owner"] = _owner_label(q["new"])
        s["epoch"] += 1
        s["workspace"] = workspace()
        if session:
            s["ownerSession"] = session
    elif op == "checkpoint":
        s.update(next=line(q["next"]), blocker=line(q["blocker"]) if q.get("blocker") else "")
        if "decision" in q and q["decision"] not in s["decisions"]:
            s["decisions"].append(line(q["decision"]))
        require(isinstance(q.get("files", []), list), "invalid_field:files")
        require(isinstance(q.get("untrackFiles", []), list)
                and all(isinstance(p, str) for p in q.get("untrackFiles", [])),
                "invalid_field:untrackFiles")
        for path in q.get("untrackFiles", []):
            s["artifacts"].pop(path, None)
        for path in q.get("files", []):
            s["artifacts"][path] = fingerprint(path)
    elif op in ("close", "archive"):
        status = "closed" if op == "close" else "archived"
        if _is_stale_run(s):
            s["staleClosed"] = True
        s["status"] = status
        s[status] = True
    else:
        from conflux_events import event
        if op == "dispatch":
            _select_once(s, q, runs, perf, root)
            op = "intent"
        elif op == "intent":
            require("plan" not in q, "invalid_field:plan")
            require(not any(a.get("plan") for a in s["nodes"][q["node"]]["attempts"]),
                    "duplicate_attempt")
        event(op, s, q, runs)


def fingerprint(path, spec=False):
    p = Path(path)
    code = "spec_fingerprint_mismatch" if spec else (
        "artifact_fingerprint_mismatch:" + hashlib.sha256(str(path).encode()).hexdigest()[:12])
    try:
        resolved = p.resolve(strict=True)
        ok = (p.is_absolute() and ".." not in p.parts and resolved.is_file()
              and (spec or resolved == p))
    except (OSError, RuntimeError):
        ok = False
    require(ok, code)
    return hashlib.sha256(resolved.read_bytes()).hexdigest()


def save(root, path, data):
    atomic(root, path, json.dumps(dict(data=data, sha=digest(data)), allow_nan=False).encode())


def atomic(root, path, content):
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def execute(op, q):
    root = Path.home() / ".local/state/conflux/v2"
    require(all(not part.is_symlink() for part in (root, *root.parents)), "unsafe_state_path")
    if op == "freeze":
        q = dict(q)
        session = _session_id()
        q.setdefault("owner", _session_owner(session) if session else None)
        require(q["owner"] is not None, "missing_field:owner")
        s = initial(q)
        _, policy_pools = _auto_qualifications(s, _load_local_policy())
        if policy_pools is not None:
            names = [k for k in s["budget"] if k != "stages"] + ([s["coordPool"]] if s.get("coordPool") else [])
            for pool in dict.fromkeys(names):
                w = f"unconfigured_pool:{pool}"
                if pool not in policy_pools and w not in s["warnings"]:
                    s["warnings"].append(w)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "runs.json"
    lock = root / "lock"
    require(root.resolve(strict=True) == root and not path.is_symlink() and not lock.is_symlink(),
            "unsafe_state_path")
    require(op == "freeze" or lock.exists(), "unsafe_state_path")
    from conflux_perf import perf_lock
    with exclusive_lock(lock) as guard, perf_lock(root):
        require(path.exists() or guard.seek(0, 2) == 0, "runs_corrupted")
        runs = {}
        if path.exists():
            try:
                envelope = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
                runs = envelope["data"]
                require(isinstance(runs, dict) and envelope["sha"] == digest(runs), "runs_corrupted")
            except Reason:
                raise
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, UnicodeDecodeError):
                raise Reason("runs_corrupted")
        scope = identity(q)
        matches = [s for s in runs.values() if s["scope"] == scope and
                   ("run" not in q or s["run"] == q["run"])]
        perf = None
        perf_dirty = False
        if op == "freeze":
            require(not matches, "already_frozen")
            s = initial(q)
            _, policy_pools = _auto_qualifications(s, _load_local_policy())
            if policy_pools is not None:
                names = [k for k in s["budget"] if k != "stages"] + ([s["coordPool"]] if s.get("coordPool") else [])
                for pool in dict.fromkeys(names):
                    w = f"unconfigured_pool:{pool}"
                    if pool not in policy_pools and w not in s["warnings"]:
                        s["warnings"].append(w)
            if session:
                s["ownerSession"] = session
            family = [x for x in runs.values() if x["scope"] == scope]
            if "parentRun" in q or any(x.get("protocol") == "2.3" for x in family):
                require(s.get("protocol") == "2.3", "invalid_field:protocol")
                parents = [x for x in family if x["run"] == q.get("parentRun")]
                require(len(parents) == 1, "missing_field:parentRun")
                parent, = parents
                require(parent.get("protocol") == "2.3", "invalid_field:parentRun")
                require(not parent.get("successor"), "has_successor")
                parent_bound = parent.get("ownerSession") or None
                require(parent_bound is None
                        or (session is not None and session == parent_bound),
                        "stale_owner_or_version")
                require(parent["owner"] == s["owner"] and parent["version"] == q.get("parentVersion"),
                        "stale_owner_or_version")
                # Successor budgets are never silently rebaselined: the
                # child must budget exactly like the parent (see schema
                # hint); a mismatch names the offending field.
                require(parent["budget"] == s["budget"], "invalid_field:budget")
                require(parent.get("stageBudgets") == s.get("stageBudgets"), "invalid_field:stageBudgets")
                require(parent.get("coordPool") == s.get("coordPool"), "invalid_field:coordPool")
                require(set(parent["nodes"]) <= set(s["nodes"]), "invalid_field:nodes")
                for name, old in parent["nodes"].items():
                    require(_is_stale_run(parent) or not any(a.get("result") in ("unknown", "launching", "running") or
                            (a["result"] == "done" and "actual" not in a
                             and a.get("receiptSource") != "orca-worker-show")
                            for a in old["attempts"]), "inflight_attempt")
                    if old["attempts"] or old["feedback"] or old["acceptance"] != "pending":
                        require(old["card"] == s["nodes"][name]["card"], "invalid_field:nodes.card")
                        s["nodes"][name] = old
                parent["successor"] = s["run"]
                parent["version"] += 1
                s["parentRun"] = parent["run"]
            s["hash"] = digest(s["contract"])
            runs[digest(scope + [s["run"]])] = s
        else:
            require("run" in q or op == "status", "missing_field:run")
            if op == "status" and len(matches) != 1:
                return [dict(title=r["title"], run=r["run"][:12], updated=r["updated"],
                             stage=r["next"]) for r in matches]
            require(len(matches) == 1, "missing_field:run")
            s, = matches
            require(s["hash"] == digest(s["contract"]), "runs_corrupted")
            if op == "_next_sync":
                require(_sync_write_allowed(s), "stale_owner_or_version")
                from conflux_events import pull_sync
                try:
                    changed = pull_sync(s, q, ctx_only=True)
                except Exception:
                    changed = []
                if changed:
                    s["version"] += 1
                    s["updated"] = int(time.time())
                    save(root, path, runs)
                return dict(synced=list(changed), version=s["version"])
            if op in ("status", "progress", "handoff"):
                from conflux_events import view
                explicit_sync = q.get("sync") is True
                wants_sync = explicit_sync or (op == "progress" and q.get("sync") is not False)
                if wants_sync and _sync_write_allowed(s):
                    from conflux_events import pull_sync
                    try:
                        changed = pull_sync(s, q, ctx_only=not explicit_sync)
                    except Exception:
                        changed = []
                    if changed:
                        s["version"] += 1
                        s["updated"] = int(time.time())
                        save(root, path, runs)
                return view(op, s, q, runs)
            require(not s.get("successor"), "has_successor")
            if op in ("accept", "checkpoint") and q.get("sync") is True:
                if _sync_write_allowed(s):
                    from conflux_events import pull_sync
                    try:
                        changed = pull_sync(s, q)
                    except Exception:
                        changed = []
                    if changed:
                        s["version"] += 1
                        s["updated"] = int(time.time())
                        if "version" in q:
                            q["version"] = s["version"]
                        save(root, path, runs)
            from conflux_perf import load_perf, record_dispatch, record_outcome, save_perf
            if op in ("dispatch", "receipt", "accept"):
                perf = load_perf(root)
            before = digest(s)
            mutate(op, s, q, runs, perf=perf, root=root)
            if op == "dispatch":
                for nd in s["nodes"].values():
                    for at in nd["attempts"]:
                        if at.get("attempt") == q.get("attempt"):
                            at["result"] = "launching"
            if before == digest(s):
                return dict(version=s["version"], epoch=s["epoch"])
            if perf is not None and op in ("receipt", "accept"):
                node = s["nodes"][q["node"]]
                if node["attempts"]:
                    perf_dirty = record_outcome(perf, node["attempts"][-1], node["card"], q,
                                                is_accept=(op == "accept"))
        s["version"] += 1
        s["updated"] = int(time.time())
        if op == "dispatch" and perf is not None and q["plan"].get("trial"):
            record_dispatch(perf, True, q["reserve"], dict(q["plan"]["route"], model=q["plan"]["requested"]["resolvedModel"]))
            save_perf(root, perf)
        save(root, path, runs)
        if perf_dirty and perf is not None:
            save_perf(root, perf)
        if guard.seek(0, 2) == 0:
            guard.write(b"initialized")
        result = dict(version=s["version"], epoch=s["epoch"], hash=s["hash"])
        if op == "freeze" and "warnings" in s:
            result["warnings"] = list(s["warnings"])
        if op == "dispatch":
            launch_ctx = dict(node=q["node"], attempt=q["attempt"], reserve=q["reserve"],
                              plan=q["plan"], trial=bool(q["plan"].get("trial")))
        else:
            return result
    # Phase 2 runs with no V2 lock held; the attempt above is already persisted
    # as "launching", so a crash here stays visible and recoverable.
    launch_exc = None
    launch_diag = "launch_failed"
    try:
        from conflux_routing import launch
        q["dispatch"] = launch(q)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        launch_exc = exc
        launch_diag = reason(exc)
        if launch_diag in ("invalid_state", "invalid_json"):
            launch_diag = "launch_" + type(exc).__name__.lower()
        print(f"Dispatch unresolved ({launch_diag}). Check status and reconcile Orca before retry.", file=sys.stderr)
    launch_code = launch_diag if launch_diag.startswith("launch_failed") else f"launch_failed:{launch_diag}"
    # Phase 3: short locked re-entry, locating the in-flight attempt by ID.
    with exclusive_lock(lock) as guard2, perf_lock(root):
        try:
            envelope = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
            runs = envelope["data"]
            require(isinstance(runs, dict) and envelope["sha"] == digest(runs), "runs_corrupted")
        except Reason:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, UnicodeDecodeError):
            raise Reason("runs_corrupted")
        targets = [r for r in runs.values() if r["scope"] == scope and r["run"] == q["run"]]
        require(len(targets) == 1, "missing_field:run")
        target, = targets
        aid = launch_ctx["attempt"]
        node = target["nodes"][launch_ctx["node"]]
        found = [x for x in node["attempts"] if x["attempt"] == aid]
        require(len(found) == 1 and found[0]["result"] in ("launching", "unknown"), "launch_attempt_lost")
        a = found[0]
        a["result"] = "unknown"
        if launch_exc is None:
            require(all(old.get("dispatch") != q["dispatch"]
                        for old in (x for r in runs.values() for n in r["nodes"].values() for x in n["attempts"])
                        if old is not a), "launch_failed")
            a["dispatch"] = label(q["dispatch"])
            if isinstance(q.get("observed"), dict):
                a["observed"] = dict(q["observed"])
            target["version"] += 1
            target["updated"] = int(time.time())
            save(root, path, runs)
            if guard2.seek(0, 2) == 0:
                guard2.write(b"initialized")
            from conflux_perf import load_perf, record_dispatch, save_perf
            if not launch_ctx["trial"]:
                perf_now = load_perf(root)
                record_dispatch(perf_now, False, launch_ctx["reserve"])
                save_perf(root, perf_now)
            result["selection"] = launch_ctx["plan"].get("selection")
            result.update(version=target["version"], dispatch=q["dispatch"], attempt=aid,
                          agent=launch_ctx["plan"]["route"]["agent"], model=launch_ctx["plan"]["route"]["model"],
                          effort=launch_ctx["plan"].get("effort"), environment=launch_ctx["plan"].get("environment", "local"),
                          trial=launch_ctx["trial"], reason=launch_ctx["plan"].get("reason", ""),
                          costs=launch_ctx["plan"].get("costs"), credibility=launch_ctx["plan"].get("credibility"))
            return result
        a["launchFailed"] = True
        a["launchError"] = launch_code
        # Keep the cold-start trial pre-record (anti-retry cap) but release the
        # run budget hold so a failed launch cannot strand the pool reserve.
        a["reserve"] = 0
        save(root, path, runs)
        if guard2.seek(0, 2) == 0:
            guard2.write(b"initialized")
    raise Reason(launch_code) from launch_exc


def pull_sync(s, environment=None, timeout=15, runner=None, **kw):
    """Lazy re-export of the Orca pull-sync derivation (see conflux_events)."""
    from conflux_events import pull_sync as _pull_sync

    return _pull_sync(s, environment, timeout=timeout, runner=runner, **kw)


sync_from_orca = pull_sync
derive_receipts = pull_sync
sync_receipts = pull_sync
pull_receipts = pull_sync
sync_run = pull_sync


def ready_nodes(s):
    """Dispatchable nodes in freeze order: pending, deps met, nothing in flight.

    A node with attempt history is not auto-dispatched except when its latest
    attempt is a failed terminal result (non-operate, re-dispatched): done
    attempts await accept, absent/returned attempts need the explicit
    takeover/rework ceremonies of the managed dispatch path.
    """
    ready = []
    nodes = s.get("nodes") or {}
    for name, node in nodes.items():
        if not isinstance(node, dict) or node.get("acceptance") != "pending":
            continue
        card = node.get("card") or {}
        deps_ok = True
        for dep in card.get("deps", []) or []:
            dep_node = nodes.get(dep)
            if not isinstance(dep_node, dict):
                deps_ok = False
                break
            if card.get("unlock", "accept") == "receipt":
                attempts = dep_node.get("attempts") or []
                latest = attempts[-1] if attempts else None
                if not (isinstance(latest, dict) and latest.get("result") == "done"
                        and not latest.get("invalidated")
                        and dep_node.get("acceptance") not in ("returned", "void")):
                    deps_ok = False
                    break
            elif dep_node.get("acceptance") not in ("passed", "waived"):
                deps_ok = False
                break
        if not deps_ok:
            continue
        attempts = node.get("attempts") or []
        if any(isinstance(a, dict) and a.get("result") in ("launching", "unknown", "running")
               for a in attempts):
            continue
        latest = attempts[-1] if attempts else None
        if attempts and not (isinstance(latest, dict) and latest.get("result") in FAILED_RESULTS
                             and card.get("role") != "operate"):
            continue
        ready.append(name)
    return ready


def host_diagnostics(ledger=None):
    base = Path.home() / ".local/state/conflux"
    def probe(path):
        directory = path.absolute().parent
        existing = directory
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        writable = existing.is_dir() and os.access(existing, os.W_OK | os.X_OK)
        if path.exists() or path.is_symlink():
            writable = writable and path.is_file() and os.access(path, os.W_OK)
        return dict(directory=str(directory), writable=writable,
                    hint=None if writable else f"仅授权此目录写入并检查文件权限 {directory}")
    return dict(state_writability=dict(
        ledger=probe(ledger or Path(os.getenv("CONFLUX_LEDGER") or base / "ledger.jsonl")),
        friction=probe(Path(os.getenv("CONFLUX_FRICTION_FILE") or base / "friction.md"))),
        orca_permissions=dict(agent="antigravity", mode="structured", inherits_parent=True,
                              warning="继承父会话权限，不能仅凭 agent 名推断只读或全权限"))


def _utf8_streams():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


_V2_OPS = ("replay", "catalog", "preflight", "merge-prefs", "perf", "schema",
           "freeze", "status", "progress", "handoff", "claim", "checkpoint",
           "intent", "dispatch", "receipt", "settle", "feedback", "accept",
           "close", "archive", "next", "quick")

_HINT_NODES = ("expected=nodes:{id:card},inputs:single_line_string_or_nonempty_single_line_string_list,"
               "deps:[prior_node_ids],unlock:accept|receipt,"
               "source:{kind:remote-pr|local,url:single_line,headSha:optional_40hex} "
               "goal/output/evidence/risk/permission/domain/difficulty:single_line_string")
_HINT_QUALIFICATIONS = ("expected=route[agent,profile,model],ability[role,domain,difficulty],"
                        "tools[],permissions[],risks[],allowed/available/local(bool),"
                        "pool/channel(label),cost/seconds/quality(number),"
                        "independent(bool),effort/environment(label),mode(chat|terminal)")
_HINT_BUDGET = ("expected=budget:{pool:number},stages:{stage:number|{pool:number}},"
                "coordPool:a_budget_pool_key,actual/coordActual/execActual:number")
_HINT_DISPATCH = "action=stop_dispatch retry=after_eligibility_change"
_HINT_MISSING_FIELD = "action=fill_required_field see=conflux_v2_schema"
_HINT_MISSING_INPUT = "action=pass --input <file> or pipe JSON via stdin (use --input - to force stdin)"
_FIELD_HINTS = {
    "contract": "expected=contract:nonempty_string_or_object",
    "userDirective": "expected=userDirective:single_line_string",
    "pools": "expected=pools:{pool:{balance,closing,expires}}",
    "node": "expected=node:a_frozen_node_id",
    "files": "expected=files:[absolute_paths]",
    "untrackFiles": "expected=untrackFiles:[absolute_paths]",
    "externalRef": "expected=externalRef:{url:single_line,headSha:optional_40hex}",
}


def _field_hint(field):
    base = field.split(".", 1)[0]
    if base in _FIELD_HINTS:
        return _FIELD_HINTS[base]
    if base in ("project", "task", "run", "owner"):
        return f"expected={base}:short_label"
    if base in ("title", "next"):
        return f"expected={base}:single_line_string"
    return f"expected={base}:valid_value see=conflux_v2_schema"


# Sanitized remedy lines for high-frequency codes: static text only, never
# echoes field values, paths or tokens from the rejected request.
_FIX_HINTS = {
    "missing_input": ("fix=pass --input <file>, or --input - to read JSON from stdin; "
                      "fields: conflux v2 schema <op>"),
    "stale_owner_or_version": ("fix=read status for the current owner/epoch/version and write only "
                               "from the bound ownerSession; never reuse stale hand-copied values"),
    "already_frozen": ("fix=scope+run already frozen; use conflux v2 next on the existing run, "
                       "or freeze a successor with a new run plus parentRun/parentVersion"),
    "lane_upgrade_required": ("fix=upgrade to the frozen lane: conflux v2 freeze, then conflux v2 next "
                               "(required for multi-write, external-write and cross-session work)"),
    "accept_review_not_approved": ("fix=obtain a sourced independent review APPROVE from a reviewer "
                                   "separate from the implementer, then accept; self-review never passes"),
    "no_eligible_candidate": ("fix=stop dispatching this node and report the rejected= counts; "
                             "retry only after eligibility changes"),
    "directive_unmatched": ("fix=check the --user-directive / userDirective model name against the live "
                            "Orca catalog and policy.json model routes; omit the model name or use an exact catalog id"),
    "dispatch_paused": "fix=stop dispatching this node; retry only after eligibility or pool measurements change",
    "inflight_attempt": ("fix=wait for the in-flight attempt to settle or reconcile its dispatchId "
                         "before launching again; aged runs with no active worker are stale and may close cleanly"),
    "duplicate_attempt": ("fix=attempt id already exists in this run; choose a fresh attempt id and do not "
                          "reuse ids across nodes"),
    "duplicate_dispatch": ("fix=dispatchId is already bound to an attempt; reconcile that attempt instead of "
                           "rebinding the same dispatch"),
    "duplicate_message": ("fix=message/receipt is already recorded; reconcile the existing attempt instead of "
                          "recording it again"),
    "attempt_mismatch": ("fix=attempt id does not match the node's latest attempt; read status and bind/receipt "
                         "the current attempt id"),
    "takeover_required": ("fix=prior attempt is confirmed absent; retry with takeover=true reusing its "
                          "action and target"),
    "takeover_mismatch": ("fix=takeover must reuse the absent attempt's action and target exactly"),
    "target_conflict": ("fix=target is already owned by another attempt; reconcile that attempt first "
                        "(absent takeover reuses action+target, unknown attempts must be reconciled)"),
    "route_mismatch": ("fix=plan route must equal the frozen card route verbatim; re-select instead of "
                       "overriding the frozen route"),
    "currency_mismatch": ("fix=align pool, candidate and actual currencies to one unit; remove mismatched "
                          "hand-written currency fields"),
    "unit_mismatch": ("fix=align pool unit/currency fields to a single unit; mismatched units never dispatch"),
    "insufficient_pool_free": ("fix=collect a fresh pool measurement snapshot or lower the reserve; never "
                               "dispatch against an exhausted or unmeasured pool"),
    "budget_exceeded": ("fix=reserve exceeds the frozen or stage budget remaining; lower the reserve or "
                        "stop and report (budgets are never silently rebaselined)"),
    "attempt_not_done": ("fix=only a done attempt can be accepted/settled; wait for or reconcile its receipt first"),
    "attempt_invalidated": ("fix=attempt was invalidated by feedback/scope change; re-dispatch before accepting"),
    "handoff_not_ready": ("fix=handoff requires all nodes passed/waived with evidence and no pending "
                          "feedback/blocker; finish or waive the remaining nodes first"),
    "rework_not_confirmed": ("fix=re-dispatch of a returned/void node requires explicit reworkConfirmed=true"),
    "rework_required_after_request_changes": ("fix=a REQUEST_CHANGES verdict requires a newer done rework "
                                              "attempt before accept"),
    "has_successor": ("fix=run already has a successor; operate on the successor run, never the parent"),
    "already_closed": ("fix=run is closed/archived; freeze a successor run instead of writing to it"),
    "workspace_mismatch": ("fix=run commands from the frozen run's workspace directory (same path)"),
    "spec_fingerprint_mismatch": ("fix=spec file changed since selection; re-select with the current spec "
                                  "instead of launching a stale plan"),
    "unsafe_state_path": ("fix=state paths must not be symlinks; replace the symlink with a real "
                          "file/directory under the Conflux state root"),
    "missing_expires": ("fix=unmetered pool launch requires a measured expires snapshot; collect pool "
                        "measurements first"),
    "unverified_parent": ("fix=parent Orca metadata could not be verified; do not dispatch from an "
                          "unverified parent session"),
    "placement_mismatch": ("fix=dispatch from the frozen workspace/worktree placement recorded at selection"),
    "invalid_effort": "fix=effort is only valid for a concrete (non-default) model; remove effort for default routes",
    "reviewer_matches_implementer": ("fix=reviewer must be independent of the implementer; use a separate "
                                     "review dispatch/session"),
    "node_not_ready": ("fix=node is not dispatchable yet (deps pending or attempt in flight); check status ready nodes"),
}
_FIX_PREFIX_HINTS = (
    ("missing_measurement:", "fix=collect the pool balance/closing/expires snapshot via the CLI and "
                             "submit it unchanged; measurements are never invented by the caller"),
    ("pool_measurement_override_forbidden:", "fix=remove hand-written pool overrides; balances come only "
                                             "from CLI-collected measurements"),
    ("missing_field:", "fix=fill the missing field named in reason=; field list: conflux v2 schema <op>"),
    ("invalid_field:", "fix=correct the field named in reason= per the expected= hint above or "
                       "conflux v2 schema <op>; do not guess values"),
    ("target_conflict", "fix=target is already owned by another attempt; reconcile that attempt first "
                        "(absent takeover reuses action+target, unknown attempts must be reconciled)"),
    ("artifact_fingerprint_mismatch", "fix=tracked artifact changed on disk; re-checkpoint its current "
                                       "fingerprint before writing"),
    ("node_not_ready:", "fix=node is not dispatchable yet (deps pending or attempt in flight); check status ready nodes"),
)


def _fix_hint(code):
    if code in _FIX_HINTS:
        return _FIX_HINTS[code]
    for prefix, hint in _FIX_PREFIX_HINTS:
        if code.startswith(prefix):
            return hint
    return None


_IDENTITY_FIELDS = ["project", "task"]
_RUN_FIELDS = ["project", "task", "run"]
_WRITE_FIELDS = ["project", "task", "run"]
_OPTIONAL_FIELDS = ["owner", "epoch", "version"]
_CARD_EXAMPLE = dict(goal="goal", inputs="input", output="output", evidence="evidence", risk="low",
                     permission="read", deps=[], role="make", domain="code", difficulty="M")
_V2_SCHEMAS = {
    "freeze": dict(
        description="freeze a new protocol 2.3 run (confirmed=true required)",
        required=_RUN_FIELDS + ["owner", "confirmed", "contract", "title", "next", "budget", "nodes", "decisions"],
        optional=["protocol", "stageBudgets", "coordPool", "qualifications", "parentRun", "parentVersion"],
        hint=";".join((_HINT_NODES, _HINT_QUALIFICATIONS, _HINT_BUDGET,
                       "parentRun:successor_requires_parentVersion_and_exact_budget/stageBudgets/coordPool_match")),
        example=dict(project="p", task="t", run="r", owner="coord", confirmed=True, contract="contract-text",
                     title="demo", next="make", decisions=[], budget={"main": 100}, coordPool="main",
                     nodes={"a": dict(_CARD_EXAMPLE)},
                     qualifications=[dict(route=["codex", "default", "example"], pool="main", channel="local",
                                          allowed=True, available=True, local=True,
                                          ability=["make", "code", "M"], tools=[], permissions=["read"],
                                          risks=["low"], cost=1, seconds=5, quality=1)])),
    "dispatch": dict(
        description="select an eligible candidate and launch once (managed 2.3 routing); use verified[].route verbatim for candidate.route",
        required=_WRITE_FIELDS + ["node", "action", "target", "spec", "authorized"],
        optional=_OPTIONAL_FIELDS + ["pools", "coordPool", "userDirective", "difficulty", "difficultyReason", "paid"],
        paidFields=["authorized", "run", "node", "owner", "epoch", "version", "route", "channel", "purpose", "currency", "cap"],
        hint=_HINT_DISPATCH,
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                     action="make", target="out", spec="/absolute/spec.txt", authorized=True,
                     pools={"main": dict(balance=90, closing=0, expires=4000000000, unmetered=False)})),
    "receipt": dict(
        description="record an attempt outcome (done, failed or confirmed absent)",
        required=_WRITE_FIELDS + ["node", "attempt", "message", "dispatch", "result", "evidence", "stopped"],
        optional=_OPTIONAL_FIELDS + ["actual", "coordActual", "execActual", "executor", "retry", "verdict"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                     attempt="a1", message="done", dispatch="live1", result="done",
                     evidence="checked", stopped=True, actual=1)),
    "accept": dict(
        description="accept (passed ceremony or waived) or return a node",
        required=_WRITE_FIELDS + ["node", "state"],
        optional=_OPTIONAL_FIELDS + ["reviewNode", "screen", "review", "independent", "reviewerOwner", "reviewSession", "reviewDispatch",
                                     "evidence", "waiveReason", "userConfirmed", "fullVerified", "executor", "externalRef"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                     state="passed", screen=True, review="APPROVE", independent=True, evidence="checked")),
    "checkpoint": dict(
        description="advance next/blocker, append a decision, (un)track artifact files",
        required=_WRITE_FIELDS + ["next"],
        optional=_OPTIONAL_FIELDS + ["blocker", "decision", "files", "untrackFiles"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                     next="review", blocker="", files=[])),
    "status": dict(
        description="read run state (run optional: lists matching runs)",
        required=list(_IDENTITY_FIELDS),
        optional=["run", "private", "sync", "environment"],
        example=dict(project="p", task="t", run="r")),
    "preflight": dict(
        description="read-only host/policy/catalog diagnostics plus dispatch pool template for a frozen run",
        required=[],
        optional=_RUN_FIELDS + ["environment", "agents", "refresh", "ttl"],
        example=dict(project="p", task="t", run="r")),
    "close": dict(
        description="close a run (force=true required while attempts are in flight)",
        required=list(_WRITE_FIELDS),
        optional=_OPTIONAL_FIELDS + ["force"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, force=True)),
    "archive": dict(
        description="archive a run (force=true required while attempts are in flight)",
        required=list(_WRITE_FIELDS),
        optional=_OPTIONAL_FIELDS + ["force"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, force=True)),
    "progress": dict(description="read-only progress table", required=_RUN_FIELDS, optional=["sync", "environment"],
                     example=dict(project="p", task="t", run="r")),
    "next": dict(description="sync in-flight ctx_ receipts, then auto-dispatch ready DAG nodes (zero-JSON CLI supported)",
                 required=_RUN_FIELDS,
                 optional=["node", "spec", "specStdin", "userDirective", "dryRun"],
                 hint="cli=conflux v2 next --project P --task T --run R [--node ID] [--spec-file PATH|--spec-stdin] [--dry-run]",
                 example=dict(project="p", task="t", run="r", node="a", dryRun=True)),
    "quick": dict(description="L1 single-write lane: freeze make+independent review and dispatch make (zero-JSON CLI supported)",
                  required=["project", "task", "goal", "accept", "confirmed"],
                  optional=["run", "spec", "specStdin", "userDirective", "dryRun", "budget", "qualifications"],
                  hint="cli=conflux v2 quick --project P --task T --goal G --accept CMD --confirmed [--run R] [--spec-file PATH|--spec-stdin] [--dry-run]; external-write/multi/resume -> lane_upgrade_required",
                  example=dict(project="p", task="t", run="r", goal="fix bug", accept="pytest -q", confirmed=True)),
    "handoff": dict(description="read-only handoff view", required=_RUN_FIELDS, optional=["node"],
                    example=dict(project="p", task="t", run="r")),
    "claim": dict(description="claim ownership of a stopped run", required=_WRITE_FIELDS + ["stopped", "reconciled", "new"],
                  optional=_OPTIONAL_FIELDS, example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                                                           stopped=True, reconciled=True, new="other")),
    "intent": dict(description="record a non-Orca intent attempt",
                   required=_WRITE_FIELDS + ["node", "action", "attempt", "target", "pool", "reserve", "balance", "closing", "expires", "authorized"],
                   optional=_OPTIONAL_FIELDS + ["takeover", "reworkConfirmed", "untrackFiles"],
                   example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                                action="make", attempt="a1", target="out", pool="main", reserve=1,
                                balance=10, closing=0, expires=4000000000, authorized=True)),
    "settle": dict(description="settle an attempt bill",
                   required=_WRITE_FIELDS + ["node", "attempt", "bill"],
                   optional=_OPTIONAL_FIELDS + ["actual", "coordActual", "execActual"],
                   example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                                node="a", attempt="a1", bill="b1", actual=1)),
    "feedback": dict(description="record node feedback",
                     required=_WRITE_FIELDS + ["node"],
                     optional=_OPTIONAL_FIELDS + ["draft", "reason", "impact", "state"],
                     example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a")),
    "replay": dict(description="offline replay eligibility check", required=[], optional=["role", "domain", "difficulty"],
                   example={}),
    "catalog": dict(description="discover and intersect the agent catalog",
                    required=[], optional=["environment", "agents", "refresh", "ttl", "orcaBin"], example={}),
    "merge-prefs": dict(description="merge preference documents", required=["base", "override"], optional=[],
                        example=dict(base={"version": 1, "rules": []}, override={"version": 1, "rules": []})),
    "perf": dict(description="read perf store or clear a suspension", required=[], optional=["action", "confirmed", "key"],
                 example={}),
    "schema": dict(description="print field schema for an op without reading stdin or writing state",
                   required=[], optional=["target"], example={}),
}


def _schema_payload(target):
    if target is None:
        ops = {}
        for name, entry in _V2_SCHEMAS.items():
            item = dict(description=entry["description"], required=entry["required"], optional=entry["optional"])
            if "hint" in entry:
                item["hint"] = entry["hint"]
            ops[name] = item
        return {"ops": ops}
    entry = _V2_SCHEMAS[target]
    payload = {"op": target, "required": entry["required"], "optional": entry["optional"], "example": entry["example"]}
    if "hint" in entry:
        payload["hint"] = entry["hint"]
    return payload


def _stdin_timeout_seconds():
    raw = os.getenv("CONFLUX_V2_STDIN_TIMEOUT")
    if raw is None:
        return 5.0
    try:
        value = float(raw)
    except ValueError:
        return 5.0
    return value if value >= 0 else 5.0


def _stdin_ready(fd, timeout):
    """Wait until stdin fd is readable without consuming data.

    Windows select() only accepts sockets, so pipe readiness uses
    PeekNamedPipe polling to keep the timeout semantics on subprocess pipes.
    """
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            from ctypes import wintypes
            handle = msvcrt.get_osfhandle(fd)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            peek = kernel32.PeekNamedPipe
            peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                             ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                             ctypes.c_void_p]
            peek.restype = wintypes.BOOL
        except Exception:
            return True
        deadline = time.monotonic() + timeout
        while True:
            available = wintypes.DWORD(0)
            if not peek(handle, None, 0, None, ctypes.byref(available), None):
                # EOF (broken pipe) or a non-pipe handle: let stdin.read() decide.
                return True
            if available.value:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))
    import select
    ready, _, _ = select.select([fd], [], [], timeout)
    return bool(ready)


def _read_v2_input(input_path):
    if input_path is not None:
        return sys.stdin.read() if str(input_path) == "-" else input_path.read_bytes()
    stdin = sys.stdin
    isatty = getattr(stdin, "isatty", None)
    try:
        tty = bool(isatty()) if callable(isatty) else False
    except Exception:
        tty = False
    require(not tty, "missing_input")
    timeout = _stdin_timeout_seconds()
    if timeout == 0:
        return stdin.read()
    try:
        fd = stdin.fileno()
    except Exception:
        return stdin.read()
    try:
        ready = _stdin_ready(fd, timeout)
    except Exception:
        return stdin.read()
    require(ready, "missing_input")
    return stdin.read()


# Zero-required read-only ops whose handlers fully default on {} (catalog /
# preflight / perf). replay is excluded: its handler requires smoke/pairs
# despite required=[] in the schema table, so replay stays fail-closed.
_ZERO_ARG_OPS = frozenset(("catalog", "preflight", "perf"))


def _parse_v2_input(op, input_path):
    if op in _ZERO_ARG_OPS and input_path is None:
        stdin = sys.stdin
        isatty = getattr(stdin, "isatty", None)
        try:
            tty = bool(isatty()) if callable(isatty) else False
        except Exception:
            tty = False
        if tty:
            return {}
        try:
            raw = _read_v2_input(None)
        except Reason as exc:
            if exc.code == "missing_input":
                return {}
            raise
        if not raw or not raw.strip():
            return {}
    else:
        raw = _read_v2_input(input_path)
    try:
        q = json.loads(raw, object_pairs_hook=unique_fields)
    except ValueError as exc:
        raise Reason("invalid_json") from exc
    require(isinstance(q, dict), "invalid_json")
    return q


def _runs_snapshot():
    path = Path.home() / ".local/state/conflux/v2/runs.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        envelope = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        runs = envelope["data"]
        require(isinstance(runs, dict) and envelope["sha"] == digest(runs), "runs_corrupted")
        return runs
    except Exception:
        return {}


def _run_for_preflight(q):
    if not isinstance(q, dict) or "project" not in q or "task" not in q:
        return None
    scope = identity(q)
    matches = [s for s in _runs_snapshot().values()
               if isinstance(s, dict) and s.get("scope") == scope
               and ("run" not in q or s.get("run") == q["run"])]
    return matches[0] if len(matches) == 1 else None


def _preflight_template(state):
    budget = state.get("budget") if isinstance(state, dict) else None
    pools = {}
    if isinstance(budget, dict):
        for pool in budget:
            if pool != "stages":
                pools[pool] = {"balance": None, "closing": 0, "expires": None, "unmetered": False}
    required = [f"pools.{pool}.{field}" for pool in pools for field in ("balance", "expires")]
    coord_pool = state.get("coordPool") if isinstance(state, dict) else None
    return {"pools": pools, "coordPool": coord_pool, "measurementRequired": list(required)}, coord_pool, required


def _next_cli_mode(args):
    return any((args.project, args.task, args.run,
                args.node, args.spec_file, args.user_directive,
                args.spec_stdin, args.dry_run))


def _read_stdin_spec(args):
    # The JSON payload must come from --input <file>: stdin carries one payload only.
    require(args.input is not None and str(args.input) != "-", "invalid_field:spec")
    data = sys.stdin.buffer.read(4097)
    require(len(data) <= 4096, "invalid_field:spec")
    return data


def _next_request(args):
    """Assemble a `v2 next` request from --input file and/or zero-JSON CLI flags.

    Explicit CLI flags override same-named JSON fields; stdin is read at most once
    (--input - conflicts with --spec-stdin).
    """
    q = {}
    if args.input is not None:
        if str(args.input) == "-":
            require(not args.spec_stdin, "invalid_field:spec")
            raw = _read_v2_input(args.input)
        else:
            raw = args.input.read_bytes()
        try:
            q = json.loads(raw, object_pairs_hook=unique_fields)
        except ValueError as exc:
            raise Reason("invalid_json") from exc
        require(isinstance(q, dict), "invalid_json")
    for key, value in (("project", args.project), ("task", args.task), ("run", args.run),
                       ("node", args.node), ("userDirective", args.user_directive)):
        if value is not None:
            q[key] = value
    if args.dry_run:
        q["dryRun"] = True
    if args.spec_file is not None:
        q["spec"] = str(args.spec_file)
    spec_bytes = None
    if args.spec_stdin or q.get("specStdin"):
        require(args.input is None or str(args.input) != "-", "invalid_field:spec")
        spec_bytes = _read_stdin_spec(args) if args.input is not None else sys.stdin.buffer.read(4097)
        if len(spec_bytes) > 4096:
            raise Reason("invalid_field:spec")
        q["specStdin"] = True
    return q, spec_bytes


class _V2ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        if "argument op:" in message and "invalid choice" in message:
            print("reason=unknown_op", file=sys.stderr)
        super().error(message)


def main_v2(argv):
    _utf8_streams()
    parser = _V2ArgumentParser(prog="conflux v2")
    parser.add_argument("op", choices=_V2_OPS)
    parser.add_argument("target", nargs="?", default=None, choices=tuple(_V2_SCHEMAS),
                        help="target op (schema only)")
    parser.add_argument("--input", "-f", type=Path)
    parser.add_argument("--expect-version", type=int)
    parser.add_argument("--sync", action="store_true",
                        help="pull worker receipts from Orca before progress/status")
    for _field in ("--project", "--task", "--run", "--node", "--user-directive"):
        parser.add_argument(_field)
    parser.add_argument("--spec-file", type=Path)
    parser.add_argument("--spec-stdin", action="store_true",
                        help="read spec body from stdin (<=4096 bytes; never passed via argv)")
    parser.add_argument("--dry-run", action="store_true", help="next: report ready nodes without dispatching")
    parser.add_argument("--goal")
    parser.add_argument("--accept")
    parser.add_argument("--confirmed", action="store_true", help="quick: explicit user confirmation")
    parser.add_argument("--external-write", action="store_true", help="quick: always lane_upgrade_required")
    parser.add_argument("--operate", action="store_true", help="quick: always lane_upgrade_required")
    parser.add_argument("--multi", action="store_true", help="quick: always lane_upgrade_required")
    parser.add_argument("--resume", action="store_true", help="quick: always lane_upgrade_required")
    parser.add_argument("--nodes", type=int, help="quick: node count (>1 always lane_upgrade_required)")
    args = parser.parse_args(argv)
    op = args.op
    if op == "schema":
        print(json.dumps(_schema_payload(args.target), ensure_ascii=True))
        return 0
    if args.target is not None:
        parser.error("reason=unexpected_argument:target")
    try:
        if op == "quick":
            from conflux_quick import run_quick
            result, rc = run_quick(args)
            print(json.dumps(result, ensure_ascii=True))
            return rc
        if op == "next" and _next_cli_mode(args):
            q, spec_bytes = _next_request(args)
            from conflux_next import run_next
            result, rc = run_next(q, spec_bytes)
            print(json.dumps(result, ensure_ascii=True))
            return rc
        q = _parse_v2_input(op, args.input)
        if args.expect_version is not None:
            if "version" in q:
                require(q["version"] == args.expect_version, "invalid_field:version")
            else:
                q["version"] = args.expect_version
        if args.sync:
            q["sync"] = True
        try:
            digest(q)
        except (TypeError, ValueError):
            raise Reason("invalid_json")
        if op == "replay":
            from conflux_routing import replay
            result = replay(q)
        elif op == "catalog":
            from conflux_catalog import discover_catalog, intersect_policy
            policy = load_routes(Path(os.getenv("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json"))
            env = label(q.get("environment", "local"))
            agents = q.get("agents") or list(dict.fromkeys(r["agent"] for r in policy.values()))
            cat = discover_catalog(agents, environment=env, refresh=bool(q.get("refresh", False)),
                                   ttl=q.get("ttl"), orca_bin=q.get("orcaBin", "orca"))
            result = intersect_policy(policy, cat, environment=env)
        elif op == "preflight":
            from conflux_adapter import load_preferences
            from conflux_catalog import discover_catalog, intersect_policy
            policy = load_routes(Path(os.getenv("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json"))
            env = label(q.get("environment", "local"))
            agents = q.get("agents") or list(dict.fromkeys(r["agent"] for r in policy.values()))
            cat = discover_catalog(agents, environment=env, refresh=bool(q.get("refresh", False)),
                                   ttl=q.get("ttl"), orca_bin=q.get("orcaBin", "orca"))
            prefs = load_preferences(q)
            template, coord_pool, measurement = _preflight_template(_run_for_preflight(q))
            result = dict(
                **host_diagnostics(), policy_routes=list(policy.values()),
                catalog=intersect_policy(policy, cat, environment=env),
                preferences_rules=len(prefs["rules"]) if prefs else 0,
                coordPool=coord_pool, dispatchPoolsTemplate=template, measurementRequired=measurement,
            )
        elif op == "merge-prefs":
            from conflux_adapter import merge_preferences
            result = merge_preferences(q["base"], q["override"])
        elif op == "perf":
            from conflux_perf import load_perf, save_perf
            root = Path.home() / ".local/state/conflux/v2"
            if q.get("action") == "clear_suspension":
                require(q.get("confirmed") is True, "missing_field:confirmed")
                require(isinstance(q.get("key"), str), "invalid_field:key")
                lock = root / "lock"
                require(lock.exists(), "unsafe_state_path")
                from conflux_perf import perf_lock
                with exclusive_lock(lock), perf_lock(root):
                    perf = load_perf(root)
                    cell = perf["cells"].get(q["key"])
                    require(isinstance(cell, dict) and cell.get("state") == "suspended",
                            "invalid_field:key")
                    cell["state"] = "reverify"
                    cell["majorErrors"] = 0
                    save_perf(root, perf)
                    result = dict(cleared=True, key=q["key"], state="reverify")
            else:
                result = load_perf(root)
        elif op == "receipt" and "retry" in q:
            require(q.get("result") == "absent", "invalid_field:result")
            require(isinstance(q.get("retry"), dict), "invalid_field:retry")
            result = execute(op, q)
            request = dict(q["retry"])
            for key in ("project", "task", "run", "owner", "epoch", "node"):
                request[key] = q[key]
            request["version"] = result["version"]
            result = execute("dispatch", request)
        elif op == "next":
            from conflux_next import run_next
            spec_bytes = _read_stdin_spec(args) if q.get("specStdin") else None
            result, rc = run_next(q, spec_bytes)
            print(json.dumps(result, ensure_ascii=True))
            return rc
        else:
            result = execute(op, q)
        print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=True))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError) as error:
        code = reason(error)
        if code.startswith("invalid_field:nodes"):
            print(_HINT_NODES, file=sys.stderr)
        elif code.startswith("invalid_field:qualifications"):
            print(_HINT_QUALIFICATIONS, file=sys.stderr)
        elif code in ("no_eligible_candidate", "dispatch_paused"):
            print(_HINT_DISPATCH, file=sys.stderr)
        elif code in ("invalid_field:budget", "invalid_field:actual", "invalid_field:coordActual",
                      "invalid_field:execActual", "invalid_field:coordPool"):
            print(_HINT_BUDGET, file=sys.stderr)
        elif code.startswith(("dep_not_accepted:", "dep_not_done:", "attempt_not_done",
                              "accept_screen_required", "accept_review_not_approved",
                              "reviewer_matches_implementer", "rework_not_confirmed")):
            print("action=resolve_dep_or_accept_see_deps_and_unlock", file=sys.stderr)
        elif code == "missing_input":
            print(_HINT_MISSING_INPUT, file=sys.stderr)
        elif code.startswith("missing_field:"):
            print(_HINT_MISSING_FIELD, file=sys.stderr)
        elif code.startswith("invalid_field:"):
            print(_field_hint(code.split(":", 1)[1]), file=sys.stderr)
        fix = _fix_hint(code)
        if fix is not None:
            print(fix, file=sys.stderr)
        parser.error(f"reason={code}")
    return 0
