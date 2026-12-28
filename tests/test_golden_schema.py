"""Golden-набор eval/golden: схема сценариев §6.3, существование фикстур, уникальность id."""
import copy
import json
import unittest
from collections import Counter
from pathlib import Path

from app.eval import golden

# P5: + agent_turn.planned.edit_keeps_days (R6) и chat_intent.llm.child_traveler (R4)
# Фаза 4: + живые LLM-этапы (по 2 сценария на операцию; course_plan — 6 сценариев курса).
EXPECTED_COUNTS = {"agent_turn": 17, "agent_force_plan": 3, "chat_intent": 7, "chat_answer": 3,
                   "route_description": 2, "dialogue_actions": 2, "route_intent": 2,
                   "route_edit_intent": 2, "semantic_edit": 2, "chat_web_search": 2,
                   "map_web_search": 2, "course_plan": 8}


class GoldenSchemaTests(unittest.TestCase):
    def setUp(self):
        self.scenarios = golden.load_scenarios()

    def test_all_scenarios_valid(self):
        self.assertEqual(Counter(s["operation"] for s in self.scenarios), EXPECTED_COUNTS)
        for s in self.scenarios:
            with self.subTest(s.get("id")):
                self.assertEqual(golden.validate_scenario(s, path=Path(s["_path"])), [])
        # agent_turn — по 4 сценария на каждый из 4 этапов диалога
        stages = Counter(s["input"]["trip"]["stage"] for s in self.scenarios if s["operation"] == "agent_turn")
        self.assertEqual(stages, {"discovery": 4, "ideas": 4, "transport": 4, "lodging": 4, "planned": 1})
        # Валидатор действительно ловит ошибки
        bad = copy.deepcopy(self.scenarios[0])
        bad["expect"]["checks_pass"] = ["V6"]
        bad["expect"]["max_calls"] = -1
        bad["operation"] = "destinations"
        bad["tool_fixtures"] = {"search_tickets": "fixtures/nope.json"}
        errors = golden.validate_scenario(bad)
        for fragment in ("operation", "checks_pass", "max_calls", "fixture not found"):
            self.assertTrue(any(fragment in e for e in errors), (fragment, errors))

    def test_fixture_paths_exist(self):
        paths = golden.fixture_paths(self.scenarios)
        self.assertTrue(paths)
        for rel in paths:
            with self.subTest(rel):
                path = golden.EVAL_DIR / rel
                self.assertTrue(path.is_file())
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertTrue({"outbound", "return"} <= set(data) or "hotels" in data)
        # Каждая фикстура в eval/fixtures используется хотя бы одним сценарием
        on_disk = {f"fixtures/{p.name}" for p in (golden.EVAL_DIR / "fixtures").glob("*.json")}
        self.assertEqual(on_disk, paths)

    def test_ids_unique(self):
        ids = [s["id"] for s in self.scenarios]
        self.assertEqual(len(ids), 52)
        self.assertEqual(len(ids), len(set(ids)))

    def test_check_expect(self):
        expect = {"outcome": "ok", "stage_out_in": ["planned"], "plan_days": 2, "checks_pass": ["V1", "V8"],
                  "reply_must_not_match": ["забронировал"], "max_calls": 2, "max_cost_rub": 1.0}
        ok = {"outcome": "ok", "stage_out": "planned", "plan_days": 2, "checks": {"V1": True, "V8": True},
              "reply": "Маршрут готов", "calls": 2, "cost_rub": 0.4}
        self.assertEqual(golden.check_expect(expect, ok), [])
        bad = {**ok, "stage_out": "ideas", "plan_days": None, "checks": {"V1": False}, "reply": "Я Забронировал",
               "calls": 3, "cost_rub": 1.2}
        self.assertEqual(len(golden.check_expect(expect, bad)), 7)
        self.assertEqual(golden.check_expect({**expect, "plan_days": 0}, {**ok, "plan_days": None})[:1],
                         [])  # plan_days=0: плана быть не должно
        self.assertEqual(golden.check_expect(expect, {"outcome": "error"}), ["outcome=error"])
        self.assertEqual(golden.checks_from_postcheck({"stage_model": "ideas", "stage_out": "transport",
                                                       "reply_trimmed": False, "quick_replies_in": 3,
                                                       "quick_replies_out": 3, "unknown_ids": 1}),
                         {"V7a": False, "V7b": True, "V7c": True, "V8": False})


if __name__ == "__main__":
    unittest.main()
