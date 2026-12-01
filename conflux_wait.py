import argparse
import json
import math
import subprocess
import time


FAILURES = {"failed", "stopped", "cancelled", "canceled", "abandoned"}
TRANSIENT = {"unverifiable", "lost"}
QUESTION_TYPES = {"question", "ask"}
QUESTION_ATTENTION = {"question", "ask", "pending_question", "pending_ask",
                      "awaiting_reply", "awaiting_answer", "waiting_for_reply"}


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite positive number of seconds")
    return seconds


def identifier(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a nonblank identifier")
    return value


def query(environment, operation, selector, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("wait deadline reached")
    completed = subprocess.run(
        ["orca", "orchestration", operation, "--environment", environment,
         *selector, "--full", "--json"], capture_output=True, text=True, timeout=remaining,
    )
    if completed.returncode:
        raise ValueError(completed.stderr.strip() or f"{operation} exited {completed.returncode}")
    return json.loads(completed.stdout)["result"]


def message_payload(message):
    payload = message.get("payload")
    if isinstance(payload, str) and payload.lstrip().startswith("{"):
        payload = json.loads(payload)
    return payload if isinstance(payload, dict) else {}


def pending_question(messages, dispatch, worker):
    worker_handles = (dispatch.get("assigneeHandle"), worker.get("agentTerminalHandle"))
    replied = set()
    for message in messages:
        if message["type"] in {"reply", "answer"}:
            payload = message_payload(message)
            replied.update(payload.get(key) for key in
                           ("replyTo", "replyToMessageId", "messageId", "inReplyTo"))
    for message in messages:
        if message["type"] not in QUESTION_TYPES or message["id"] in replied:
            continue
        payload = message_payload(message)
        recipient = message.get("to_handle")
        if (recipient and recipient in worker_handles) or message.get("answered") or payload.get("answered"):
            continue
        owner = payload.get("dispatchId") or message.get("dispatch_id")
        if owner is not None:
            matches = owner == dispatch["id"]
        else:
            sender = message.get("from_handle")
            matches = bool(sender) and sender in worker_handles
        if matches:
            return dict(messageId=message["id"], subject=message.get("subject"))
    return None


def wait(argv):
    parser = argparse.ArgumentParser(prog="conflux wait", allow_abbrev=False)
    parser.add_argument("--dispatch", required=True, type=identifier)
    parser.add_argument("--run", type=identifier)
    parser.add_argument("--environment", default="local", type=identifier)
    parser.add_argument("--interval", type=positive_seconds, default=5)
    parser.add_argument("--timeout", type=positive_seconds, default=1800)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    def finish(code, status, **details):
        result = dict(dispatchId=args.dispatch, status=status, **details)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            summary = " ".join(f"{key}={value}" for key, value in details.items()
                               if value is not None)
            print(f"{args.dispatch}: {status} {summary}".rstrip())
        return code

    deadline = time.monotonic() + args.timeout
    anomalies = 0
    while time.monotonic() < deadline:
        try:
            shown = query(args.environment, "worker-show",
                          ("--dispatch", args.dispatch), deadline)
            dispatch, worker, projection = (shown[key] for key in
                                            ("dispatch", "worker", "projection"))
            run = dispatch["runId"]
            if args.run and args.run != run:
                return finish(2, "invalid_run", detail=f"dispatch belongs to {run}")
            inbox = query(args.environment, "inbox", ("--run", run), deadline)
            if time.monotonic() >= deadline:
                break
            question = pending_question(inbox["messages"], dispatch, worker)
            if question is not None:
                return finish(3, "pending_ask", **question)
            attention = projection["attention"]
            categories = {item.lower().replace("-", "_") for item in attention["categories"]}
            if attention["requiresAction"] and categories & QUESTION_ATTENTION:
                return finish(3, "pending_ask", messageId=attention.get("messageId"),
                              subject=attention.get("subject"))
            states = (dispatch["status"], worker["state"], projection["outcome"])
            failure = next((state for state in states if state in FAILURES), None)
            verdict = projection["liveness"]["verdict"]
            if failure:
                return finish(4, "failed", detail=failure)
            if not isinstance(verdict, str) or not verdict:
                raise ValueError("missing liveness verdict")
            if verdict in TRANSIENT:
                detail = f"liveness={verdict}"
                anomalies += 1
            else:
                if (dispatch["status"] == "completed"
                        and projection["outcome"] == "succeeded" and verdict != "live"):
                    return finish(0, "succeeded")
                anomalies = 0
        except FileNotFoundError:
            return finish(2, "orca_not_found")
        except (TimeoutError, subprocess.TimeoutExpired):
            break
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            detail = str(error)
            anomalies += 1
        if anomalies >= 3:
            return finish(4, "query_failed", detail=detail)
        time.sleep(max(0, min(args.interval, deadline - time.monotonic())))
    return finish(124, "timeout")
