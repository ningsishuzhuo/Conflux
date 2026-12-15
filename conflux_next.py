"""``conflux v2 next``: sync in-flight ctx_ receipts, then dispatch ready DAG nodes.

Sync comes from the M4 pull path (``_next_sync`` persists derived receipts, never
auto-accepts); dispatch goes through the existing managed ``execute("dispatch")``
so M2 session fencing, M3 trusted-pool filling, cooldown markers and spec-hash
checks all stay in force.  Pool balances are never fabricated here: when the
request omits ``pools`` the managed dispatch backfills them from the trusted
local measurements, exactly as a hand-written dispatch request would.
"""
import os
import tempfile
from pathlib import Path

from conflux_state import _fix_hint, _runs_snapshot, Reason, execute, identity, ready_nodes, reason, require


def _failed_fix(code):
    return _fix_hint(code) or ("fix=inspect reason= and fix eligibility/owner/pools, "
                               "then retry conflux v2 next; do not re-freeze")


def _state_dir():
    return Path.home() / ".local/state/conflux/v2"


def _write_spec(data):
    """Land spec bytes in the state directory with 0600 permissions."""
    root = _state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=root, prefix="next-spec-", suffix=".txt")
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


def _auto_spec(node_id, card):
    lines = [f"# {node_id} ({card.get('role') or ''})",
             f"goal: {card.get('goal') or ''}",
             f"inputs: {card.get('inputs') or ''}",
             f"output: {card.get('output') or ''}",
             f"evidence: {card.get('evidence') or ''}"]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _resolve_spec(value):
    require(isinstance(value, str) and value.strip(), "invalid_field:spec")
    return str(Path(value).resolve(strict=True))


def _load_run(q):
    scope = identity(q)
    matches = [s for s in _runs_snapshot().values()
               if isinstance(s, dict) and s.get("scope") == scope and s.get("run") == q.get("run")]
    require(len(matches) == 1, "missing_field:run")
    return matches[0]


def run_next(q, spec_bytes=None):
    """Sync, compute ready nodes, dispatch them (unless dry-run). Returns (result, rc)."""
    require(isinstance(q, dict), "invalid_json")
    require(not (q.get("specStdin") and spec_bytes is None), "invalid_field:spec")
    key = {field: q.get(field) for field in ("project", "task", "run")}
    synced = execute("_next_sync", dict(key))["synced"]
    state = _load_run(q)
    ready = ready_nodes(state)
    node = q.get("node")
    if node is not None:
        require(isinstance(node, str) and node in ready,
                f"node_not_ready:{node}" if isinstance(node, str) else "invalid_field:node")
        targets = [node]
    else:
        targets = list(ready)
    if q.get("dryRun") is True:
        return dict(ready=ready, synced=list(synced), dispatched=[]), 0
    temps = []
    shared = None
    try:
        if spec_bytes is not None:
            shared = _write_spec(spec_bytes)
            temps.append(shared)
        elif q.get("spec"):
            try:
                shared = _resolve_spec(q["spec"])
            except (OSError, ValueError, TypeError):
                raise Reason("invalid_field:spec") from None
    except BaseException:
        for path in temps:
            Path(path).unlink(missing_ok=True)
        raise
    dispatched, failed = [], []
    try:
        for node_id in targets:
            card = (state.get("nodes") or {}).get(node_id, {}).get("card", {})
            spec_path = shared
            if spec_path is None:
                spec_path = _write_spec(_auto_spec(node_id, card))
                temps.append(spec_path)
            request = dict(key, owner=state.get("owner"), node=node_id, action=card.get("role"),
                           target=f"{key['run']}-{node_id}-auto", authorized=True, spec=spec_path)
            if q.get("userDirective"):
                request["userDirective"] = q["userDirective"]
            try:
                launched = execute("dispatch", request)
            except Exception as exc:  # per-node failure never retries the external write
                code = reason(exc)
                failed.append(dict(node=node_id, reason=code, fix=_failed_fix(code)))
                continue
            dispatched.append(dict(node=node_id, attempt=launched.get("attempt"),
                                   dispatch=launched.get("dispatch"),
                                   agent=launched.get("agent"), model=launched.get("model")))
    finally:
        for path in temps:
            Path(path).unlink(missing_ok=True)
    result = dict(ready=ready, synced=list(synced), dispatched=dispatched)
    if failed:
        result["failed"] = failed
    return result, (1 if failed else 0)
