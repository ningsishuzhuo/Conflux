"""Local cooperative checkpoint store. All writes serialize across runs and pools."""
import argparse, getpass, hashlib, json, math, os, platform, re, sys, tempfile, time
from pathlib import Path
from conflux_handoff import exclusive_lock
from conflux_policy import load_routes, unique_fields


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


def _nonneg(x):
    require(_amount_value(x))
    return x


def _validate_stage_budgets(raw):
    require(isinstance(raw, dict) and raw)
    out = {}
    for stage, spec in raw.items():
        key = label(stage)
        if isinstance(spec, dict):
            require(spec)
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
            require(card.get("role") in ("research", "design", "make", "verify"),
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
                 owner=_label_field(q, "owner"), epoch=1,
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


def initial(q):
    require(q.get("protocol", "2.3") == "2.3")
    state = _base_state(q)
    state["protocol"] = "2.3"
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
    state["warnings"] = _qualification_preflight(state, "qualifications" in q)
    return state


def _is_closed(s):
    return s.get("status") in ("closed", "archived") or any(
        s.get(flag) is True for flag in ("sealed", "archived", "closed"))


def _inflight(s):
    for node in s.get("nodes", {}).values():
        for a in node.get("attempts", []) or []:
            if isinstance(a, dict) and (a.get("result") in ("unknown", "launching")
                                         or (not a.get("result") and not a.get("plan"))):
                return True
    return False


def _select_once(s, q, runs, perf, root):
    """Under the V2 lock, suppress unchanged failed routes across CLI processes."""
    from conflux_routing import select
    if root is None or s.get("protocol") != "2.3":
        return select(s, q, runs, perf=perf)
    node = q["node"]
    require(isinstance(node, str) and node in s["nodes"], "invalid_field:node")
    marker = root / ("blocked-" + digest([s["scope"], s["run"], node]))
    require(not marker.is_symlink())
    config = Path.home() / ".config/conflux"
    small_files = [config / "preferences.json", config / "policy.json", config / "routing.json"]
    for key in ("CONFLUX_PREFERENCES", "CONFLUX_POLICY", "CONFLUX_ROUTING"):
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
    signature = digest([s["epoch"], snapshot, stamps, q.get("difficulty"), bool(q.get("userDirective"))])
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
    require(q["owner"] == s["owner"] and all(type(q[k]) is int and q[k] == s[k]
            for k in ("epoch", "version")), "stale_owner_or_version")
    if op in ("dispatch", "intent", "claim", "close", "archive") or (op == "receipt" and "retry" in q):
        require(s.get("workspace") == workspace(), "workspace_mismatch")
    if op in ("close", "archive"):
        require(not _is_closed(s), "already_closed")
        require(q.get("force") is True or not _inflight(s), "inflight_attempt")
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
        require(q["stopped"] is True and q["reconciled"] is True and q["new"] != s["owner"])
        s["owner"] = label(q["new"])
        s["epoch"] += 1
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
        s["status"] = status
        s[status] = True
    else:
        from conflux_events import event
        if op == "dispatch":
            _select_once(s, q, runs, perf, root)
            op = "intent"
        elif op == "intent":
            require("plan" not in q)
            require(not any(a.get("plan") for a in s["nodes"][q["node"]]["attempts"]))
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
    require(all(not part.is_symlink() for part in (root, *root.parents)))
    if op == "freeze":
        initial(q)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "runs.json"
    lock = root / "lock"
    require(root.resolve(strict=True) == root and not path.is_symlink() and not lock.is_symlink())
    require(op == "freeze" or lock.exists())
    from conflux_perf import perf_lock
    with exclusive_lock(lock) as guard, perf_lock(root):
        require(path.exists() or guard.seek(0, 2) == 0)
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
            require(not matches)
            s = initial(q)
            family = [x for x in runs.values() if x["scope"] == scope]
            if "parentRun" in q or any(x.get("protocol") == "2.3" for x in family):
                require(s.get("protocol") == "2.3")
                parent, = [x for x in family if x["run"] == q.get("parentRun")]
                require(not parent.get("successor") and parent.get("protocol") == "2.3")
                require(parent["owner"] == s["owner"] and parent["version"] == q["parentVersion"])
                require(parent["budget"] == s["budget"] and parent.get("stageBudgets") == s.get("stageBudgets"))
                require(parent.get("coordPool") == s.get("coordPool"))
                require(set(parent["nodes"]) <= set(s["nodes"]))
                for name, old in parent["nodes"].items():
                    require(not any(a["result"] == "unknown" or
                            (a["result"] == "done" and "actual" not in a) for a in old["attempts"]))
                    if old["attempts"] or old["feedback"] or old["acceptance"] != "pending":
                        require(old["card"] == s["nodes"][name]["card"])
                        s["nodes"][name] = old
                parent["successor"] = s["run"]
                parent["version"] += 1
                s["parentRun"] = parent["run"]
            s["hash"] = digest(s["contract"])
            runs[digest(scope + [s["run"]])] = s
        else:
            require("run" in q or op == "status")
            if op == "status" and len(matches) != 1:
                return [dict(title=r["title"], run=r["run"][:12], updated=r["updated"],
                             stage=r["next"]) for r in matches]
            s, = matches
            require(s["hash"] == digest(s["contract"]))
            if op in ("status", "progress", "handoff"):
                from conflux_events import view
                return view(op, s, q, runs)
            require(not s.get("successor"), "has_successor")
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
    try:
        from conflux_routing import launch
        q["dispatch"] = launch(q)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        launch_exc = exc
        print("Dispatch unresolved. Check status and reconcile Orca before retry.", file=sys.stderr)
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
        a["launchError"] = "launch_failed"
        # Keep the cold-start trial pre-record (anti-retry cap) but release the
        # run budget hold so a failed launch cannot strand the pool reserve.
        a["reserve"] = 0
        save(root, path, runs)
        if guard2.seek(0, 2) == 0:
            guard2.write(b"initialized")
    raise Reason("launch_failed") from launch_exc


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
           "close", "archive")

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


_IDENTITY_FIELDS = ["project", "task"]
_RUN_FIELDS = ["project", "task", "run"]
_WRITE_FIELDS = ["project", "task", "run", "owner", "epoch", "version"]
_CARD_EXAMPLE = dict(goal="goal", inputs="input", output="output", evidence="evidence", risk="low",
                     permission="read", deps=[], role="make", domain="code", difficulty="M")
_V2_SCHEMAS = {
    "freeze": dict(
        description="freeze a new protocol 2.3 run (confirmed=true required)",
        required=_RUN_FIELDS + ["owner", "confirmed", "contract", "title", "next", "budget", "nodes", "decisions"],
        optional=["protocol", "stageBudgets", "coordPool", "qualifications", "parentRun", "parentVersion"],
        hint=";".join((_HINT_NODES, _HINT_QUALIFICATIONS, _HINT_BUDGET)),
        example=dict(project="p", task="t", run="r", owner="coord", confirmed=True, contract="contract-text",
                     title="demo", next="make", decisions=[], budget={"main": 100}, coordPool="main",
                     nodes={"a": dict(_CARD_EXAMPLE)},
                     qualifications=[dict(route=["codex", "default", "example"], pool="main", channel="local",
                                          allowed=True, available=True, local=True,
                                          ability=["make", "code", "M"], tools=[], permissions=["read"],
                                          risks=["low"], cost=1, seconds=5, quality=1)])),
    "dispatch": dict(
        description="select an eligible candidate and launch once (managed 2.3 routing)",
        required=_WRITE_FIELDS + ["node", "action", "target", "spec", "authorized", "pools"],
        optional=["coordPool", "userDirective", "difficulty", "difficultyReason", "paid"],
        hint=_HINT_DISPATCH,
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                     action="make", target="out", spec="/absolute/spec.txt", authorized=True,
                     pools={"main": dict(balance=90, closing=0, expires=4000000000, unmetered=False)})),
    "receipt": dict(
        description="record an attempt outcome (done or confirmed absent)",
        required=_WRITE_FIELDS + ["node", "attempt", "message", "dispatch", "result", "evidence", "stopped"],
        optional=["actual", "coordActual", "execActual", "executor", "retry"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                     attempt="a1", message="done", dispatch="live1", result="done",
                     evidence="checked", stopped=True, actual=1)),
    "accept": dict(
        description="accept (passed ceremony or waived) or return a node",
        required=_WRITE_FIELDS + ["node", "state"],
        optional=["screen", "review", "independent", "reviewerOwner", "reviewSession", "reviewDispatch",
                  "evidence", "waiveReason", "userConfirmed", "fullVerified", "executor", "externalRef"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                     state="passed", screen=True, review="APPROVE", independent=True, evidence="checked")),
    "checkpoint": dict(
        description="advance next/blocker, append a decision, (un)track artifact files",
        required=_WRITE_FIELDS + ["next"],
        optional=["blocker", "decision", "files", "untrackFiles"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                     next="review", blocker="", files=[])),
    "status": dict(
        description="read run state (run optional: lists matching runs)",
        required=list(_IDENTITY_FIELDS),
        optional=["run", "private"],
        example=dict(project="p", task="t", run="r")),
    "preflight": dict(
        description="read-only host/policy/catalog diagnostics plus dispatch pool template for a frozen run",
        required=[],
        optional=_RUN_FIELDS + ["environment", "agents", "refresh", "ttl"],
        example=dict(project="p", task="t", run="r")),
    "close": dict(
        description="close a run (force=true required while attempts are in flight)",
        required=list(_WRITE_FIELDS),
        optional=["force"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, force=True)),
    "archive": dict(
        description="archive a run (force=true required while attempts are in flight)",
        required=list(_WRITE_FIELDS),
        optional=["force"],
        example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, force=True)),
    "progress": dict(description="read-only progress table", required=_RUN_FIELDS, optional=[],
                     example=dict(project="p", task="t", run="r")),
    "handoff": dict(description="read-only handoff view", required=_RUN_FIELDS, optional=["node"],
                    example=dict(project="p", task="t", run="r")),
    "claim": dict(description="claim ownership of a stopped run", required=_WRITE_FIELDS + ["stopped", "reconciled", "new"],
                  optional=[], example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                                            stopped=True, reconciled=True, new="other")),
    "intent": dict(description="record a non-Orca intent attempt",
                   required=_WRITE_FIELDS + ["node", "action", "attempt", "target", "pool", "reserve", "balance", "closing", "expires", "authorized"],
                   optional=["takeover", "reworkConfirmed", "untrackFiles"],
                   example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1, node="a",
                                action="make", attempt="a1", target="out", pool="main", reserve=1,
                                balance=10, closing=0, expires=4000000000, authorized=True)),
    "settle": dict(description="settle an attempt bill",
                   required=_WRITE_FIELDS + ["node", "attempt", "bill"],
                   optional=["actual", "coordActual", "execActual"],
                   example=dict(project="p", task="t", run="r", owner="coord", epoch=1, version=1,
                                node="a", attempt="a1", bill="b1", actual=1)),
    "feedback": dict(description="record node feedback",
                     required=_WRITE_FIELDS + ["node"],
                     optional=["draft", "reason", "impact", "state"],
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
    return {"op": target, "required": entry["required"], "optional": entry["optional"], "example": entry["example"]}


def _stdin_timeout_seconds():
    raw = os.getenv("CONFLUX_V2_STDIN_TIMEOUT")
    if raw is None:
        return 5.0
    try:
        value = float(raw)
    except ValueError:
        return 5.0
    return value if value >= 0 else 5.0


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
        import select
        ready, _, _ = select.select([fd], [], [], timeout)
    except Exception:
        return stdin.read()
    require(bool(ready), "missing_input")
    return stdin.read()


def _runs_snapshot():
    path = Path.home() / ".local/state/conflux/v2/runs.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        envelope = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        runs = envelope["data"]
        require(isinstance(runs, dict) and envelope["sha"] == digest(runs))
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
    args = parser.parse_args(argv)
    op = args.op
    if op == "schema":
        print(json.dumps(_schema_payload(args.target), ensure_ascii=True))
        return 0
    if args.target is not None:
        parser.error("reason=unexpected_argument:target")
    try:
        raw = _read_v2_input(args.input)
        try:
            q = json.loads(raw, object_pairs_hook=unique_fields)
        except ValueError as exc:
            raise Reason("invalid_json") from exc
        require(isinstance(q, dict), "invalid_json")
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
                require(q.get("confirmed") is True and isinstance(q.get("key"), str))
                lock = root / "lock"
                require(lock.exists())
                from conflux_perf import perf_lock
                with exclusive_lock(lock), perf_lock(root):
                    perf = load_perf(root)
                    cell = perf["cells"].get(q["key"])
                    require(isinstance(cell, dict) and cell.get("state") == "suspended")
                    cell["state"] = "reverify"
                    cell["majorErrors"] = 0
                    save_perf(root, perf)
                    result = dict(cleared=True, key=q["key"], state="reverify")
            else:
                result = load_perf(root)
        elif op == "receipt" and "retry" in q:
            require(q["result"] == "absent" and isinstance(q["retry"], dict))
            result = execute(op, q)
            request = dict(q["retry"])
            for key in ("project", "task", "run", "owner", "epoch", "node"):
                request[key] = q[key]
            request["version"] = result["version"]
            result = execute("dispatch", request)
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
                              "accept_screen_required", "rework_not_confirmed")):
            print("action=resolve_dep_or_accept_see_deps_and_unlock", file=sys.stderr)
        elif code == "missing_input":
            print(_HINT_MISSING_INPUT, file=sys.stderr)
        elif code.startswith("missing_field:"):
            print(_HINT_MISSING_FIELD, file=sys.stderr)
        elif code.startswith("invalid_field:"):
            print(_field_hint(code.split(":", 1)[1]), file=sys.stderr)
        parser.error(f"reason={code}")
    return 0
