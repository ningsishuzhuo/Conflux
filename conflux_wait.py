import argparse
import json
import math
import subprocess
import time


FAILURES = {"failed", "stopped", "cancelled", "canceled", "abandoned"}
STABLE_LIVENESS = {"live", "exited"}
QUESTION_TYPES = {"question", "ask"}
QUESTION_ATTENTION = QUESTION_TYPES | {"pending_question", "pending_ask", "awaiting_reply", "awaiting_answer", "waiting_for_reply"}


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
    flags = () if operation == "worker-read" else ("--full",)
    command = ["orca", "orchestration", operation, "--environment", environment, *selector, *flags, "--json"]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=remaining)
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
                target = None if key == "messageId" else question_id(message.get(key))
                answered.add(target or question_id(payload.get(key)))
        elif message["type"] in QUESTION_TYPES and (message.get("answered") or message_payload(message).get("answered")):
            answered.add(question_id(message["id"]))
    answered.discard(None)
    return answered


def pending_question(shown, messages):
    answered = answered_questions(messages)
    dispatch = shown["dispatch"]
    worker_handles = (dispatch.get("assigneeHandle"), shown["worker"].get("agentTerminalHandle"))
    for message in messages:
        if message["type"] not in QUESTION_TYPES or question_id(message["id"]) in answered:
            continue
        owner = message.get("dispatchId") or message.get("dispatch_id") or message_payload(message).get("dispatchId")
        recipient = message.get("to_handle")
        if owner == dispatch["id"] and not (recipient and recipient in worker_handles):
            return dict(messageId=message["id"], subject=message.get("subject"))

    projection = shown["projection"]
    attention = projection.get("attention") or {}
    categories = {item.lower().replace("-", "_") for item in attention.get("categories", [])}
    attention = attention if attention.get("requiresAction") and categories & QUESTION_ATTENTION else {}
    signals = [signal for source in (shown, projection, shown["worker"])
               for signal in (source.get("waitingOnHuman"), (source.get("observation") or {}).get("agentWait"))]
    for signal in filter(None, [*signals, attention]):
        evidence = signal if isinstance(signal, dict) else {}
        message_id = question_id(evidence.get("messageId"))
        if message_id not in answered:
            return dict(messageId=message_id, subject=evidence.get("subject"))


def transcript_failure(environment, selector, deadline):
    try:
        result = query(environment, "worker-read", (*selector, "--source", "transcript", "--limit", "10"), deadline)
        for message in (item for item in result["transcript"]["messages"] if isinstance(item, dict)):
            blocks = message.get("blocks")
            for block in blocks if isinstance(blocks, (list, tuple)) else ():
                if not isinstance(block, dict) or not isinstance(frame := block.get("providerFrame"), dict):
                    continue
                if not isinstance(payload := frame.get("payload"), dict):
                    continue
                head = payload.get("head")
                try:
                    head = json.loads(head) if isinstance(head, str) else head
                except ValueError:
                    continue
                if not isinstance(head, dict) or head.get("is_error") is not True:
                    continue
                status = head.get("api_error_status")
                if head.get("terminal_reason") == "api_error" or (type(status) is int and status >= 400):
                    return f"api_error:{status}" if type(status) is int else "api_error:unknown"
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError):
        return None


def wait(argv):
    parser = argparse.ArgumentParser(prog="conflux wait", allow_abbrev=False)
    parser.add_argument("--dispatch", required=True, type=identifier)
    for flag, default in (("--run", None), ("--environment", "local")):
        parser.add_argument(flag, default=default, type=identifier)
    for flag, default in (("--interval", 5), ("--timeout", 1800)):
        parser.add_argument(flag, default=default, type=positive_seconds)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    def finish(code, status, **details):
        result = dict(dispatchId=args.dispatch, status=status, **details)
        summary = " ".join(f"{key}={value}" for key, value in details.items() if value is not None)
        print(json.dumps(result, ensure_ascii=False) if args.json else f"{args.dispatch}: {status} {summary}".rstrip())
        return code

    deadline = time.monotonic() + args.timeout
    anomalies, selector = 0, ("--dispatch", args.dispatch)
    while time.monotonic() < deadline:
        try:
            shown = query(args.environment, "worker-show", selector, deadline)
            dispatch, worker, projection = (shown[key] for key in ("dispatch", "worker", "projection"))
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
            settled = states == ("completed", "succeeded", "succeeded")
            failure = next((state for state in states if state in FAILURES), None)
            categories = {item.lower() for item in (projection.get("attention") or {}).get("categories", [])}
            if failure or (not settled and categories & {"failure", "interruption"}):
                return finish(4, "failed", detail=failure or "attention")
            fc = dispatch.get("failureCount")
            if (not settled and type(fc) is int and fc >= 1
                    and (worker.get("stage") == "process_exited" or worker.get("lastError") or dispatch.get("lastFailure"))):
                return finish(4, "failed", detail="worker-show reported a failure")
            mode = options.get("mode") if isinstance(options := worker.get("startOptions"), dict) else None
            if not settled and isinstance(mode, dict) and mode.get("mode") == "structured" and (failure := transcript_failure(args.environment, selector, deadline)):
                return finish(4, "failed", detail=failure)
            verdict = projection["liveness"]["verdict"]
            if not isinstance(verdict, str) or not verdict:
                raise ValueError("missing liveness verdict")
            if settled and verdict in STABLE_LIVENESS:
                return finish(0, "succeeded")
            anomalies, detail = (0 if verdict in STABLE_LIVENESS else anomalies + 1), f"liveness={verdict}"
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
