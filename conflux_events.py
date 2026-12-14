import re
import time
from datetime import datetime, timezone
from conflux_state import fingerprint, require, line, label, _amount_value
from conflux_routing import (
    attempts, amount, remaining, stage_budget_remaining,
    stage_cap_remaining, actual_pool_id, _attempt_pool_spent, _pool_unit,
)


def _record_actual_costs(a, q):
    plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
    plan_cur = plan.get("currency") or plan.get("unit") or a.get("currency") or a.get("unit")
    plan_coord_cur = plan.get("coordCurrency") or plan_cur
    if q.get("currency") is not None and plan_cur is not None:
        require(q["currency"] == plan_cur)
    if q.get("execCurrency") is not None and plan_cur is not None:
        require(q["execCurrency"] == plan_cur)
    if q.get("coordCurrency") is not None and plan_coord_cur is not None:
        require(q["coordCurrency"] == plan_coord_cur)
    if q.get("execCurrency") is not None and q.get("coordCurrency") is not None:
        require(q["execCurrency"] == q["coordCurrency"])
    has_coord = "coordActual" in q and q["coordActual"] is not None
    has_exec = "execActual" in q and q["execActual"] is not None
    has_total = "actual" in q and q["actual"] is not None
    if has_total:
        require(_amount_value(q["actual"]), "invalid_field:actual")
    if has_coord:
        require(_amount_value(q["coordActual"]), "invalid_field:coordActual")
    if has_exec:
        require(_amount_value(q["execActual"]), "invalid_field:execActual")
    coord_a = amount(q["coordActual"]) if has_coord else None
    exec_a = amount(q["execActual"]) if has_exec else None
    total_a = amount(q["actual"]) if has_total else None
    if has_coord and has_exec:
        combined = round(coord_a + exec_a, 6)
        if has_total:
            require(abs(combined - total_a) <= 1e-6)
        else:
            total_a = combined
    if has_coord:
        a["coordActual"] = coord_a
    if has_exec:
        a["execActual"] = exec_a
    if total_a is not None:
        a["actual"] = total_a


def _unlock_mode(node):
    return node["card"].get("unlock", "accept")


def _remote_pr_card(card):
    if not isinstance(card, dict): return False
    source = card.get("source") if isinstance(card, dict) else None
    return (card.get("role") == "review" and card.get("permission") == "read"
            and isinstance(source, dict) and source.get("kind") == "remote-pr")


def _dep_done(s, dep):
    dep_node = s["nodes"][dep]
    attempts_list = dep_node.get("attempts") or []
    latest = attempts_list[-1] if attempts_list else None
    return bool(latest and latest.get("result") == "done" and not latest.get("invalidated")
                and dep_node.get("acceptance") not in ("returned", "void"))


def _dep_satisfied(s, node, dep):
    if _unlock_mode(node) == "receipt":
        return _dep_done(s, dep)
    return s["nodes"][dep].get("acceptance") in ("passed", "waived")


def _require_intent_deps(s, node):
    for dep in node["card"].get("deps", []):
        if _unlock_mode(node) == "receipt":
            require(_dep_done(s, dep), f"dep_not_done:{dep}")
        else:
            require(s["nodes"][dep].get("acceptance") in ("passed", "waived"),
                    f"dep_not_accepted:{dep}")


def _require_accept_deps(s, node):
    if _unlock_mode(node) != "accept":
        return
    for dep in node["card"].get("deps", []):
        require(s["nodes"][dep].get("acceptance") in ("passed", "waived"),
                f"dep_not_accepted:{dep}")


def _invalidate_dependents(s, seeds, changed_scope=None, invalidate_high_risk=False):
    invalid = set(seeds)
    if changed_scope:
        raw = [changed_scope] if isinstance(changed_scope, str) else changed_scope
        require(isinstance(raw, list) and raw and all(line(v) for v in raw))
        scope_set = set(raw)
        for name, child in s["nodes"].items():
            if name in seeds:
                continue
            c_scope = child["card"].get("scope")
            c_scopes = set([c_scope] if isinstance(c_scope, str) else (c_scope or []))
            if scope_set.intersection(c_scopes) or (invalidate_high_risk and child["card"]["risk"] == "high" and not c_scopes):
                invalid.add(name)
                if child["attempts"]:
                    child["attempts"][-1]["invalidated"] = True
                    child["acceptance"] = "void"
                elif child["acceptance"] == "passed":
                    child["acceptance"] = "void"
    changed = True
    while changed:
        changed = False
        for name, child in s["nodes"].items():
            if name not in invalid and invalid.intersection(child["card"]["deps"]):
                invalid.add(name)
                changed = True
                if child["attempts"]:
                    child["attempts"][-1]["invalidated"] = True
                    child["acceptance"] = "void"
                elif child["acceptance"] == "passed":
                    child["acceptance"] = "void"


def _accept_author_check(s, node, history, q):
    """Block coordinator self-review and unreworked REQUEST_CHANGES acceptance."""
    owner = s.get("owner")
    for key in ("reviewerOwner", "reviewSession"):
        if key in q and q[key] is not None:
            require(label(q[key]) != owner, "reviewer_matches_coordinator")
    if q.get("reviewDispatch") is not None:
        reviewer = label(q["reviewDispatch"])
        for a in history:
            if a.get("result") == "done":
                require(reviewer != a.get("dispatch"), "reviewer_matches_implementer")
    if q["state"] == "waived":
        return
    waived = q.get("waived") is True or q.get("highRiskConfirmed") is True
    if waived:
        reason = q.get("waiveReason", q.get("reason"))
        require(isinstance(reason, str) and reason.strip(), "missing_field:waiveReason")
        return
    if q["state"] != "passed":
        return

    def _is_change(f):
        return isinstance(f, dict) and (
            f.get("state") in ("pending", "REQUEST_CHANGES")
            or f.get("review") == "REQUEST_CHANGES"
            or "REQUEST_CHANGES" in str(f.get("reason", "")))

    def _reworked(source):
        ref = source.get("attempt")
        at = source.get("time", 0)
        done = [(i, a) for i, a in enumerate(history)
                if a.get("result") == "done" and not a.get("invalidated")]
        if ref is not None:
            src = next((j for j, x in enumerate(history) if x.get("attempt") == ref), None)
            if src is not None:
                return any(i > src for i, _ in done)
        if not at:
            return False
        ref_time = next((x.get("end", x.get("start", 0)) for x in history
                         if x.get("attempt") == ref), at) if ref is not None else at
        return any(a.get("end", a.get("start", 0)) > ref_time for _, a in done)

    sources = [f for f in node.get("feedback", []) if _is_change(f)]
    sources += [r for r in node.get("reviews", []) if isinstance(r, dict)
                and (r.get("review") == "REQUEST_CHANGES" or r.get("state") == "returned")]
    for source in sources:
        if "attempt" not in source and "time" not in source:
            done = [a for a in history if a.get("result") == "done"]
            require(len(done) > 1, "rework_required_after_request_changes")
        else:
            require(_reworked(source), "rework_required_after_request_changes")


def event(op, s, q, runs):
    node = s["nodes"][q["node"]]
    history = node["attempts"]
    now = int(time.time())
    if op == "intent":
        require(not any(a["result"] in ("unknown", "launching") and a["epoch"] != s["epoch"] for a in history), "inflight_attempt")
        if "route" in node["card"]:
            plan = q["plan"]["route"]
            require([plan[k] for k in ("agent", "profile", "model")] == node["card"]["route"])
        require(q["authorized"] is True and node["acceptance"] not in ("passed", "waived"))
        raw_skips = q.get("untrackFiles") or []
        require(isinstance(raw_skips, list) and all(isinstance(p, str) for p in raw_skips),
                "invalid_field:untrackFiles")
        _require_intent_deps(s, node)
        a = {k: label(q[k]) for k in ("action", "attempt", "pool")}
        a["target"] = label(q.get("target"), "invalid_field:target")
        for old in attempts(runs):
            require(old["attempt"] != a["attempt"])
            if old["target"] == a["target"]:
                require(old["result"] != "unknown")
                if old["action"] == a["action"]:
                    require(old["result"] == "absent" and old in history)
        if history and history[-1]["result"] == "absent":
            require(q["takeover"] is True and sum(x["result"] == "absent" for x in history) == 1)
            require(all(history[-1][k] == a[k] for k in ("action", "target")))
        elif history and history[-1]["result"] in ("unknown", "launching"):
            require(False, "inflight_attempt")
        elif history:
            require(history[-1]["result"] == "done" and node["acceptance"] in ("returned", "void"))
            require(node["card"]["role"] != "operate")
            require(q.get("reworkConfirmed") is True, "rework_not_confirmed")
            rounds = sum(x["result"] == "done" for x in history)
            require(rounds <= 3 and (rounds < 3 or q["fresh"] is True))
        pools = q.get("pools")
        pool_cfg = pools.get(a["pool"]) if isinstance(pools, dict) and isinstance(pools.get(a["pool"]), dict) else None
        if pool_cfg is not None:
            pool_view = dict(pool_cfg)
            for k in ("balance", "closing", "expires", "sharedPool", "unit", "currency",
                      "reserves", "coordReserves", "coordPerWork", "coordBurnRate",
                      "burnUnit", "coordBurnUnit", "capacity", "capacityUnit",
                      "windowSeconds", "resetAt", "burnTrusted", "burnMeasured",
                      "burnSamples", "frozen", "rateLimitUntil", "rateLimit429"):
                if k in q and q[k] is not None:
                    pool_view[k] = q[k]
        else:
            pool_view = q
        exec_unit, exec_unit_ok = _pool_unit(pool_view)
        require(exec_unit_ok)
        exec_unmetered = pool_view.get("unmetered") is True or (
            isinstance(pools, dict) and isinstance(pools.get(a["pool"]), dict)
            and pools[a["pool"]].get("unmetered") is True)

        def _pool_free(cfg, unmetered, pool_name):
            if unmetered:
                return float("inf")
            return remaining(pool_name, cfg, runs, pools=pools, s=s, node_name=q["node"])

        exec_res = amount(q["reserve"])
        coord_res = amount(q["coordReserve"]) if q.get("coordReserve") is not None else 0.0
        if "plan" in q and isinstance(q["plan"], dict):
            require(0 <= exec_res and 0 < exec_res + coord_res)
            require(exec_res <= _pool_free(pool_view, exec_unmetered, a["pool"]))
            stage_free = stage_budget_remaining(s, q["node"], a["pool"], pools=pools, p=pool_view)
            if stage_free is not None:
                require(exec_res <= stage_free)
            is_cross = bool(q.get("coordPool") and q.get("coordSharedPool") != q.get("sharedPool"))
            coord_pool = q.get("coordPool")
            coord_shared = q.get("coordSharedPool")
        else:
            exec_shared = actual_pool_id(a["pool"], pool_view)
            coord_pool = q.get("coordPool") or s.get("coordPool")
            is_cross = False
            coord_shared = None
            coord_cfg = None
            if coord_res > 0 and coord_pool is not None:
                coord_pool = label(coord_pool)
                if isinstance(pools, dict) and isinstance(pools.get(coord_pool), dict):
                    coord_cfg = pools[coord_pool]
                elif coord_pool == a["pool"]:
                    coord_cfg = pool_view
                require(isinstance(coord_cfg, dict))
                coord_unit, coord_unit_ok = _pool_unit(coord_cfg)
                require(coord_unit_ok)
                coord_shared = label(q["coordSharedPool"]) if q.get("coordSharedPool") is not None else actual_pool_id(coord_pool, coord_cfg)
                if coord_shared != exec_shared:
                    is_cross = True
                    if exec_unit or coord_unit:
                        require(exec_unit == coord_unit)
            if is_cross:
                require(0 <= exec_res and 0 < exec_res + coord_res)
                require(exec_res <= _pool_free(pool_view, exec_unmetered, a["pool"]))
                coord_unmetered = coord_cfg.get("unmetered") is True if isinstance(coord_cfg, dict) else False
                require(coord_res <= _pool_free(coord_cfg, coord_unmetered, coord_pool))
                if isinstance(s.get("budget"), dict):
                    require(a["pool"] in s["budget"] and coord_pool in s["budget"])
                    exec_spent = sum(_attempt_pool_spent(x, a["pool"]) for x in attempts({"run": s}))
                    coord_spent = sum(_attempt_pool_spent(x, coord_pool) for x in attempts({"run": s}))
                    require(exec_res <= amount(s["budget"][a["pool"]]) - exec_spent)
                    require(coord_res <= amount(s["budget"][coord_pool]) - coord_spent)
                stage_exec = stage_budget_remaining(s, q["node"], a["pool"], pools=pools, p=pool_view)
                if stage_exec is not None:
                    require(exec_res <= stage_exec)
                stage_coord = stage_budget_remaining(s, q["node"], coord_pool, pools=pools, p=coord_cfg)
                if stage_coord is not None:
                    require(coord_res <= stage_coord)
                cap_rem = stage_cap_remaining(s, q["node"], pool=a["pool"], pools=pools, p=pool_view)
                if cap_rem is not None:
                    require(exec_res + coord_res <= cap_rem)
            else:
                require(0 < exec_res <= _pool_free(pool_view, exec_unmetered, a["pool"]))
                if isinstance(s.get("budget"), dict):
                    require(a["pool"] in s["budget"])
                    exec_spent = sum(_attempt_pool_spent(x, a["pool"]) for x in attempts({"run": s}))
                    require(exec_res <= amount(s["budget"][a["pool"]]) - exec_spent)
                stage_free = stage_budget_remaining(s, q["node"], a["pool"], pools=pools, p=pool_view)
                if stage_free is not None:
                    require(exec_res <= stage_free)
        # A new attempt owns its acceptance evidence. Preserve older evidence in reviews.
        node["acceptance"] = "pending"
        node.pop("evidence", None)
        rec = dict(a, reserve=q["reserve"], start=now, result="unknown", epoch=s["epoch"],
                   plan=q.get("plan"))
        if pool_view.get("sharedPool") is not None:
            rec["sharedPool"] = label(pool_view["sharedPool"])
        elif "sharedPool" in q and q["sharedPool"] is not None:
            rec["sharedPool"] = label(q["sharedPool"])
        if exec_unit is not None:
            rec["currency"] = exec_unit
        if is_cross and coord_res > 0:
            rec["coordPool"] = label(coord_pool)
            rec["coordSharedPool"] = label(coord_shared)
            rec["coordReserve"] = coord_res
        elif "coordReserve" in q and q["coordReserve"] is not None:
            rec["coordReserve"] = coord_res
        skips = list(raw_skips)
        if _remote_pr_card(node["card"]):
            skips = sorted(set(skips) | set(s.get("artifacts") or {}))
        if skips:
            rec["artifactSkips"] = skips
        history.append(rec)
    elif op == "bind":
        a = history[-1]
        require(q["attempt"] == a["attempt"] and a["result"] == "unknown" and "dispatch" not in a)
        require(all(old.get("dispatch") != q["dispatch"] for old in attempts(runs)))
        a["dispatch"] = label(q["dispatch"])
        if isinstance(q.get("observed"), dict):
            a["observed"] = dict(q["observed"])
    elif op == "receipt":
        a = history[-1]
        require(q["attempt"] == a["attempt"] and q["result"] in ("done", "absent"))
        require(q["stopped"] is True and a["result"] in ("unknown", "launching"))
        for old in attempts(runs):
            if old is a:
                require(old.get("dispatch", q["dispatch"]) == q["dispatch"])
                continue
            require(old.get("dispatch") != q["dispatch"] and old.get("message") != q["message"])
        a.update(result=q["result"], end=now, dispatch=label(q["dispatch"]),
                 message=label(q["message"]), evidence=line(q["evidence"]))
        if "executor" in q:
            a["executor"] = label(q["executor"])
        _record_actual_costs(a, q)
        obs = dict(a.get("observed") or {})
        for src_k, dst_k in (("actualModel", "model"), ("actualEffort", "effort"),
                             ("actualEnvironment", "environment"), ("actualVersion", "modelVersion"),
                             ("actualMode", "mode")):
            if isinstance(q.get(src_k), str) and q[src_k].strip():
                obs[dst_k] = line(q[src_k])
        if obs:
            a["observed"] = obs
        if q.get("majorError") is True:
            a["majorError"] = True
    elif op == "settle":
        a, = [x for x in history if x["attempt"] == q["attempt"]]
        require(a["result"] != "unknown" and "actual" not in a)
        _record_actual_costs(a, q)
        require("actual" in a)
        a["bill"] = line(q["bill"])
    elif op == "feedback":
        require(type(q["draft"]) is int and q["draft"] == s["version"] and q["state"] in ("pending", "accepted", "deferred", "rejected"))
        node["feedback"].append(dict(draft=q["draft"], state=q["state"], reason=line(q["reason"]),
                                     impact=line(q["impact"]), retest=q.get("retest"), time=now,
                                     attempt=history[-1]["attempt"] if history else None))
        if q.get("invalidate") is True or (q["state"] == "accepted" and q.get("retest") and node["card"]["risk"] == "high"):
            if history:
                history[-1]["invalidated"] = True
            node["acceptance"] = "void"
            _invalidate_dependents(s, {q["node"]}, q.get("changedScope"), bool(q.get("invalidateHighRisk")))
    elif op == "accept":
        require(bool(history) and history[-1]["result"] == "done", "attempt_not_done")
        require(q["state"] in ("passed", "returned", "void", "waived"))
        _accept_author_check(s, node, history, q)
        if q["state"] in ("passed", "waived"):
            require(not history[-1].get("invalidated"))
            _require_accept_deps(s, node)
        binding = {}
        if "externalRef" in q and q["externalRef"] is not None:
            ref = q["externalRef"]
            require(isinstance(ref, dict), "invalid_field:externalRef")
            ref_rec = {"url": line(ref.get("url"), "invalid_field:externalRef.url")}
            if ref.get("headSha") is not None:
                require(isinstance(ref["headSha"], str)
                        and re.fullmatch(r"[0-9a-fA-F]{40}", ref["headSha"]),
                        "invalid_field:externalRef.headSha")
                ref_rec["headSha"] = ref["headSha"]
            binding["externalRef"] = ref_rec
        if q["state"] == "passed":
            if "reviewDispatch" in q:
                reviewer = label(q["reviewDispatch"])
                require(all(reviewer != a.get("dispatch") for a in history))
                binding["reviewDispatch"] = reviewer
            if "artifactFingerprint" in q:
                value = line(q["artifactFingerprint"])
                require(re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", value))
                binding["artifactFingerprint"] = value
            require(q["screen"] is True and q["review"] == "APPROVE" and q["independent"] is True,
                    "accept_screen_required")
            if q.get("incremental") is True:
                if node["card"]["risk"] == "high" or node["card"]["role"] in ("review", "operate"):
                    require(q.get("fullVerified") is True)
                elif node["card"]["risk"] == "medium":
                    if q.get("fullVerified") is not True:
                        raw_scope = q.get("scope", q.get("changedScope"))
                        scopes = [raw_scope] if isinstance(raw_scope, str) else raw_scope
                        require(isinstance(scopes, list) and scopes and all(line(v) for v in scopes) and not q.get("scopeUncovered"))
                        frozen_raw = node["card"].get("scope")
                        require(frozen_raw is not None)
                        frozen_scopes = {frozen_raw} if isinstance(frozen_raw, str) else set(frozen_raw)
                        require(frozen_scopes <= set(scopes))
        if q["state"] == "waived":
            require(q["userConfirmed"] is True)
        require(node["acceptance"] == "pending" or q["state"] in ("void", "returned", "waived"))
        node.update(acceptance=q["state"], evidence=line(q["evidence"]))
        review_rec = dict(
            attempt=history[-1]["attempt"], state=q["state"], evidence=q["evidence"], time=now,
            incremental=bool(q.get("incremental", False)), fullVerified=bool(q.get("fullVerified", False)),
            risk=node["card"]["risk"], **binding,
        )
        if q.get("review") is not None:
            review_rec["review"] = q["review"]
        node.setdefault("reviews", []).append(review_rec)
        if q["state"] in ("returned", "void") or q.get("invalidate") is True:
            _invalidate_dependents(s, {q["node"]}, q.get("changedScope"), bool(q.get("invalidateHighRisk")))
    else:
        raise ValueError(op)


def view(op, s, q, runs):
    if op == "handoff":
        a = s["nodes"][q["node"]]["attempts"][-1]
        require(all(n["acceptance"] in ("passed", "waived") for n in s["nodes"].values()))
        require(a["result"] == "done" and not any(x["result"] == "unknown" for x in attempts({"s": s})))
        risks = {n["card"]["risk"] for n in s["nodes"].values()}
        max_risk = "high" if "high" in risks else ("medium" if "medium" in risks else "low")
        if max_risk in ("medium", "high"):
            def _has_pending_fb(n):
                latest = {}
                for f in n["feedback"]:
                    latest[f["reason"]] = f["state"]
                return any(st == "pending" for st in latest.values())
            require(not any(_has_pending_fb(n) for n in s["nodes"].values()))
            require(all(n.get("evidence") for n in s["nodes"].values() if n["acceptance"] == "passed"))
            for path, sha in s["artifacts"].items():
                require(fingerprint(path) == sha)
        if max_risk == "high":
            require(not s.get("blocker"))
            for n in s["nodes"].values():
                if n["card"]["risk"] != "high":
                    continue
                if n["acceptance"] == "waived":
                    require(q.get("highRiskConfirmed") is True)
                if n["acceptance"] == "passed":
                    reviews = n.get("reviews") or []
                    require(not (reviews and reviews[-1].get("incremental") and not reviews[-1].get("fullVerified")))
        return (f'# {s["title"]} v{s["version"]}\nID: {s["scope"][-1]}'
                f'\nRun: {s["run"]}\nTask: {q["node"]}\nDispatch: {a["dispatch"]}\nNext: {s["next"]}')
    data = {k: s[k] for k in "version epoch updated next blocker hash".split()}
    data["nodes"] = {}
    intervals = []
    for k, n in s["nodes"].items():
        records = [{key: v for key, v in a.items() if key not in ("plan", "evidence", "bill")}
                   for a in n["attempts"]]
        intervals.extend((a["start"], a["end"]) for a in records if "end" in a)
        data["nodes"][k] = dict(role=n["card"]["role"], deps=n["card"]["deps"],
            acceptance=n["acceptance"], attempts=records, evidence=bool(n.get("evidence")),
            feedback=[dict(state=f["state"], draft=f["draft"], retested=bool(f["retest"])) for f in n["feedback"]])
    end = busy = 0
    for start, stop in sorted(intervals):
        busy += max(0, stop - max(start, end))
        end = max(stop, end)
    data.update(work=sum(b - a for a, b in intervals), busy=busy, wall=s["updated"] - s["start"],
                passed=sum(n["acceptance"] == "passed" for n in s["nodes"].values()), total=len(s["nodes"]))
    if op == "status":
        return s if q.get("private") is True else data
    require(op == "progress")
    return progress(s, data)


def progress(s, data):
    def public(value):
        if not isinstance(value, str) or not re.fullmatch(r"[\w.-]{1,32}", value):
            return "隐藏"
        if re.search(r"token|secret|password|key|sk-|凭证|密钥|[a-z0-9]{16}", value, re.I):
            return "隐藏"
        return value.replace("_", r"\_")

    def public_text(value, limit=48):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            return "—"
        if re.search(r"token|secret|password|key|sk-|凭证|密钥|<|>|\||[\r\n]", value, re.I):
            return "隐藏"
        return value.replace("_", r"\_")

    def model_tier(a):
        plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
        req = plan.get("requested") if isinstance(plan.get("requested"), dict) else {}
        route = plan.get("route") if isinstance(plan.get("route"), dict) else {}
        obs = a.get("observed") if isinstance(a.get("observed"), dict) else {}
        model = req.get("model") or route.get("model")
        effort = req.get("effort", plan.get("effort"))
        if not model:
            return "—"
        text = public_text(model, 40)
        if effort:
            text += f" ({public(effort)})"
        obs_model = obs.get("model")
        if obs_model and obs_model != model:
            text += f" -> {public_text(obs_model, 32)}"
        return text

    def cost_pair_and_cred(a):
        if not a:
            return "—", "—", "未派单"
        plan = a.get("plan") if isinstance(a.get("plan"), dict) else {}
        costs = plan.get("costs") if isinstance(plan.get("costs"), dict) else {}
        cred = plan.get("credibility") if isinstance(plan.get("credibility"), dict) else {}
        has_coord = "coordActual" in a
        has_exec = "execActual" in a
        has_total = "actual" in a
        if has_coord:
            coord_cell = f'实测 {a["coordActual"]}'
        elif "coord" in costs:
            coord_cell = f'估 {costs["coord"]}'
        else:
            coord_cell = "未实测"
        pool_tag = f'{public(a["pool"])} 留 {a["reserve"]}'
        if has_exec:
            exec_cell = f'{pool_tag} 实测 {a["execActual"]}'
        elif has_total:
            exec_cell = f'{pool_tag} 总实测 {a["actual"]}'
        elif "exec" in costs:
            exec_cell = f'{pool_tag} 估 {costs["exec"]}'
        else:
            exec_cell = f'{pool_tag} 未实测'
        if has_coord and has_exec:
            cred_cell = "实测"
        elif has_total:
            cred_cell = "总实测"
        elif cred.get("overall"):
            cred_cell = public_text(cred["overall"], 16)
        else:
            cred_cell = "缺实测"
        return coord_cell, exec_cell, cred_cell

    def stamp(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%m-%d %H:%M:%S") if t else "未知"

    roles = dict(coordinate="协调", research="调研", design="设计", make="制作",
                 verify="验证", review="独立审阅", operate="操作")
    states = dict(pending="待核验", passed="通过", returned="打回", void="作废", waived="豁免",
                  done="已执行", absent="确认未发生", unknown="待对账", launching="启动中", accepted="已采纳",
                  rejected="已拒绝", deferred="暂缓")
    rows = [f"进度 v{s['version']} · 已通过 {data['passed']} / {data['total']} · "
            f"{stamp(s['updated'])} UTC · 历时 {data['wall']}s · 去重 {data['busy']}s",
            "", "| 阶段 | 执行者 | 模型/档位 | 依据 | 协调成本 | 执行成本 | 可信度 | 开始时间 | 结束时间 | 状态/反馈 | 验收证据 |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    by_cur = {}
    for name, node in s["nodes"].items():
        feedback = "、".join(f"反馈 v{f['draft']} " + ("待处理" if f["state"] == "pending" else states[f["state"]])
                            for f in node["feedback"]) or ""
        waiting = any(not _dep_satisfied(s, node, k) for k in node["card"]["deps"])
        for i, a in enumerate(node["attempts"] or [{}], 1):
            plan = a.get("plan") or {}
            agent = public(a["executor"]) if "executor" in a else "未回报"
            if agent == "未回报" and isinstance(plan, dict) and isinstance(plan.get("route"), dict):
                agent = public(plan["route"].get("agent")) + "(派)"
            phase = roles[node["card"]["role"]] + " " + public(name)
            tier = model_tier(a) if a else "—"
            basis = public_text(plan.get("reason"), 40) if isinstance(plan, dict) and plan.get("reason") else "—"
            coord_cell, exec_cell, cred_cell = cost_pair_and_cred(a)
            end_cell = stamp(a.get("end"))
            if a:
                phase += f" #{i} " + states[a["result"]]
                if "end" in a:
                    end_cell += f' ({a["end"] - a["start"]}s)'
                e_cur = (plan.get("currency") or plan.get("unit") or a.get("currency") or a.get("unit")) if isinstance(plan, dict) else (a.get("currency") or a.get("unit"))
                c_cur = (plan.get("coordCurrency") if isinstance(plan, dict) else None) or e_cur
                if "coordActual" in a:
                    b = by_cur.setdefault(c_cur, dict(c=0.0, e=0.0, t=0.0, hc=False, he=False, ht=False))
                    b["c"] += a["coordActual"]
                    b["hc"] = True
                if "execActual" in a:
                    b = by_cur.setdefault(e_cur, dict(c=0.0, e=0.0, t=0.0, hc=False, he=False, ht=False))
                    b["e"] += a["execActual"]
                    b["he"] = True
                if "actual" in a and not (c_cur != e_cur and ("coordActual" in a or "execActual" in a)):
                    b = by_cur.setdefault(e_cur, dict(c=0.0, e=0.0, t=0.0, hc=False, he=False, ht=False))
                    b["t"] += a["actual"]
                    b["ht"] = True
            block = "依赖未通过" if waiting else "结果未知" if a.get("result") == "unknown" else ""
            status_fb = "；".join(x for x in (block, feedback) if x) or "—"
            acceptance = states[node["acceptance"]] + (" 已登记" if node.get("evidence") else "")
            if i < len(node["attempts"]):
                acceptance = "历史尝试"
            rows.append("| " + " | ".join([phase, agent, tier, basis, coord_cell, exec_cell, cred_cell,
                                           stamp(a.get("start")), end_cell, status_fb, acceptance]) + " |")
    footer = "阻塞: " + ("有(受控查阅)" if s["blocker"] else "无")
    if by_cur:
        def fmt(v):
            r = round(v, 6)
            return str(int(r)) if float(r).is_integer() else str(r)
        if len(by_cur) == 1:
            b = next(iter(by_cur.values()))
            c_txt = fmt(b["c"]) if b["hc"] else "未实测"
            e_txt = fmt(b["e"]) if b["he"] else "未实测"
            t_txt = fmt(b["t"]) if b["ht"] else "未实测"
            footer += f" · 实测累计: 协调 {c_txt} / 执行 {e_txt} / 总 {t_txt}"
        else:
            parts = []
            for cur_k, b in by_cur.items():
                cur_lbl = public(cur_k) if cur_k else "无单位"
                c_txt = fmt(b["c"]) if b["hc"] else "未实测"
                e_txt = fmt(b["e"]) if b["he"] else "未实测"
                t_txt = fmt(b["t"]) if b["ht"] else "未实测"
                parts.append(f"{cur_lbl}: 协调 {c_txt} / 执行 {e_txt} / 总 {t_txt}")
            footer += " · 实测累计(分币种): " + "；".join(parts)
    rows += ["", footer]
    return "\n".join(rows)
