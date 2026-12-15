"""V3.1 regressions: inbox JSON payloads, verdict templates, declared-target
reviewers, unified catalog TTL, and corrupted perf/check caches."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from conflux_events import (_extract_verdict, _inbox_verdicts, _message_dispatches,
                            _related_reviewers, _verdict_from_text, event,
                            parse_worker_show, pull_sync)
from conflux_state import Reason, initial, reason

ROOT = Path(__file__).resolve().parents[1]


def _card(**kw):
    base = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                permission="read", deps=[], role="make", domain="code", difficulty="M")
    return dict(base, **kw)


def _attempt(aid, dispatch, result="done", **kw):
    return dict(attempt=aid, dispatch=dispatch, result=result, action="make",
                target="t-" + aid, pool="p", reserve=1, start=0, epoch=1, **kw)


def _state(nodes):
    return initial(dict(project="p", task="t", run="r", confirmed=True, owner="one",
                        contract="c", nodes=nodes, decisions=[], next="x", title="d",
                        budget={"p": 20}, qualifications=[]))


class InboxDispatchTests(unittest.TestCase):
    def test_json_string_body_dispatch_id_wins_over_from(self):
        msg = {"type": "worker_done", "from": "orca_session_id:sender",
               "body": json.dumps({"dispatchId": "ctx-real", "from": "inner-sender"})}
        self.assertEqual(_message_dispatches(msg), ["ctx-real"])

    def test_json_string_payload_dispatch_id_variants(self):
        for key in ("dispatchId", "dispatch_id", "dispatch"):
            with self.subTest(key=key):
                msg = {"from": "sender", "payload": json.dumps({key: "ctx-p"})}
                self.assertEqual(_message_dispatches(msg), ["ctx-p"])

    def test_explicit_dispatch_deduped_and_ordered_before_from(self):
        msg = {"dispatchId": "ctx-a", "dispatch_id": "ctx-a", "from": "ctx-b",
               "body": json.dumps({"dispatchId": "ctx-c"})}
        self.assertEqual(_message_dispatches(msg), ["ctx-a", "ctx-c"])

    def test_from_fallback_only_without_explicit_dispatch(self):
        msg = {"from": "ctx-sender", "body": "VERDICT: APPROVE"}
        self.assertEqual(_message_dispatches(msg), ["ctx-sender"])
        self.assertEqual(_inbox_verdicts([msg]), {"ctx-sender": "APPROVE"})

    def test_inbox_verdicts_map_only_explicit_dispatch(self):
        msg = {"type": "worker_done", "from": "orca_session_id:sender",
               "body": json.dumps({"dispatchId": "ctx-r", "body": "VERDICT: APPROVE ok"})}
        self.assertEqual(_inbox_verdicts([msg]), {"ctx-r": "APPROVE"})

    def test_pull_sync_recovers_verdict_from_inbox_json_body(self):
        s = _state({"r": _card(role="review")})
        s["nodes"]["r"]["attempts"] = [_attempt("r1", "ctx-r", "unknown")]

        def run(cmd, capture_output=True, text=True, timeout=15):
            if "inbox" in cmd:
                payload = {"ok": True, "result": {"messages": [
                    {"type": "worker_done", "from": "orca_session_id:sender",
                     "body": json.dumps({"dispatchId": "ctx-r",
                                         "body": "VERDICT: APPROVE checked"})}]}}
            else:
                payload = {"ok": True, "result": {"dispatchId": "ctx-r",
                                                  "state": "succeeded",
                                                  "liveness": "exited", "body": "finished"}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        self.assertEqual(pull_sync(s, runner=run), ["ctx-r"])
        attempt = s["nodes"]["r"]["attempts"][0]
        self.assertEqual(attempt["result"], "done")
        self.assertEqual(attempt["verdict"], "APPROVE")
        self.assertEqual(attempt["verdictSource"], "orca-inbox")


class VerdictTemplateTests(unittest.TestCase):
    def test_template_instruction_line_skipped_real_verdict_wins(self):
        text = "输出 VERDICT: APPROVE 或 REQUEST_CHANGES\nVERDICT: REQUEST_CHANGES"
        self.assertEqual(_verdict_from_text(text), "REQUEST_CHANGES")
        self.assertEqual(_extract_verdict({"body": text}), "REQUEST_CHANGES")
        repeated = "VERDICT: APPROVE 或 VERDICT: REQUEST_CHANGES\nVERDICT: REQUEST_CHANGES"
        self.assertEqual(_verdict_from_text(repeated), "REQUEST_CHANGES")
        self.assertEqual(_extract_verdict({"body": repeated}), "REQUEST_CHANGES")
        self.assertEqual(_verdict_from_text("VERDICT: REQUEST_CHANGES — not APPROVE"), "REQUEST_CHANGES")
        self.assertEqual(_extract_verdict({"body": "VERDICT: REQUEST_CHANGES — not APPROVE"}), "REQUEST_CHANGES")

    def test_template_only_lines_yield_no_verdict(self):
        for text in ("VERDICT: APPROVE 或 REQUEST_CHANGES",
                     "VERDICT: APPROVE 或 VERDICT: REQUEST_CHANGES",
                     "请输出 VERDICT: APPROVE 或 REQUEST_CHANGES，然后结束",
                     "output VERDICT: APPROVE or REQUEST_CHANGES"):
            with self.subTest(text=text):
                self.assertIsNone(_verdict_from_text(text))
                self.assertIsNone(_extract_verdict({"body": text}, text))

    def test_structured_verdict_field_has_priority_over_body(self):
        data = {"verdict": "REQUEST_CHANGES", "body": "VERDICT: APPROVE"}
        self.assertEqual(_extract_verdict(data), "REQUEST_CHANGES")
        data = {"reviewVerdict": "APPROVE", "body": "VERDICT: REQUEST_CHANGES"}
        self.assertEqual(_extract_verdict(data), "APPROVE")

    def test_structured_verdict_inside_json_string_body(self):
        data = {"body": json.dumps({"verdict": "REQUEST_CHANGES"})}
        self.assertEqual(_extract_verdict(data), "REQUEST_CHANGES")

    def test_existing_verdict_shapes_still_work(self):
        cases = {
            "VERDICT: APPROVE ok": "APPROVE",
            "notes\nVERDICT: REQUEST_CHANGES\nfix": "REQUEST_CHANGES",
            "VERDICT: APPROVE from maker body": "APPROVE",
            "worker_done VERDICT: APPROVE": "APPROVE",
            "checked thoroughly\nVERDICT：APPROVE": "APPROVE",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(_verdict_from_text(text), expected)
        parsed = parse_worker_show({"result": {"dispatchId": "ctx-1", "state": "running",
                                                "body": "worker_done VERDICT: APPROVE"}}, "ctx-1")
        self.assertFalse(parsed["succeeded"])
        self.assertEqual(parsed["verdict"], "APPROVE")

    def test_verdict_followed_by_fullwidth_punctuation_or_chinese(self):
        cases = {
            "VERDICT: APPROVE；无需返工": "APPROVE",
            "VERDICT: REQUEST_CHANGES。": "REQUEST_CHANGES",
            "VERDICT: APPROVE，无需返工": "APPROVE",
            "VERDICT: APPROVE：无需返工": "APPROVE",
            "VERDICT: REQUEST_CHANGES）": "REQUEST_CHANGES",
            "VERDICT: APPROVE】后续说明": "APPROVE",
            "VERDICT: APPROVE无需返工": "APPROVE",
            "VERDICT: REQUEST_CHANGES需返工": "REQUEST_CHANGES",
            "worker_done VERDICT: APPROVE；无需返工": "APPROVE",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(_verdict_from_text(text), expected)
                self.assertEqual(_extract_verdict({"body": text}), expected)

    def test_glued_english_verdict_words_not_matched(self):
        for text in ("VERDICT: APPROVED", "VERDICT: APPROVE_X", "VERDICT: APPROVER",
                     "VERDICT: REQUEST_CHANGES_NOT", "VERDICT: APPROVE1",
                     "worker_done VERDICT: APPROVED"):
            with self.subTest(text=text):
                self.assertIsNone(_verdict_from_text(text))
                self.assertIsNone(_extract_verdict({"body": text}, text))


class RelatedReviewerTests(unittest.TestCase):
    def _dag(self, **reviewer_kw):
        return {"nodes": {
            "a": {"card": _card()},
            "x": {"card": _card()},
            "r": {"card": _card(role="review", **reviewer_kw)},
        }}

    def test_declared_target_reviewer_only_related_to_target(self):
        for key in ("reviewOf", "target", "subject", "for", "reviewFor"):
            with self.subTest(key=key):
                s = self._dag(**{key: "x"})
                self.assertEqual(_related_reviewers(s, "a"), [])
                self.assertEqual(_related_reviewers(s, "x"), ["r"])
        s = self._dag(reviews=["x"])
        self.assertEqual(_related_reviewers(s, "a"), [])
        self.assertEqual(_related_reviewers(s, "x"), ["r"])

    def test_undeclared_reviewers_keep_existing_binding(self):
        self.assertEqual(_related_reviewers(self._dag(), "a"), ["r"])
        self.assertEqual(_related_reviewers(self._dag(deps=["a"]), "a"), ["r"])
        self.assertEqual(_related_reviewers(self._dag(deps=["x"]), "a"), [])

    def _accept_state(self):
        s = _state({"a": _card(), "x": _card(),
                    "r1": _card(role="review"), "r2": _card(role="review")})
        s["nodes"]["r1"]["card"]["reviewOf"] = "x"
        s["nodes"]["a"]["attempts"] = [_attempt("a1", "impl-a")]
        s["nodes"]["x"]["attempts"] = [_attempt("x1", "impl-x")]
        s["nodes"]["r1"]["attempts"] = [_attempt("rr1", "rev-1", verdict="REQUEST_CHANGES")]
        s["nodes"]["r2"]["attempts"] = [_attempt("rr2", "rev-2", verdict="APPROVE")]
        return s

    def test_declared_reviewer_request_changes_does_not_veto_unrelated(self):
        s = self._accept_state()
        event("accept", s, dict(node="a", state="passed", evidence="ok"), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "passed")

    def test_declared_reviewer_still_vetoes_its_target(self):
        s = self._accept_state()
        with self.assertRaises(Reason) as error:
            event("accept", s, dict(node="x", state="passed", evidence="ok"), {"x": s})
        self.assertEqual(reason(error.exception), "accept_review_not_approved")
        self.assertEqual(s["nodes"]["x"]["acceptance"], "pending")

    def test_explicit_reviewer_path_ignores_unrelated_declared_veto(self):
        s = self._accept_state()
        event("accept", s, dict(node="a", state="passed", evidence="ok",
                                reviewNode="r2"), {"x": s})
        self.assertEqual(s["nodes"]["a"]["acceptance"], "passed")
        self.assertEqual(s["nodes"]["a"]["reviews"][-1]["reviewNode"], "r2")


class CatalogTtlTests(unittest.TestCase):
    def _entry(self, ts):
        return dict(agent="codex", status="ok", cachedAt=ts, environment="local",
                    models=[dict(id="m-a", resolvedModel="m-a", efforts=["high"],
                                 chatEfforts=[], effortsKnown=True, defaultEffort="high")])

    def test_default_ttls_are_unified(self):
        from conflux_catalog import DEFAULT_TTL, PREFLIGHT_TTL
        self.assertEqual(DEFAULT_TTL, PREFLIGHT_TTL)

    def test_aged_entry_consistently_expired_everywhere(self):
        from conflux_catalog import (DEFAULT_TTL, intersect_policy, is_entry_fresh,
                                     verify_candidate_catalog)
        ts = int(time.time())
        routes = [dict(agent="codex", profile="p", model="m-a", billing="subscription")]
        entry = self._entry(ts - DEFAULT_TTL - 1)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(is_entry_fresh(entry, agent="codex", now=ts),
                             (False, "catalog_expired"))
            self.assertEqual(verify_candidate_catalog(
                "codex", "m-a", "high", "terminal", entry, now=ts),
                (False, None, "catalog_expired"))
            result = intersect_policy(routes, {"codex": entry}, now=ts)
            self.assertEqual(result["verified"], [])
            self.assertEqual(result["missing_from_catalog"][0]["reason"], "catalog_expired")

    def test_fresh_entry_consistently_accepted_and_explicit_ttl_still_overrides(self):
        from conflux_catalog import intersect_policy, is_entry_fresh, verify_candidate_catalog
        ts = int(time.time())
        routes = [dict(agent="codex", profile="p", model="m-a", billing="subscription")]
        entry = self._entry(ts - 10)
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(is_entry_fresh(entry, agent="codex", now=ts)[0])
            self.assertTrue(verify_candidate_catalog(
                "codex", "m-a", "high", "terminal", entry, now=ts)[0])
            self.assertEqual(len(intersect_policy(routes, {"codex": entry}, now=ts)["verified"]), 1)
            aged = self._entry(ts - 600)
            self.assertTrue(is_entry_fresh(aged, agent="codex", now=ts, ttl=1800)[0])
            self.assertFalse(is_entry_fresh(aged, agent="codex", now=ts)[0])


class CorruptedCacheTests(unittest.TestCase):
    def test_perf_corruption_raises_perf_corrupted_reason(self):
        from conflux_perf import load_perf
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "perf.json").write_bytes(b"{bad json")
            with self.assertRaises(Reason) as error:
                load_perf(root)
            self.assertEqual(reason(error.exception), "perf_corrupted")
            (root / "perf.json").write_text(json.dumps({"version": 9, "cells": {}}))
            with self.assertRaises(Reason) as error:
                load_perf(root)
            self.assertEqual(reason(error.exception), "perf_corrupted")

    def test_corrupted_last_check_cache_reruns_and_self_heals(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            repo = home / "repo"
            (repo / "tests").mkdir(parents=True)
            (repo / "tests" / "test_sample.py").write_text(
                "import unittest\nclass Example(unittest.TestCase):\n    def test_one(self): pass\n")
            state_root = home / ".local/state/conflux/v2"
            state_root.mkdir(parents=True)
            (state_root / "last-check.json").write_bytes(b"{bad json")
            env = dict(os.environ, HOME=str(home), CONFLUX_CHECK_DEPS="fixture")

            def run_check():
                return subprocess.run([sys.executable, str(ROOT / "conflux_check.py"), "tests"],
                                      cwd=repo, env=env, capture_output=True, text=True)

            first = run_check()
            self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
            self.assertTrue(json.loads(first.stdout)["ok"])
            second = run_check()
            self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
            self.assertTrue(json.loads(second.stdout)["reused"])


if __name__ == "__main__":
    unittest.main()
