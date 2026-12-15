"""``conflux go``: one-command, zero-JSON L0 read-only dispatch.

The CLI alone decides lane eligibility: only ``research``/``verify`` roles on a
synthetic low-risk read card may use this lane; write-capable roles and flags
hard-fail with ``lane_upgrade_required``.  A frozen run in ``--cwd`` surfaces
as a non-blocking ``warning=active_frozen_run`` (``warning=stale_frozen_run``
when every blocker is aged with no active worker) via ``check_unfrozen``.
Routing is picked from the local ``policy.json`` + ``preferences.json`` with
``low_cost`` routes preferred, unless an explicit ``--user-directive`` (or
``--authorize-paid`` reason) names an agent/profile/model, which outranks the
billing order; ``disabled`` preferences can never be bypassed and a paid route
is never selectable without an explicit authorization.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from conflux_materialize import DirectiveUnmatched, model_requires_paid, prefixed_task_title, resolve_directive_model, validate_route_catalog

_READONLY_ROLES = ("research", "verify")
_BANNED_FLAGS = ("--write", "--external-write", "--multi", "--resume")
_BILLING_RANK = {"low_cost": 0, "subscription": 1, "paid": 2}
_DIRECTIVE_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._\-\[\]]*")
_DIRECTIVE_WORD_RE = re.compile(r"[a-z0-9]+")


def _lane_upgrade():
    print("reason=lane_upgrade_required", file=sys.stderr)
    return 2


def _directive_tokens(*texts):
    """Lowercase word tokens from explicit user directive / paid reason text."""
    tokens = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        for raw in _DIRECTIVE_TOKEN_RE.findall(text.lower()):
            token = raw.strip(".-")
            if token:
                tokens.add(token)
    return tokens


def _directive_words(value):
    return set(_DIRECTIVE_WORD_RE.findall(str(value).lower()))


def _directive_score(tokens, agent, profile, model):
    """How strongly the explicit directive names this route (0 = unnamed).

    An exact agent/model token is the explicit user pick and outranks the
    billing order; a named model word (e.g. ``opus``) or a non-default
    profile token is a weaker explicit signal.  Free text that names
    nothing (``user asked``) scores 0 everywhere, preserving low-cost order.
    """
    if not tokens:
        return 0
    score = 0
    model_l = str(model).lower()
    if model_l in tokens:
        score = max(score, 100)
    if tokens & _directive_words(model_l):
        score = max(score, 60)
    agent_l = str(agent).lower()
    if agent_l in tokens:
        score = max(score, 80)
    if tokens & _directive_words(agent_l):
        score = max(score, 50)
    profile_l = str(profile).lower()
    if profile_l and profile_l != "default" and profile_l in tokens:
        score = max(score, 40)
    return score


def _frozen_warning_label(cwd):
    """``stale_frozen_run`` when every cwd blocker is aged with no worker."""
    try:
        from conflux_state import _is_stale_run, _runs_snapshot
        runs = _runs_snapshot()
        targets = {str(cwd)}
        try:
            targets.add(str(Path.cwd().resolve()))
        except OSError:
            pass
        blockers = []
        for run in (runs or {}).values():
            if not isinstance(run, dict) or run.get("successor"):
                continue
            if run.get("status") in ("archived", "closed") or any(
                    run.get(flag) is True for flag in ("sealed", "archived", "closed")):
                continue
            ws = run.get("workspace")
            path = ws.get("path") if isinstance(ws, dict) else ws
            if not isinstance(path, str) or path not in targets:
                continue
            nodes = run.get("nodes")
            if not nodes or any(not isinstance(n, dict)
                                or n.get("acceptance") not in ("passed", "waived")
                                for n in nodes.values()):
                blockers.append(run)
        if blockers and all(_is_stale_run(run) for run in blockers):
            return "stale_frozen_run"
    except Exception:
        pass
    return "active_frozen_run"


def _write_spec(data):
    root = Path.home() / ".local/state/conflux/v2"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=root, prefix="go-spec-", suffix=".txt")
    try:
        try:
            os.chmod(name, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return name


def _pick_route(policy_path, prefs, role, user_directive, authorize_paid):
    """Return (route_tuple, route_dict) for the best eligible read-only route."""
    from conflux_adapter import check_channel, match_preference
    from conflux_catalog import load_cache
    from conflux_policy import load_policy
    from conflux_routing import _policy_pool_trust, _pool_billing_tier, agy_ready
    routes, pool_cfg = load_policy(policy_path)
    user_text = user_directive.strip()
    directive = user_text or authorize_paid.strip()
    directive_tokens = _directive_tokens(user_directive, authorize_paid)
    orca_bin = os.environ.get("CONFLUX_ORCA_BIN") or shutil.which("orca") or "orca"
    catalog_cache = load_cache()
    directive_pick = None
    if user_text:
        try:
            directive_pick = resolve_directive_model(
                user_text, routes, catalog=catalog_cache, environment="local", orca_bin=orca_bin)
        except DirectiveUnmatched:
            from conflux_state import Reason
            raise Reason("directive_unmatched") from None
    target_keys = ({tuple(match["route"]) for match in directive_pick["matches"]}
                   if directive_pick else None)
    card = dict(role=role, domain="code", difficulty="M", permission="read", risk="low", tools=[])
    ranked = []
    agy_state = {}
    for route_tuple, item in routes.items():
        if target_keys is not None and route_tuple not in target_keys:
            continue
        agent, profile, model = route_tuple
        ok_cat, resolved_model, _cat_reason = validate_route_catalog(
            agent, model, catalog=catalog_cache, environment="local", orca_bin=orca_bin)
        if not ok_cat:
            continue
        rule = match_preference(prefs, agent, model, None, role, "code",
                                resolved_model) if prefs else None
        tier = rule["tier"] if rule else "normal"
        priority = rule["priority"] if rule else 10
        if tier == "disabled":
            continue
        if tier in ("restricted", "avoid") and not directive:
            continue
        if rule and rule.get("requirePaid") and item["billing"] != "paid":
            continue
        pool_id = item.get("pool") or agent
        tier = _pool_billing_tier(pool_id, routes, pool_cfg)
        paid = (item["billing"] == "paid" or tier in ("paid", "mixed")
                or model_requires_paid(model, resolved_model))
        if paid and not (authorize_paid.strip() or user_directive.strip()):
            continue
        _configured, trusted = _policy_pool_trust(pool_id, {}, routes, pool_cfg)
        candidate = dict(pool=pool_id, poolQualified=bool(trusted))
        ok, _ = check_channel(agent, model, None, None, card, candidate, item,
                              agy_ready, agy_state, user_directive.strip() or None)
        if not ok:
            continue
        # An explicit user pick (agent/profile/model named in the directive)
        # outranks billing order; disabled/paid gates above still apply.
        rank = (-_directive_score(directive_tokens, agent, profile, model),
                _BILLING_RANK.get(item["billing"], 3),
                0 if tier == "preferred" else 1, priority, agent, profile, model)
        ranked.append((rank, route_tuple, item))
    if not ranked:
        return None
    _rank, route_tuple, item = min(ranked, key=lambda entry: entry[0])
    return route_tuple, item


def main_go(argv, ledger_default=None):
    for token in argv:
        if token.partition("=")[0] in _BANNED_FLAGS:
            return _lane_upgrade()
    parser = argparse.ArgumentParser(prog="conflux go", allow_abbrev=False)
    parser.add_argument("--role", required=True,
                        help="readonly lane role: research|verify (anything else needs lane upgrade)")
    parser.add_argument("--spec-file", type=Path)
    parser.add_argument("--spec-stdin", action="store_true")
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--task-title", default="Conflux go")
    parser.add_argument("--user-directive", default="")
    parser.add_argument("--authorize-paid", default="")
    parser.add_argument("--ledger", type=Path, default=ledger_default)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.role not in _READONLY_ROLES:
        return _lane_upgrade()
    if bool(args.spec_file) == bool(args.spec_stdin):
        parser.error("reason=invalid_field:spec")
    try:
        cwd = args.cwd.resolve(strict=True)
    except OSError:
        parser.error("reason=invalid_field:cwd")
    if not cwd.is_dir():
        parser.error("reason=invalid_field:cwd")
    from conflux_adapter import check_unfrozen, load_preferences
    try:
        check_unfrozen(cwd)
    except ValueError as error:
        print(f"warning={_frozen_warning_label(cwd)}: {error}", file=sys.stderr)
    policy_path = Path(os.environ.get("CONFLUX_POLICY")
                       or Path.home() / ".config/conflux/policy.json")
    try:
        prefs = load_preferences()
    except Exception as error:
        parser.error(f"cannot validate dispatch: {error}")
    try:
        picked = _pick_route(policy_path, prefs, args.role,
                             args.user_directive, args.authorize_paid)
    except Exception as error:
        from conflux_state import _fix_hint, reason
        if reason(error) == "directive_unmatched":
            print("reason=directive_unmatched", file=sys.stderr)
            fix = _fix_hint("directive_unmatched")
            if fix:
                print(fix, file=sys.stderr)
            return 2
        if isinstance(error, (OSError, ValueError)):
            parser.error(f"cannot load policy: {error}")
        raise
    if picked is None:
        print("reason=no_eligible_candidate", file=sys.stderr)
        return 2
    (_agent, _profile, model), route = picked
    agent = route["agent"]
    cleanup = None
    if args.spec_stdin:
        data = sys.stdin.buffer.read(4097)
        if len(data) > 4096:
            print("reason=invalid_field:spec", file=sys.stderr)
            return 2
        try:
            spec_path = _write_spec(data)
        except OSError as error:
            print(error, file=sys.stderr)
            return 126
        cleanup = spec_path
    else:
        try:
            spec_path = str(args.spec_file.resolve(strict=True))
        except OSError:
            parser.error("reason=invalid_field:spec")
    try:
        if args.dry_run:
            print(json.dumps(dict(dispatchId=None, taskId=None, agent=agent, model=model,
                                   role=args.role, cwd=str(cwd), dryRun=True)))
            return 0
        binary = str(Path(os.environ.get("CONFLUX_ORCA_BIN", "")).absolute()) \
            if os.environ.get("CONFLUX_ORCA_BIN") and os.path.dirname(os.environ["CONFLUX_ORCA_BIN"]) \
            else (os.environ.get("CONFLUX_ORCA_BIN") or shutil.which("orca") or "orca")
        command = [binary, "orchestration", "worker-start", "--agent", agent]
        if model != "default":
            command += ["--model", model]
        command += ["--task-title", prefixed_task_title(args.role, args.task_title),
                    "--spec-file", spec_path, "--environment", "local", "--json"]
        try:
            result = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=90)
        except OSError as error:
            print(error, file=sys.stderr)
            return 127 if isinstance(error, FileNotFoundError) else 126
        if result.returncode != 0:
            sys.stdout.write(result.stdout or "")
            sys.stderr.write(result.stderr or "")
            return result.returncode if result.returncode >= 0 else 128 - result.returncode
        ledger = args.ledger or Path(os.environ.get("CONFLUX_LEDGER")
                                     or Path.home() / ".local/state/conflux/ledger.jsonl")
        try:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            from conflux import append_receipt
            from conflux_usage import utc
            append_receipt(ledger.absolute(), result.stdout, utc(None), route)
        except Exception as error:
            print(f"cannot append ledger: {error}", file=sys.stderr)
        try:
            payload = json.loads(result.stdout or "")
        except ValueError:
            payload = {}
        sources = [payload, payload.get("result") if isinstance(payload, dict) else None]
        dispatch_id = next((src["dispatchId"] for src in sources
                            if isinstance(src, dict) and isinstance(src.get("dispatchId"), str)
                            and src["dispatchId"].strip()), None)
        task_id = next((src["taskId"] for src in sources
                        if isinstance(src, dict) and isinstance(src.get("taskId"), str)
                        and src["taskId"].strip()), None) or dispatch_id
        if dispatch_id is None:
            print("reason=invalid_launch_receipt", file=sys.stderr)
            return 2
        print(json.dumps(dict(dispatchId=dispatch_id, taskId=task_id, agent=agent, model=model,
                               role=args.role, cwd=str(cwd), dryRun=False)))
        return 0
    finally:
        if cleanup is not None:
            Path(cleanup).unlink(missing_ok=True)
