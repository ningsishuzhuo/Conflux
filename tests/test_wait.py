import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import conflux_wait


ROOT = Path(__file__).resolve().parents[1]


def snapshot(status="completed", verdict="exited", outcome="succeeded", **projection):
    return {
        "dispatch": {"id": "ctx_target", "runId": "run_target", "status": status,
                     "assigneeHandle": "worker_target"},
        "worker": {"state": outcome},
        "projection": {"outcome": outcome, "liveness": {"verdict": verdict},
                       "attention": {"requiresAction": False, "categories": []},
                       **projection},
    }


class WaitTests(unittest.TestCase):
    def poll(self, responses, timeout=5, extra=()):
        with patch("conflux_wait.query", side_effect=responses) as query, \
                patch("conflux_wait.time.monotonic", side_effect=range(100)), \
                patch("conflux_wait.time.sleep"), patch("builtins.print") as output:
            code = conflux_wait.wait(["--dispatch", "ctx_target", "--timeout",
                                      str(timeout), "--json", *extra])
        return code, json.loads(output.call_args.args[0]), query

    def test_success_and_run_discovery(self):
        code, result, query = self.poll([snapshot(), {"messages": []}])
        self.assertEqual((code, result["status"], result["dispatchId"]),
                         (0, "succeeded", "ctx_target"))
        self.assertIn(("--run", "run_target"), query.call_args.args)

    def test_completed_with_unanswered_question(self):
        question = {"id": "msg_1", "type": "question", "read": 1,
                    "payload": '{"dispatchId":"ctx_target"}', "subject": "Approve?"}
        code, result, _ = self.poll([snapshot(), {"messages": [question]}])
        self.assertEqual((code, result["messageId"], result["subject"]),
                         (3, "msg_1", "Approve?"))

    def test_unread_ask_from_worker(self):
        ask = {"id": "msg_5", "type": "ask", "read": 0,
               "from_handle": "worker_target", "subject": "Which option?"}
        code, result, _ = self.poll([snapshot(), {"messages": [ask]}])
        self.assertEqual((code, result["messageId"]), (3, "msg_5"))

    def test_run_must_belong_to_dispatch(self):
        code, result, query = self.poll([snapshot()], extra=("--run", "run_other"))
        self.assertEqual((code, result["status"]), (2, "invalid_run"))
        self.assertEqual(query.call_count, 1)

    def test_reply_and_other_dispatch_are_ignored(self):
        messages = [
            {"id": "msg_1", "type": "question", "read": 1, "from_handle": "worker_target"},
            {"id": "msg_2", "type": "reply", "payload": {"replyTo": "msg_1"}},
            {"id": "msg_3", "type": "ask", "payload": {"dispatchId": "ctx_other"}},
        ]
        self.assertEqual(self.poll([snapshot(), {"messages": messages}])[0], 0)

    def test_projection_question(self):
        attention = {"requiresAction": True, "categories": ["pending_question"],
                     "messageId": "msg_4", "subject": "Input needed"}
        code, result, _ = self.poll([snapshot(attention=attention), {"messages": []}])
        self.assertEqual((code, result["messageId"], result["subject"]),
                         (3, "msg_4", "Input needed"))

    def test_failure(self):
        failed = snapshot("failed", "exited", "failed")
        self.assertEqual(self.poll([failed, {"messages": []}])[0], 4)

    def test_consecutive_anomalies(self):
        responses = [snapshot(verdict="unverifiable"), {"messages": []},
                     ValueError("invalid response"), snapshot(verdict="lost"), {"messages": []}]
        self.assertEqual(self.poll(responses, timeout=30)[0], 4)

    def test_transient_recovers(self):
        responses = [snapshot(verdict="unverifiable"), {"messages": []},
                     snapshot(), {"messages": []}]
        self.assertEqual(self.poll(responses, timeout=30)[0], 0)

    def test_live_completed_times_out(self):
        self.assertEqual(self.poll([snapshot(verdict="live"), {"messages": []}],
                                   timeout=3)[0], 124)

    def test_cli_rejects_bad_arguments(self):
        for arguments in ([], ["--dispatch", "id", "--interval", "nan"],
                          ["--dispatch", "id", "--timeout", "0"]):
            with self.subTest(arguments=arguments):
                result = subprocess.run([ROOT / "bin/conflux", "wait", *arguments],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage: conflux wait", result.stderr)

    def test_missing_orca(self):
        with patch("conflux_wait.query", side_effect=FileNotFoundError("orca")):
            with patch("builtins.print"):
                self.assertEqual(conflux_wait.wait(["--dispatch", "ctx_target"]), 2)
