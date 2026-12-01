import argparse
import json
import math
import subprocess
import time


FAILURES = {"failed", "stopped", "cancelled", "canceled", "abandoned"}
STABLE_LIVENESS = {"live", "exited"}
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


def question_id(value):
    return (value.strip() or None) if isinstance(value, str) else None


def answered_questions(messages):
    answered = set()
    for message in messages:
        if message["type"] in {"reply", "answer"}:
            payload = message_payload(message)
            for key in ("replyTo", "replyToMessageId", "messageId", "inReplyTo"):
                target = message.get(key) if key != "messageId" else None
                target = question_id(target) or question_id(payload.get(key))
                if target is not None:
                    answered.add(target)
        elif message["type"] in QUESTION_TYPES:
            if message.get("answered") or message_payload(message).get("answered"):
                target = question_id(message["id"])
                if target is not None:
                    answered.add(target)
    return answered


def pending_question(shown, messages):
    answered = answered_questions(messages)
    dispatch = shown["dispatch"]
    worker_handles = (dispatch.get("assigneeHandle"), shown["worker"].get("agentTerminalHandle"))
    for message in messages:
        if message["type"] not in QUESTION_TYPES or question_id(message["id"]) in answered:
            continue
        owner = (message.get("dispatchId") or message.get("dispatch_id")
                 or message_payload(message).get("dispatchId"))
        recipient = message.get("to_handle")
        if owner == dispatch["id"] and not (recipient and recipient in worker_handles):
            return dict(messageId=message["id"], subject=message.get("subject"))

    projection = shown["projection"]
    attention = projection.get("attention") or {}
    categories = {item.lower().replace("-", "_") for item in attention.get("categories", [])}
    if not (attention.get("requiresAction") and categories & QUESTION_ATTENTION):
        attention = {}
    for source in (shown, projection, shown["worker"]):
        observation = source.get("observation") or {}
        for signal in (source.get("waitingOnHuman"), observation.get("agentWait")):
            if not signal:
                continue
            evidence = signal if isinstance(signal, dict) else {}
            message_id = question_id(evidence.get("messageId"))
            if message_id not in answered:
                return dict(messageId=message_id, subject=evidence.get("subject"))
    message_id = question_id(attention.get("messageId"))
    if attention and message_id not in answered:
        return dict(messageId=message_id, subject=attention.get("subject"))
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
            question = pending_question(shown, inbox["messages"])
            if question is not None:
                return finish(3, "pending_ask", **question)
            states = (dispatch["status"], worker["state"], projection["outcome"])
            failure = next((state for state in states if state in FAILURES), None)
            verdict = projection["liveness"]["verdict"]
            if failure:
                return finish(4, "failed", detail=failure)
            if not isinstance(verdict, str) or not verdict:
                raise ValueError("missing liveness verdict")
            if verdict not in STABLE_LIVENESS:
                detail = f"liveness={verdict}"
                anomalies += 1
            else:
                if states == ("completed", "succeeded", "succeeded"):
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
