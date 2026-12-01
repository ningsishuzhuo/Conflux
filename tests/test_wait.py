import json
import os
from pathlib import Path
import shlex
import subprocess
from tempfile import TemporaryDirectory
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
               "dispatchId": "ctx_target", "subject": "Which option?"}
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

    def test_completed_live_succeeds(self):
        self.assertEqual(self.poll([snapshot(verdict="live"), {"messages": []}])[0], 0)

    def test_in_progress_live_times_out(self):
        self.assertEqual(self.poll(
            [snapshot("dispatched", "live", "in_progress"), {"messages": []}],
            timeout=3,
        )[0], 124)

    def test_unknown_verdict_hits_anomaly_limit(self):
        responses = [snapshot(verdict="unknown"), {"messages": []}] * 3
        self.assertEqual(self.poll(responses, timeout=30)[0], 4)

    def test_reused_handle_does_not_link_untagged_question(self):
        messages = [{"id": "msg_old", "type": "question", "read": 0,
                     "from_handle": "worker_target"}]
        self.assertEqual(self.poll([snapshot(), {"messages": messages}])[0], 0)

    def test_projection_question_already_answered(self):
        attention = {"requiresAction": True, "categories": ["pending_question"],
                     "messageId": "msg_4"}
        messages = [{"id": "msg_5", "type": "reply", "replyToMessageId": "msg_4"}]
        self.assertEqual(self.poll([snapshot(attention=attention), {"messages": messages}])[0], 0)

    def test_worker_show_waiting_for_human(self):
        for evidence in ({"waitingOnHuman": True},
                         {"observation": {"agentWait": {"messageId": "msg_4"}}}):
            with self.subTest(evidence=evidence):
                code, result, _ = self.poll([snapshot() | evidence, {"messages": []}])
                self.assertEqual((code, result["status"]), (3, "pending_ask"))

    def test_unidentified_wait_survives_answered_attention(self):
        attention = {"requiresAction": True, "categories": ["pending_question"],
                     "messageId": "msg_old", "subject": "Old question"}
        inbox = {"messages": [{"id": "msg_reply", "type": "reply",
                               "replyToMessageId": "msg_old"}]}
        for evidence in ({"waitingOnHuman": True}, {"observation": {"agentWait": True}}):
            with self.subTest(evidence=evidence):
                code, result, _ = self.poll([snapshot(attention=attention) | evidence, inbox])
                self.assertEqual((code, result["status"]), (3, "pending_ask"))
                self.assertIsNone(result["messageId"])
                self.assertIsNone(result["subject"])

    def test_blank_reply_ids_do_not_clear_wait_signals(self):
        for message_id in ("", "   "):
            evidence = {"messageId": message_id}
            attention = evidence | {"requiresAction": True, "categories": ["pending_question"]}
            inbox = {"messages": [{"id": "msg_reply", "type": "reply",
                                   "payload": {"replyToMessageId": message_id}}]}
            for shown in (snapshot(attention=attention),
                          snapshot() | {"waitingOnHuman": evidence},
                          snapshot() | {"observation": {"agentWait": evidence}}):
                with self.subTest(message_id=message_id, shown=shown):
                    code, result, _ = self.poll([shown, inbox])
                    self.assertEqual((code, result["status"]), (3, "pending_ask"))
                    self.assertIsNone(result["messageId"])

    def test_wait_with_its_own_answered_id_is_ignored(self):
        shown = snapshot() | {"observation": {"agentWait": {"messageId": "msg_4"}}}
        inbox = {"messages": [{"id": "msg_5", "type": "reply", "replyToMessageId": "msg_4"}]}
        self.assertEqual(self.poll([shown, inbox])[0], 0)

    def test_cli_succeeds_for_completed_live_worker(self):
        worker = shlex.quote(json.dumps({"result": snapshot(verdict="live")}))
        inbox = shlex.quote(json.dumps({"result": {"messages": []}}))
        with TemporaryDirectory() as directory:
            orca = Path(directory) / "orca"
            orca.write_text(
                "#!/bin/sh\ncase \"$2\" in\n"
                f"worker-show) printf '%s\\n' {worker} ;;\n"
                f"inbox) printf '%s\\n' {inbox} ;;\n"
                "*) exit 1 ;;\nesac\n",
                encoding="utf-8",
            )
            orca.chmod(0o755)
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"])
            result = subprocess.run(
                [ROOT / "bin/conflux", "wait", "--dispatch", "ctx_target",
                 "--timeout", "2", "--json"],
                env=env, capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout),
                         {"dispatchId": "ctx_target", "status": "succeeded"})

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
