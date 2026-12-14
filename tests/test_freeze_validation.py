import json
import unittest
import tempfile
import os
from pathlib import Path
from unittest.mock import patch
from conflux_state import initial, execute, Reason, reason


class FreezeValidation(unittest.TestCase):
    def setUp(self):
        self.candidate = dict(route=["dsh", "default", "default"], pool="p", channel="local",
                              allowed=True, local=True, available=True, ability=["make", "code", "M"],
                              tools=[], permissions=["write"], risks=["low"], cost=1, seconds=5, quality=1)

        card = dict(goal="g", inputs="i", output="o", evidence="e", risk="low",
                    permission="write", deps=[], role="make", domain="code", difficulty="M")
        self.request = dict(project="demo", task="test", run="r1", confirmed=True, owner="coord",
                            nodes={"a": card}, decisions=[], next="make", title="test",
                            contract="test", budget={"p": 20})

    def freeze(self, candidates, budget=None):
        return initial(dict(self.request, qualifications=candidates, budget=budget or {"p": 20}))

    def test_no_partial_run(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": str(Path(home).resolve()), "USERPROFILE": str(Path(home).resolve())}):
            with self.assertRaisesRegex(Reason, "invalid_field:qualifications.0.route"):
                execute("freeze", dict(self.request, qualifications=[{"agent": "dsh"}]))
            self.assertFalse((Path(home) / ".local/state/conflux/v2").exists())

    def test_invalid_candidates(self):
        for field, value in dict(route=None, ability=["make"], tools=[{}], local=1, cost=True,
                                 seconds=-1, quality="secret", pool="bad pool", channel="").items():
            with self.subTest(field=field):
                with self.assertRaises(Reason) as error:
                    self.freeze([self.candidate, dict(self.candidate, **{field: value})])
                self.assertEqual(reason(error.exception), "invalid_field:qualifications.1." + field)

    def test_wrong_budget_shape(self):
        with self.assertRaisesRegex(Reason, "invalid_field:budget"):
            self.freeze([], {"p": {"limit": 20}})

    def test_valid_and_automatic(self):
        for candidates in ([], [self.candidate]):
            self.assertEqual(self.freeze(candidates)["qualifications"], candidates)

    def test_reject_node_lists_and_empty_input_arrays(self):
        for nodes, field in [([], "nodes"), ({"a": dict(self.request["nodes"]["a"], inputs=[])}, "nodes.inputs"),
                             ({"a": dict(self.request["nodes"]["a"], inputs=["ok", "bad\nline"])}, "nodes.inputs"),
                             ({"a": dict(self.request["nodes"]["a"], inputs="bad\nline")}, "nodes.inputs")]:
            with self.assertRaises(Reason) as error:
                initial(dict(self.request, nodes=nodes))
            self.assertEqual(reason(error.exception), "invalid_field:" + field)

    def test_input_list_is_normalized(self):
        card = dict(self.request["nodes"]["a"], inputs=["one", "two"])
        state = initial(dict(self.request, nodes={"a": card}, qualifications=[self.candidate]))
        self.assertEqual(state["nodes"]["a"]["card"]["inputs"], "one；two")
        self.assertEqual(card["inputs"], ["one", "two"])

    def test_missing_and_invalid_top_level_fields(self):
        for field in ("project", "task", "run", "owner", "contract", "title", "next", "budget"):
            with self.subTest(missing=field):
                request = {k: v for k, v in self.request.items() if k != field}
                with self.assertRaises(Reason) as error:
                    initial(request)
                self.assertEqual(reason(error.exception), f"missing_field:{field}")
        for field, value in dict(project="bad pool", task=3, run="", owner="a b", contract="",
                                 title="a\nb", next=[], budget="none").items():
            with self.subTest(invalid=field):
                with self.assertRaises(Reason) as error:
                    initial(dict(self.request, **{field: value}))
                self.assertEqual(reason(error.exception), f"invalid_field:{field}")

    def test_card_secondary_field_codes(self):
        card = self.request["nodes"]["a"]
        cases = [
            (dict(stage="a\nb"), "nodes.stage"),
            (dict(scope=[]), "nodes.scope"),
            (dict(scope=["ok", 3]), "nodes.scope"),
            (dict(scope=""), "nodes.scope"),
            (dict(route=["a", "b"]), "nodes.route"),
            (dict(worktree="bogus"), "nodes.worktree"),
        ]
        for changes, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(Reason) as error:
                    initial(dict(self.request, nodes={"a": dict(card, **changes)}))
                self.assertEqual(reason(error.exception), f"invalid_field:{field}")

    def test_budget_stages_and_coord_pool(self):
        for budget in ({"p": 20, "stages": {"impl": {"p": -1}}}, {"p": 20, "stages": "x"},
                       {"p": 20, "stages": {}}, {"p": 20, "stages": {"impl": "x"}}):
            with self.subTest(budget=budget):
                with self.assertRaisesRegex(Reason, "invalid_field:budget"):
                    self.freeze([self.candidate], budget)
        state = self.freeze([self.candidate], {"p": 20, "stages": {"impl": {"p": 5}, "qa": 10}})
        self.assertEqual(state["budget"]["stages"], {"impl": {"p": 5}, "qa": 10})
        with self.assertRaisesRegex(Reason, "invalid_field:coordPool"):
            initial(dict(self.request, qualifications=[self.candidate], coordPool="q"))
        state = initial(dict(self.request, qualifications=[self.candidate], coordPool="p"))
        self.assertEqual(state["coordPool"], "p")

    def test_qualification_optional_fields_and_enums(self):
        cases = [
            (dict(independent="yes"), "independent"),
            (dict(effort="bad effort"), "effort"),
            (dict(environment=""), "environment"),
            (dict(mode="bogus"), "mode"),
            (dict(ability=["bogus", "code", "M"]), "ability"),
            (dict(ability=["make", "code", "XXL"]), "ability"),
        ]
        for changes, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(Reason) as error:
                    self.freeze([self.candidate, dict(self.candidate, **changes)])
                self.assertEqual(reason(error.exception), f"invalid_field:qualifications.1.{field}")
        ok = dict(self.candidate, independent=False, effort="high", environment="local", mode="chat")
        self.assertEqual(self.freeze([ok])["qualifications"], [ok])

    def test_static_qualification_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "routing.json")
            other = dict(self.candidate, ability=["research", "code", "M"])
            with patch.dict(os.environ, {"CONFLUX_ROUTING": missing}):
                self.assertEqual(self.freeze([self.candidate])["warnings"], [])
                with self.assertRaisesRegex(Reason, "invalid_field:qualifications.node.a"):
                    self.freeze([other])
                self.assertTrue(self.freeze([])["warnings"])
                self.assertTrue(initial(dict(self.request))["warnings"])
            trusted = Path(directory) / "trusted.json"
            trusted.write_text('{"candidates": []}', encoding="utf-8")
            with patch.dict(os.environ, {"CONFLUX_ROUTING": str(trusted)}):
                trusted.write_text(__import__("json").dumps({"candidates": [other]}), encoding="utf-8")
                with self.assertRaisesRegex(Reason, "invalid_field:qualifications.node.a"):
                    initial(dict(self.request))
                trusted.write_text(__import__("json").dumps({"candidates": [self.candidate]}), encoding="utf-8")
                self.assertEqual(initial(dict(self.request))["warnings"], [])

    def test_dispatch_pause_is_scoped_and_recovers(self):
        from conflux_state import _select_once
        state = dict(protocol="2.3", scope=["demo"], run="r", epoch=1, version=1, nodes={"a": {}, "b": {}})
        q = dict(node="a", pools={"p": dict(balance=0, expires=123)})
        with tempfile.TemporaryDirectory() as home, patch("conflux_routing.select") as select:
            root = Path(home)
            select.side_effect = Reason("no_eligible_candidate")
            with self.assertRaisesRegex(Reason, "no_eligible_candidate"):
                _select_once(state, q, {}, None, root)
            select.side_effect = None
            with self.assertRaisesRegex(Reason, "dispatch_paused"):
                _select_once(state, q, {}, None, root)
            self.assertEqual(select.call_count, 1)
            _select_once(state, dict(q, node="b"), {}, None, root)
            q["pools"]["p"]["balance"] = 10
            select.side_effect = Reason("no_eligible_candidate")
            with self.assertRaisesRegex(Reason, "no_eligible_candidate"):
                _select_once(state, q, {}, None, root)
            select.side_effect = None
            state["version"] += 1
            with self.assertRaisesRegex(Reason, "dispatch_paused"):
                _select_once(state, q, {}, None, root)
            q["pools"]["p"]["expires"] += 1
            _select_once(state, q, {}, None, root)
            self.assertEqual(select.call_count, 4)
            self.assertFalse(list(root.glob("blocked-*")))

    def test_dispatch_pause_uses_config_content_not_mtime(self):
        from conflux_state import _select_once
        state = dict(protocol="2.3", scope=["demo"], run="r", epoch=1, version=1, nodes={"a": {}})
        q = dict(node="a", pools={"p": dict(balance=0, expires=123)})
        with tempfile.TemporaryDirectory() as home, patch("conflux_routing.select") as select:
            root = Path(home)
            home_dir = root / "home"
            config = root / "policy.json"
            config.write_text("v1", encoding="utf-8")
            env = {"HOME": str(home_dir), "CONFLUX_POLICY": str(config)}
            with patch.dict(os.environ, env):
                select.side_effect = Reason("no_eligible_candidate")
                with self.assertRaisesRegex(Reason, "no_eligible_candidate"):
                    _select_once(state, q, {}, None, root)
                select.side_effect = None
                config.touch()
                with self.assertRaisesRegex(Reason, "dispatch_paused"):
                    _select_once(state, q, {}, None, root)
                config.write_text("v2", encoding="utf-8")
                _select_once(state, q, {}, None, root)
                self.assertEqual(select.call_count, 2)

    def test_documented_v23_freeze_sample_passes_without_routing(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "docs" / "cli-contract.md").read_text(encoding="utf-8")
        sample = text.split("freeze.json：\n\n```json\n", 1)[1].split("\n```", 1)[0]
        with tempfile.TemporaryDirectory() as home:
            routing = str(Path(home) / "routing.json")
            with patch.dict(os.environ, {"CONFLUX_ROUTING": routing, "HOME": home}):
                state = initial(json.loads(sample))
        self.assertEqual(state["warnings"], [])
        self.assertTrue(any(c.get("ability") == ["review", "code", "M"] and c.get("independent") is True
                            for c in state["qualifications"]))
