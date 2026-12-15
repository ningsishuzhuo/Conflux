"""``conflux v2 quick``: L1 single-write lane, zero hand-written JSON.

The lane assembles a standard V2.3 freeze (current ``ownerSession`` binding,
real cwd workspace, one ``make`` node plus one independent ``review`` node
sharing the freeze budget/qualifications) and lands it through the existing
``execute("freeze", ...)`` path, so session fencing, workspace binding and
static qualification preflight all stay in force.  Only ``make`` is
auto-dispatched (via ``run_next``); the independent ``review`` node is left
for the next ``v2 next`` once ``make`` has finished, preserving review/write
separation and sourced (N1) accept.

Hard lane gates (no state is written on rejection):
- explicit confirmation is mandatory (``--confirmed`` or JSON
  ``confirmed: true``), otherwise ``missing_field:confirmed``;
- external-write / operate / multi-node / resume shapes, and goals naming an
  external-write operation, fail with ``lane_upgrade_required`` -- those
  shapes must use a hand-written full V2 freeze instead.
"""
import json
import os
import re
import sys
import uuid
from pathlib import Path

from conflux_policy import unique_fields
from conflux_state import Reason, _label_field, _line_field, _read_v2_input, execute, label, line, require

_EXTERNAL_RE = re.compile(
    r"git\s+push|(?<![A-Za-z0-9_-])(?:push|deploy(?:\s+to\s+production)?|production|operate|kubectl|terraform\s+apply)(?![A-Za-z0-9_-])"
    r"|外写|远程写入|推到远端|推送到远端|部署到(?:生产环境|线上环境)|部署到|上线|生产环境|线上环境", re.I)
_NEGATION_RE = re.compile(
    r"(?:不要|禁止|严禁|切勿|不得|勿|do\s+not|don['’]?t|never)\s*(?:执行|进行|做)?\s*$", re.I)


def _external_hit(goal):
    """True when an external-write term is not directly preceded by a prohibition."""
    for match in _EXTERNAL_RE.finditer(goal):
        start = max(goal.rfind(sep, 0, match.start()) for sep in "，。；、,;:") + 1
        if not _NEGATION_RE.search(goal[start:match.start()]):
            return True
    return False


def _lane_check(q, args):
    """Refuse every shape that belongs to a wider lane than single local write."""
    if (getattr(args, "external_write", False) or getattr(args, "operate", False)
            or getattr(args, "multi", False) or getattr(args, "resume", False)
            or (getattr(args, "nodes", None) is not None and args.nodes > 1)):
        raise Reason("lane_upgrade_required")
    for key in ("externalWrite", "external_write", "operate", "multi", "resume"):
        require(not q.get(key), "lane_upgrade_required")
    nodes = q.get("nodes")
    if isinstance(nodes, int) and nodes > 1:
        raise Reason("lane_upgrade_required")
    if isinstance(nodes, (dict, list)) and len(nodes) > 1:
        raise Reason("lane_upgrade_required")
    if q.get("role") == "operate" or q.get("action") == "operate":
        raise Reason("lane_upgrade_required")
    goal = q.get("goal")
    if isinstance(goal, str) and _external_hit(goal):
        raise Reason("lane_upgrade_required")


def _policy_gate():
    """Generate freeze budget+qualifications from the local policy (no fabrication).

    Paid routes are excluded (a grant ceremony is a lane upgrade) and paid
    pools are never opened by this lane.  Budget opening is tiered by
    measurement: policy-trusted low-cost/unmetered pools (the ``dsh``
    default pool included) open without a snapshot, while a subscription
    pool opens only with a complete trusted measurement snapshot
    (balance/closing/expires) -- an unmeasured subscription pool would
    otherwise sit in the freeze budget and block L1 dispatch instead of
    falling back to the eligible unmetered pool.  Subscription routes stay
    in qualifications even when their token gate is only decidable at
    dispatch (``check_channel`` hard-blocks there); the antigravity pool is
    not auto-opened in budget since an unmeasured pool hard-fails dispatch
    before the token gate — explicit budget+measurement re-enables it.
    """
    from conflux_policy import load_policy
    from conflux_routing import _policy_pool_trust, _pool_billing_tier, _trusted_measurements
    path = Path(os.environ.get("CONFLUX_POLICY") or Path.home() / ".config/conflux/policy.json")
    try:
        routes, pool_cfg = load_policy(path)
    except Exception:
        return {"main": 100}, []
    try:
        measurements = _trusted_measurements()
    except Exception:
        measurements = {}
    pools, quals = {}, []
    for route in sorted(routes):
        item = routes[route]
        if item.get("billing") == "paid":
            continue
        pool = item.get("pool") or route[0]
        trusted = _policy_pool_trust(pool, {}, routes, pool_cfg)[1]
        snap = measurements.get(pool) or {}
        measured = all(snap.get(f) is not None for f in ("balance", "closing", "expires"))
        mixed = _pool_billing_tier(pool, routes, pool_cfg) in ("paid", "mixed")
        if route[0] != "antigravity" and not mixed and (trusted or item.get("billing") == "low_cost" or measured):
            pools.setdefault(pool, 100)
        base = dict(route=list(route), tools=[], allowed=True, available=True, local=True,
                    pool=pool, channel=pool, poolQualified=trusted,
                    cost=1, seconds=60, quality=1)
        quals.append(dict(base, ability=["make", "code", "M"],
                          permissions=["read", "write"], risks=["low", "medium"]))
        quals.append(dict(base, ability=["review", "code", "M"],
                          permissions=["read"], risks=["low", "medium"], independent=True))
    if not pools:
        return {"main": 100}, []
    return pools, quals


def _quick_cards(goal, accept):
    make = dict(goal=goal, inputs="本地工作区当前目录", output="满足目标的代码改动",
                evidence=f"验收命令通过: {accept}", risk="low", permission="write",
                deps=[], role="make", domain="code", difficulty="M", tools=[])
    review = dict(goal=f"独立审查 make 节点产出，验收命令: {accept}",
                  inputs="make 节点产出与验收命令输出", output="审查结论",
                  evidence="VERDICT: APPROVE 或 VERDICT: REQUEST_CHANGES",
                  risk="low", permission="read", deps=["make"], role="review",
                  domain="code", difficulty="M", tools=[], independent=True,
                  reviewOf="make", unlock="receipt")
    return {"make": make, "review": review}


def _review_pool_warning(budget, quals):
    """Guidance when the quick review node has no dispatchable non-dsh pool."""
    pools = budget if isinstance(budget, dict) else {}
    capable = [
        c for c in (quals or [])
        if isinstance(c, dict) and isinstance(c.get("ability"), list) and c["ability"]
        and c["ability"][0] == "review" and c.get("independent") is True
        and c.get("pool") in pools and isinstance(c.get("route"), list) and c["route"]
        and c["route"][0] != "dsh"
    ]
    if capable:
        return None
    return ("review_pool_missing:review 节点需要非 dsh 的独立审查池；"
            "请为 review 配置受信或已测量预算（如 conflux usage --collect-measurement <pool>=...），"
            "或改用完整 conflux v2 freeze 显式给出 review 池预算")


def build_freeze(q):
    """Validate the quick request fields and assemble a standard freeze payload."""
    require(q.get("confirmed") is True, "missing_field:confirmed")
    project = _label_field(q, "project")
    task = _label_field(q, "task")
    goal = _line_field(q, "goal")
    accept = q.get("accept") or q.get("acceptCommand")
    accept = line(accept, "invalid_field:accept") if accept else None
    require(accept is not None, "missing_field:accept")
    run = q.get("run") or ("quick-" + uuid.uuid4().hex[:12])
    label(run, "invalid_field:run")
    budget, quals = q.get("budget"), q.get("qualifications")
    gen_budget, gen_quals = _policy_gate()
    if budget is None:
        budget = gen_budget
    if quals is None:
        quals = ([c for c in gen_quals if c.get("pool") in budget]
                 if isinstance(budget, dict) else gen_quals)
    freeze = dict(project=project, task=task, run=run, confirmed=True,
                  contract=f"{goal}；验收: {accept}",
                  title=" ".join(goal.split())[:80] or task, next="make",
                  decisions=[], budget=budget, qualifications=quals,
                  nodes=_quick_cards(goal, accept))
    review_warning = _review_pool_warning(budget, quals)
    if review_warning:
        freeze["warnings"] = [review_warning]
    if q.get("owner"):
        freeze["owner"] = label(q["owner"], "invalid_field:owner")
    if isinstance(budget, dict) and len(budget) == 1:
        freeze["coordPool"] = next(iter(budget))
    return freeze


def _cli_mode(args):
    fields = ("project", "task", "run", "goal", "accept", "spec_file", "user_directive")
    return (any(getattr(args, a, None) for a in fields)
            or getattr(args, "confirmed", False) or getattr(args, "spec_stdin", False)
            or getattr(args, "dry_run", False))


def _assemble(args):
    """Merge --input JSON (if any) with CLI flags (CLI wins); read stdin spec once."""
    q, spec_bytes = {}, None
    if getattr(args, "spec_stdin", False) and str(getattr(args, "input", None)) == "-":
        raise Reason("invalid_field:spec")
    if getattr(args, "input", None) is not None:
        raw = _read_v2_input(args.input)
        try:
            q = json.loads(raw, object_pairs_hook=unique_fields)
        except (ValueError, TypeError) as exc:
            raise Reason("invalid_json") from exc
        require(isinstance(q, dict), "invalid_json")
    elif not _cli_mode(args):
        raw = _read_v2_input(None)
        try:
            q = json.loads(raw, object_pairs_hook=unique_fields)
        except (ValueError, TypeError) as exc:
            raise Reason("invalid_json") from exc
        require(isinstance(q, dict), "invalid_json")
    for key, value in (("project", args.project), ("task", args.task), ("run", args.run),
                       ("goal", getattr(args, "goal", None)),
                       ("accept", getattr(args, "accept", None)),
                       ("userDirective", args.user_directive)):
        if value is not None:
            q[key] = value
    if getattr(args, "confirmed", False):
        q["confirmed"] = True
    if getattr(args, "dry_run", False):
        q["dryRun"] = True
    if getattr(args, "spec_file", None) is not None and getattr(args, "spec_stdin", False):
        raise Reason("invalid_field:spec")
    if getattr(args, "spec_stdin", False) or q.get("specStdin"):
        spec_bytes = _read_spec_bytes(args)
        q["specStdin"] = True
    elif getattr(args, "spec_file", None) is not None:
        q["spec"] = str(args.spec_file)
    return q, spec_bytes


def _read_spec_bytes(args):
    require(str(getattr(args, "input", "")) != "-", "invalid_field:spec")
    data = sys.stdin.buffer.read(4097)
    require(len(data) <= 4096, "invalid_field:spec")
    return data


def run_quick(args):
    """Freeze a quick run and (unless dry-run) auto-dispatch its make node."""
    q, spec_bytes = _assemble(args)
    _lane_check(q, args)
    freeze = build_freeze(q)
    if spec_bytes is None and q.get("spec"):
        try:
            Path(q["spec"]).resolve(strict=True)
        except OSError:
            raise Reason("invalid_field:spec") from None
    result = execute("freeze", freeze)
    out = dict(run=freeze["run"], project=freeze["project"], task=freeze["task"],
               nodes=list(freeze["nodes"]), version=result.get("version"),
               dryRun=bool(q.get("dryRun")), dispatched=[])
    warnings = list(freeze.get("warnings") or []) + list(result.get("warnings") or [])
    if warnings:
        out["warnings"] = list(dict.fromkeys(warnings))
    if q.get("dryRun"):
        return out, 0
    from conflux_next import run_next
    nxt = dict(project=freeze["project"], task=freeze["task"], run=freeze["run"],
               node="make")
    if spec_bytes is not None:
        nxt["specStdin"] = True
    elif q.get("spec"):
        nxt["spec"] = q["spec"]
    if q.get("userDirective"):
        nxt["userDirective"] = q["userDirective"]
    nxt_result, rc = run_next(nxt, spec_bytes)
    out["dispatched"] = nxt_result.get("dispatched", [])
    out["ready"] = nxt_result.get("ready", [])
    if nxt_result.get("failed"):
        out["failed"] = nxt_result["failed"]
    return out, rc
