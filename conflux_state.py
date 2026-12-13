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


def label(x):
    require(isinstance(x, str) and re.fullmatch(r'[\w.-]{1,96}', x))
    return x


def line(x):
    require(isinstance(x, str) and x.strip() and x.splitlines() == [x])
    return x


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def identity(q):
    return [getpass.getuser(), platform.node(), label(q["project"]), label(q["task"])]


def workspace():
    root = Path.cwd().resolve(strict=True)
    stat = root.stat()
    return dict(path=str(root), device=stat.st_dev, inode=stat.st_ino)


def _nonneg(x):
    require(type(x) in (int, float) and math.isfinite(x) and x >= 0)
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
    require(q["confirmed"] is True and q["nodes"] and isinstance(q["decisions"], list), "missing_field:confirmed")
    require(q["contract"] and isinstance(q["contract"], (str, dict)), "missing_field:contract")
    nodes = {}
    for name, card in q["nodes"].items():
        for k in "goal inputs output evidence risk permission domain difficulty".split():
            line(card[k])
        if "stage" in card:
            line(card["stage"])
        if "scope" in card:
            scopes = [card["scope"]] if isinstance(card["scope"], str) else card["scope"]
            require(isinstance(scopes, list) and scopes and all(line(v) for v in scopes))
        require("route" not in card or (isinstance(card["route"], list) and len(card["route"]) == 3 and all(line(v) for v in card["route"])))
        require(card.get("worktree", "current") in ("current", "new-child"))
        require(card["role"] in "coordinate research design make verify review operate".split())
        require(isinstance(card["deps"], list) and set(card["deps"]) <= nodes.keys())
        nodes[label(name)] = dict(card=card, acceptance="pending", attempts=[], feedback=[])
    state = dict(workspace=workspace(), scope=identity(q), run=label(q["run"]), owner=label(q["owner"]), epoch=1,
                 version=0, title=line(q["title"]), contract=q["contract"], nodes=nodes,
                 budget=q["budget"], decisions=q["decisions"], next=line(q["next"]),
                 start=int(time.time()), blocker="", artifacts={})
    if "stageBudgets" in q:
        state["stageBudgets"] = _validate_stage_budgets(q["stageBudgets"])
    if "coordPool" in q and q["coordPool"] is not None:
        state["coordPool"] = label(q["coordPool"])
    return state


def initial(q):
    require(q.get("protocol", "2.3") == "2.3")
    state = _base_state(q)
    state["protocol"] = "2.3"
    state["qualifications"] = q.get("qualifications", [])
    require(isinstance(state["qualifications"], list) and all(isinstance(c, dict) for c in state["qualifications"]))
    require(isinstance(state["budget"], dict) and state["budget"])
    for card in q["nodes"].values():
        if "route" in card:
            line(card["userDirective"])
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


def mutate(op, s, q, runs, perf=None):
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
    if op == "checkpoint":
        require(isinstance(q.get("files", []), list), "invalid_field:files")
        require(isinstance(q.get("untrackFiles", []), list), "invalid_field:untrackFiles")
        skip = {p for p in q.get("files", []) if isinstance(p, str)}
        skip |= {p for p in q.get("untrackFiles", []) if isinstance(p, str)}
    elif op in ("close", "archive"):
        skip = set(s["artifacts"])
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
            from conflux_routing import select
            select(s, q, runs, perf=perf)
            op = "intent"
        elif op == "intent":
            require("plan" not in q)
            require(not any(a.get("plan") for a in s["nodes"][q["node"]]["attempts"]))
        event(op, s, q, runs)


def fingerprint(path):
    p = Path(path)
    try:
        ok = p.is_absolute() and p.resolve(strict=True) == p and ".." not in p.parts and p.is_file()
    except (OSError, RuntimeError):
        ok = False
    require(ok, "artifact_fingerprint_mismatch")
    return hashlib.sha256(p.read_bytes()).hexdigest()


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
            mutate(op, s, q, runs, perf=perf)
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


def main_v2(argv):
    _utf8_streams()
    parser = argparse.ArgumentParser(prog="conflux v2")
    parser.add_argument("op")
    parser.add_argument("--input", "-f", type=Path)
    args = parser.parse_args(argv)
    op = args.op
    try:
        raw = args.input.read_bytes() if args.input else sys.stdin.read()
        try:
            q = json.loads(raw, object_pairs_hook=unique_fields)
        except ValueError as exc:
            raise Reason("invalid_json") from exc
        require(isinstance(q, dict), "invalid_json")
        try:
            digest(q)
        except (TypeError, ValueError):
            raise Reason("invalid_json")
        if op not in ("replay", "catalog", "preflight", "merge-prefs", "perf",
                      "freeze", "status", "progress", "handoff", "claim", "checkpoint",
                      "intent", "dispatch", "receipt", "settle", "feedback", "accept",
                      "close", "archive"):
            raise Reason("unknown_op")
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
            result = dict(
                **host_diagnostics(), policy_routes=list(policy.values()),
                catalog=intersect_policy(policy, cat, environment=env),
                preferences_rules=len(prefs["rules"]) if prefs else 0,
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
        parser.error(f"reason={reason(error)}")
    return 0
