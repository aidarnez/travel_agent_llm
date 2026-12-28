"""Ветки валидатора golden-сценариев (app/eval/golden.py) и правил expect (app/eval/checks.py): каждое нарушение
схемы даёт свою строку ошибки, валидный сценарий — пустой список. Без сети и LLM."""
import copy
import json
from pathlib import Path

import pytest

from app.eval import checks, golden


def _base(operation: str) -> dict:
    """Первый валидный сценарий операции из eval/golden (без служебного _path)."""
    data = copy.deepcopy(golden.load_scenarios(suite=operation)[0])
    data.pop("_path")
    assert golden.validate_scenario(data) == []
    return data


def _errors(data) -> list[str]:
    return golden.validate_scenario(data)


def _has(errors: list[str], fragment: str) -> bool:
    return any(fragment in e for e in errors)


def test_not_an_object():
    assert golden.validate_scenario(["not", "a", "dict"]) == ["scenario is not an object"]


def test_top_level_fields():
    data = _base("chat_intent")
    data.update(extra=1, version=2, judge="yes")
    errors = _errors(data)
    assert _has(errors, "unknown keys: ['extra']")
    assert "version must be 1" in errors
    assert "judge must be bool" in errors


@pytest.mark.parametrize(("sid", "op", "fragment"), [
    ("Bad-Id", "chat_intent", "id must look like"),
    (None, "chat_intent", "id must look like"),
    ("chat_answer.fast.x", "chat_intent", "id must start with operation"),
    ("nope.fast.x", "nope", "operation must be one of"),
])
def test_id_and_operation(sid, op, fragment):
    data = _base("chat_intent")
    data.update(id=sid, operation=op)
    assert _has(_errors(data), fragment)


def test_path_must_match_operation_and_id(tmp_path):
    data = _base("chat_intent")
    wrong = tmp_path / "chat_intent" / "other.json"
    assert golden.validate_scenario(data, path=wrong) == [f"file must be golden/chat_intent/{data['id']}.json"]
    right = tmp_path / "chat_intent" / f"{data['id']}.json"
    assert golden.validate_scenario(data, path=right) == []


def test_input_not_object():
    data = _base("chat_intent")
    data["input"] = "hi"
    errors = _errors(data)
    assert "input must be an object" in errors
    assert "input.message must be a non-empty string" in errors
    assert len(errors) == 2       # chat_intent может идти без поездки


@pytest.mark.parametrize("operation", ["agent_turn", "chat_answer"])
def test_trip_required(operation):
    data = _base(operation)
    data["input"]["trip"] = None
    assert f"{operation} requires input.trip" in _errors(data)


def test_input_fields():
    data = _base("chat_intent")
    data["input"].update(message="   ", bogus=1, history=[{"role": "system", "content": "x"}], user_preferences=[])
    errors = _errors(data)
    assert "unknown input keys: ['bogus']" in errors
    assert "input.message must be a non-empty string" in errors
    assert "input.history must be a list of {role: user|assistant, content: str}" in errors
    assert "input.user_preferences must be an object" in errors


def test_history_not_a_list():
    data = _base("chat_intent")
    data["input"]["history"] = {"role": "user"}
    assert _errors(data) == ["input.history must be a list of {role: user|assistant, content: str}"]


def test_trip_not_object():
    data = _base("chat_intent")
    data["input"]["trip"] = ["planned"]
    assert _errors(data) == ["input.trip must be an object or null"]
    data = _base("agent_turn")
    data["input"]["trip"] = ["planned"]
    assert _errors(data) == ["input.trip must be an object or null", "agent_turn requires input.trip"]


def test_trip_fields():
    data = _base("chat_intent")
    data["input"]["trip"].update(stage="later", brief=[], meta="x", items={}, color="red")
    errors = _errors(data)
    assert "unknown trip keys: ['color']" in errors
    assert _has(errors, "input.trip.stage must be one of")
    assert "input.trip.brief must be an object" in errors
    assert "input.trip.meta must be an object" in errors
    assert "input.trip.items must be a list" in errors


def test_route_description_requires_plan_days():
    data = _base("route_description")
    data["input"]["message"] = ""          # route_description — без сообщения пользователя, это не ошибка
    assert _errors(data) == []
    data["input"]["trip"]["plan"]["days"] = []
    assert _errors(data) == ["route_description requires input.trip.plan with days"]
    data["input"]["trip"] = None
    assert _errors(data) == ["route_description requires input.trip.plan with days"]


def test_tool_fixtures_shape():
    data = _base("chat_intent")
    data["tool_fixtures"] = ["fixtures/x.json"]
    assert _errors(data) == ["tool_fixtures must be an object"]


def test_tool_fixtures_entries():
    data = _base("agent_turn")
    data["tool_fixtures"] = {"search_trains": "fixtures/x.json", "search_hotels": "../secret.json"}
    errors = _errors(data)
    assert "unknown tool fixture: search_trains" in errors
    assert "fixture path must be fixtures/…: '../secret.json'" in errors
    assert "fixture not found: fixtures/x.json" in errors
    data["tool_fixtures"] = {"search_tickets": 42}
    assert _errors(data) == ["fixture path must be fixtures/…: 42"]


def test_tool_fixtures_only_for_agent_operations():
    agent = _base("agent_turn")
    rel = next(iter(golden.fixture_paths([agent])), None) or sorted(golden.fixture_paths(golden.load_scenarios()))[0]
    data = _base("chat_intent")
    data["tool_fixtures"] = {"search_tickets": rel}
    assert _errors(data) == ["tool_fixtures only for agent operations"]


def test_expect_shape():
    data = _base("chat_intent")
    data["expect"] = None
    errors = _errors(data)
    assert "expect must be an object" in errors
    assert "chat_intent requires expect.intent" in errors      # правило intent видит пустой expect
    data = _base("chat_intent")
    data["expect"]["surprise"] = 1
    assert _errors(data) == ["unknown expect keys: ['surprise']"]


@pytest.mark.parametrize(("key", "value", "message"), [
    ("stage_out_in", [], "expect.stage_out_in must be a non-empty list of stages or null"),
    ("stage_out_in", ["mars"], "expect.stage_out_in must be a non-empty list of stages or null"),
    ("intent", "maybe", "expect.intent must be plan|answer|null"),
    ("intent", None, "chat_intent requires expect.intent"),
    ("plan_days", 15, "expect.plan_days must be int 0..14 or null (0 — плана быть не должно)"),
    ("plan_days", True, "expect.plan_days must be int 0..14 or null (0 — плана быть не должно)"),
    ("checks_pass", ["V1"], "expect.checks_pass only for agent operations"),
    ("reply_must_not_match", "x", "expect.reply_must_not_match must be a list"),
    ("reply_must_not_match", ["(", 5], "bad regex: '('"),
    ("max_calls", 11, "expect.max_calls must be int 0..10"),
    ("outcome", "maybe", "expect.outcome must be one of"),
])
def test_expect_rules(key, value, message):
    data = _base("chat_intent")
    data["expect"][key] = value
    assert _has(_errors(data), message), _errors(data)


def test_expect_checks_pass_types():
    data = _base("agent_turn")
    data["expect"]["checks_pass"] = "V1"
    assert _has(_errors(data), "expect.checks_pass must be a list of")
    data["expect"]["checks_pass"] = ["V6", "V99"]
    errors = _errors(data)
    assert _has(errors, "unknown check id(s) ['V99']")   # Фаза 4: V6 теперь golden (course_plan)
    data["expect"]["checks_pass"] = ["V1", "V8"]
    assert _errors(data) == []


def test_bad_regex_lists_every_pattern():
    assert checks.EXPECT_RULES  # реестр не пуст
    data = _base("chat_intent")
    data["expect"]["reply_must_not_match"] = ["ok", "(", None]
    errors = _errors(data)
    assert "bad regex: '('" in errors
    assert "bad regex: None" in errors
    assert not _has(errors, "'ok'")


def test_chat_intent_is_not_judged():
    data = _base("chat_intent")
    data["judge"] = True
    assert _errors(data) == ["chat_intent is not judged"]


def test_check_expect_failures_and_stop_on_error():
    expect = {"outcome": "ok", "stage_out_in": ["planned"], "intent": "plan", "plan_days": 2,
              "checks_pass": ["V1"], "reply_must_not_match": ["забронировал"], "max_calls": 1, "max_cost_rub": 0.1}
    observed = {"outcome": "ok", "stage_out": "ideas", "intent": "answer", "plan_days": None,
                "checks": {"V1": False}, "reply": "Я Забронировал отель", "calls": 3, "cost_rub": 0.5}
    failed = golden.check_expect(expect, observed)
    for fragment in ("stage_out=ideas", "intent=answer", "plan_days=None", "V1=False", "reply~/забронировал/",
                     "calls=3"):
        assert fragment in failed, (fragment, failed)
    # outcome=error — после правила со stop_on_error остальные ожидания не проверяются
    errored = golden.check_expect(expect, {"outcome": "error"})
    assert errored[0] == "outcome=error"
    assert len(errored) < len(failed)


def test_checks_from_postcheck():
    assert golden.checks_from_postcheck(None) == {}
    assert golden.checks_from_postcheck({}) == {}
    event = {"stage_model": "ideas", "stage_out": "ideas", "reply_trimmed": False,
             "quick_replies_in": 2, "quick_replies_out": 1, "unknown_ids": 1}
    assert golden.checks_from_postcheck(event) == {"V7a": True, "V7b": True, "V7c": False, "V8": False}


def test_load_scenarios_suites(tmp_path: Path):
    def put(op, sid, **extra):
        path = tmp_path / op / f"{sid}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"id": sid, "operation": op, **extra}), encoding="utf-8")

    put("chat_intent", "chat_intent.a.b")
    put("agent_turn", "agent_turn.a.b", regression="R1")
    put("agent_turn", "agent_turn.a.c", regression="")
    ids = lambda suite: [s["id"] for s in golden.load_scenarios(tmp_path, suite)]  # noqa: E731
    assert ids("all") == ["agent_turn.a.b", "agent_turn.a.c", "chat_intent.a.b"]
    assert ids("agent_turn") == ["agent_turn.a.b", "agent_turn.a.c"]
    assert ids(golden.REGRESSIONS_SUITE) == ["agent_turn.a.b"]
    assert ids("route_description") == []
    assert golden.load_scenarios(tmp_path)[0]["_path"] == str(tmp_path / "agent_turn" / "agent_turn.a.b.json")
