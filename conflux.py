import argparse
from concurrent.futures import Future, FIRST_EXCEPTION, wait as wait_futures
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Thread


from conflux_handoff import exclusive_lock, handoff
from conflux_usage import DATA_ERRORS, ledger_rows, usage, utc
from conflux_wait import wait
from conflux_token_gate import token_gate, windows_sources, add_source_arguments


from conflux_policy import ROUTE_KEY, load_policy, load_routes
from conflux_materialize import route_requires_paid

BLOCKED = {"--agent", "--profile", "--model", "--cwd", "--run", "--node", "--epoch", "--version", "--owner", "--task-id", "--dispatch-id", "--preferences", "--billing", "--paid", "--route"}


def append_receipt(path, output, now, route):
    try:
        receipt = json.loads(output)
    except ValueError:
        receipt = {}
    sources = (receipt, receipt.get("result")) if isinstance(receipt, dict) else ()
    key = next((item["dispatchId"] for item in sources if isinstance(item, dict)
                and isinstance(item.get("dispatchId"), str) and item["dispatchId"].strip()), None)
    if key is None:
        print("\nwarning: Orca receipt has no dispatchId", file=sys.stderr)
        return
    row = dict(ts=now.isoformat().replace("+00:00", "Z"), dispatch_id=key,
               **{field: route[field] for field in (*ROUTE_KEY, "billing")})
    with exclusive_lock(path.with_name(path.name + ".lock")):
        if any(existing["dispatch_id"] == key for existing in ledger_rows(path)):
            return
        with path.open("a+b") as ledger:
            if ledger.tell():
                ledger.seek(-1, 2)
            prefix = b"\n" if ledger.read(1) not in (b"", b"\n") else b""
            ledger.write(prefix + (json.dumps(row) + "\n").encode("utf-8"))


def user_path(variable, suffix):
    return Path(os.environ.get(variable) or Path(os.environ["USERPROFILE"]) / suffix)


def relay_output(source, destination, record=False):
    marker = b"no_active_sender_terminal"
    receipt = bytearray()
    tail, found = b"", False
    with source:
        while chunk := source.read1(65536):
            destination.write(chunk)
            destination.flush()
            if record:
                receipt.extend(chunk)
            found = found or marker in tail + chunk
            tail = (tail + chunk)[1 - len(marker):]
    return bytes(receipt), found, bool(tail and not tail.endswith(b"\n"))


def start_relay(source, destination, record):
    result = Future()

    def copy():
        try:
            result.set_result(relay_output(source, destination, record))
        except BaseException as error:
            result.set_exception(error)

    Thread(target=copy, daemon=True).start()
    return result


def run_dispatch(command, cwd, has_ledger, diagnose_sender):
    if not diagnose_sender:
        result = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE if has_ledger else None)
        if result.stdout is not None:
            sys.stdout.buffer.write(result.stdout)
            sys.stdout.buffer.flush()
        return result.returncode, result.stdout

    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            stdout = start_relay(process.stdout, sys.stdout.buffer, has_ledger)
            stderr = start_relay(process.stderr, sys.stderr.buffer, False)
            completed, _ = wait_futures((stdout, stderr), return_when=FIRST_EXCEPTION)
            for future in completed:
                future.result()
            receipt, stdout_matched, _ = stdout.result()
            _, stderr_matched, needs_newline = stderr.result()
            status = process.wait()
        except BaseException as error:
            process.kill()
            process.wait()
            if isinstance(error, KeyboardInterrupt):
                # Bypass stream finalization while a relay may hold a stream lock.
                if os.name != "nt":
                    signal.signal(signal.SIGINT, signal.SIG_DFL)
                    os.kill(os.getpid(), signal.SIGINT)
                os._exit(130)
            # Even reporting to stderr can block behind a stalled relay.
            diagnostic = Thread(target=print, args=(error,),
                                kwargs={"file": sys.stderr, "flush": True}, daemon=True)
            try:
                diagnostic.start()
                diagnostic.join(timeout=0.2)
            finally:
                os._exit(126)
    if status and (stdout_matched or stderr_matched):
        if needs_newline:
            print(file=sys.stderr)
        print('For an external client, run orca terminal create --worktree path:<dir> --title "conflux-coord" '
              "--environment local --json and pass --from <handle> after -- (see conflux-dispatch).",
              file=sys.stderr)
    return status, receipt


def main(argv):
    if windows_wrapper := argv[:1] == ["--windows-wrapper"]:
        argv = argv[1:]
    ledger = user_path("CONFLUX_LEDGER", ".local/state/conflux/ledger.jsonl") if windows_wrapper and argv[:1] in (["usage"], ["dispatch"]) else None
    if argv[:1] == ["go"]:
        from conflux_go import main_go
        return main_go(argv[1:], ledger)
    if argv[:1] == ["usage"]:
        return usage(argv[1:], ledger, windows_wrapper, load_routes)
    if argv[:1] == ["v2"]:
        from conflux_state import main_v2
        return main_v2(argv[1:])
    if argv[:1] == ["handoff"]: return handoff(argv[1:])
    if argv[:1] == ["wait"]: return wait(argv[1:])
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("command", choices=("dispatch",))
    parser.add_argument("--policy", required=not (windows_wrapper and argv[:1] == ["dispatch"]), type=Path)
    for field in ROUTE_KEY:
        parser.add_argument(f"--{field}", required=True)
    parser.add_argument("--cwd", required=True, type=Path)
    parser.add_argument("--authorize-paid", default="")
    parser.add_argument("--user-directive", default="")
    parser.add_argument("--orca-bin", default="orca")
    parser.add_argument("--ledger", type=Path, default=ledger)
    parser.add_argument("--now")
    add_source_arguments(parser)

    separator = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:separator])
    windows_sources(args, strict=True)
    if args.agent == "antigravity" and args.ledger is None:
        parser.error("antigravity requires --ledger")
    try:
        routes, pools = load_policy(args.policy or user_path("CONFLUX_POLICY", ".config/conflux/policy.json"))
    except (OSError, ValueError) as error:
        parser.error(f"cannot load policy: {error}")
    route = routes.get((args.agent, args.profile, args.model))
    if route is None:
        parser.error("unknown policy route")
    paid = route_requires_paid(args.agent, args.model, route["billing"], route.get("pool") or args.agent, routes, pools)
    directive = args.user_directive.strip() or args.authorize_paid.strip()
    if paid and not directive:
        parser.error("paid route requires --authorize-paid or --user-directive with a nonblank reason")
    try:
        from conflux_adapter import load_preferences, check_unfrozen, match_unfrozen_preference
        from conflux_materialize import validate_route_catalog
        ok, resolved, why = validate_route_catalog(args.agent, args.model)
        if not ok:
            raise ValueError(f"catalog_unavailable: {why or 'catalog_unavailable'}")
        check_unfrozen(args.cwd, user_directive=directive or None)
        prefs = load_preferences()
        matched = match_unfrozen_preference(prefs, args.agent, args.model, resolved)
        if matched and (matched["tier"] == "disabled" or (
                not directive and matched["tier"] in ("restricted", "avoid"))):
            parser.error("route blocked by local preferences")
        if matched and matched.get("requirePaid") and route["billing"] != "paid":
            parser.error("route requires paid policy")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(f"cannot validate dispatch: {error}")
    if not args.cwd.is_dir():
        parser.error("--cwd must be an existing directory")
    for token in (native := argv[separator + 1:]):
        if (flag := token.partition("=")[0]) in BLOCKED:
            parser.error(f"Orca arguments cannot override {flag}")

    ledger = args.ledger.resolve() if args.ledger is not None else None
    if args.agent == "antigravity" and not directive:
        try:
            if not token_gate(args.agy_brain_dir, args.agy_log_dir, args.codex_sessions_dir, utc(args.now), utc, args.now is None)["agy_allowed_next"]:
                parser.error("antigravity exceeds the 5-hour token gate")
        except DATA_ERRORS as error:
            parser.error(f"cannot read token gate: {error}")
    if ledger is not None:
        try:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with exclusive_lock(ledger.with_name(ledger.name + ".lock")):
                pass
            if ledger.exists():
                with ledger.open("a+b"):
                    pass
        except DATA_ERRORS as error:
            parser.error(f"cannot write ledger: {error}")
    binary = str(Path(args.orca_bin).absolute()) if os.path.dirname(args.orca_bin) else args.orca_bin
    command = [binary, "orchestration", "worker-start", "--agent", args.agent, *([] if args.model == "default" else ["--model", args.model]), *native]
    command += ["--keep-open"] if route["keep_open_default"] and "--keep-open" not in native else []
    diagnose_sender = not any(token.partition("=")[0] == "--from" for token in native)
    try:
        status, receipt = run_dispatch(command, args.cwd, ledger is not None, diagnose_sender)
    except OSError as error:
        print(error, file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126
    if ledger is not None and status == 0:
        try:
            append_receipt(ledger, receipt, utc(args.now), route)
        except DATA_ERRORS as error:
            print(f"cannot append ledger: {error}", file=sys.stderr)
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
