"""Фаза 4: живые golden-этапы — чистые helpers (учёт стоимости гибрида, правила expect, сценарии).

Без сети, БД и модели: handlers проверяются живым прогоном, здесь — контракт событий/схем, на которых он стоит.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from app.eval import checks, golden, live_stages


def test_hybrid_stage_operation_names():
    assert live_stages.hybrid_label("K-concept") == "concept"
    assert live_stages.hybrid_operation("K-concept") == "hybrid_concept"
    assert live_stages.hybrid_operation("K-days_2") == "hybrid_days"
    assert live_stages.hybrid_operation("world-review") == "hybrid_review"
    assert live_stages.hybrid_operation("K-enrich") == "hybrid_enrich"
    assert live_stages.hybrid_operation("K-repair") == "hybrid_repair"
    assert live_stages.hybrid_operation("K-web") == "hybrid_web"
    # Неизвестная метка не теряется: становится hybrid_<label> (видно в отчёте).
    assert live_stages.hybrid_operation("K-something") == "hybrid_something"


def test_record_hybrid_calls_emits_llm_call_completed_with_cost(monkeypatch):
    from app import perf
    from app.hybrid import provider

    record = {
        "id": "prov-1", "stage": "K-days_1", "model": "qwen/qwen3.8-flash", "finish": "stop", "seconds": 1.5,
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost_rub": 0.123},
        "content": "{}", "citations": [],
    }
    calls = []

    def fake_request(self, stage, system, payload, web=False, limit=2500, *, timeout=25):
        calls.append((stage, web))
        return record

    monkeypatch.setattr(provider.Client, "request", fake_request)
    events = []
    monkeypatch.setattr(perf, "event", lambda name, **fields: events.append({"event": name, **fields}))
    with live_stages.record_hybrid_calls("req-1", "run-1"):
        got = provider.Client("k").request("K-days_1", "sys", {}, limit=10)
    assert got is record and calls == [("K-days_1", False)]
    (event,) = events
    assert event["event"] == "llm_call_completed"
    assert event["request_id"] == "req-1" and event["run_id"] == "run-1"
    assert event["operation"] == "hybrid_days" and event["label"] == "days_1"
    assert event["transport"] == "hybrid" and event["cost_rub"] == 0.123
    assert event["cost_source"] == "provider" and event["input_tokens"] == 100
    assert "content" not in event and "system" not in event   # тексты промптов в события не идут
    assert provider.Client.request is fake_request            # обёртка снята


def test_record_hybrid_calls_failure_is_unknown_cost(monkeypatch):
    from app import perf
    from app.hybrid import provider

    def boom(self, stage, system, payload, web=False, limit=2500, *, timeout=25):
        raise TimeoutError("deadline")

    monkeypatch.setattr(provider.Client, "request", boom)
    events = []
    monkeypatch.setattr(perf, "event", lambda name, **fields: events.append({"event": name, **fields}))
    with live_stages.record_hybrid_calls("req-2", None):
        with pytest.raises(TimeoutError):
            provider.Client("k").request("K-web", "sys", {}, web=True)
    (event,) = events
    assert event["event"] == "llm_call_completed" and event["operation"] == "hybrid_web"
    assert event["cost_rub"] is None and event["cost_source"] == "unknown"
    assert event["request_id"] == "req-2" and event["run_id"] == ""


def test_fields_rule_is_subset_semantics():
    expect = {"fields": {"actions": ["plan"], "brief": {"destination": "Казань", "days": 2}, "flag": None},
              "min_fields": {"options": 1, "sources": 2}}
    observed = {"outcome": "ok", "actions": ["plan", "hotel"],
                "brief": {"destination": "Казань", "days": 2, "pace": "relaxed"},
                "flag": None, "options": 3, "sources": 2}
    assert golden.check_expect(expect, observed) == []
    bad = {"outcome": "ok", "actions": ["hotel"], "brief": None, "flag": True, "options": 0, "sources": 1}
    failed = golden.check_expect(expect, bad)
    assert any(line.startswith("actions=") for line in failed)
    assert any(line.startswith("brief=") for line in failed)
    assert any(line.startswith("flag=") for line in failed)
    assert "options=0 (< 1)" in failed and "sources=1 (< 2)" in failed
    # Нет поля в наблюдении — провал, а не молчаливое совпадение.
    assert golden.check_expect({"fields": {"absent": 1}}, observed) == ["absent=<нет>"]
    assert golden.check_expect({"min_fields": {"absent": 1}}, observed) == ["absent=<нет>"]


def test_fields_rule_validation():
    data = copy.deepcopy(golden.load_scenarios(suite="dialogue_actions")[0])
    data["expect"]["fields"] = ["не", "объект"]
    assert any("expect.fields must be an object" in e for e in golden.validate_scenario(data))
    data["expect"]["fields"] = {"actions": ["plan"]}
    data["expect"]["min_fields"] = {"days": "много"}
    errors = golden.validate_scenario(data)
    assert any("expect.min_fields: значения — числа" in e for e in errors)
    data["expect"]["min_fields"] = {"days": 1}
    assert golden.validate_scenario(data) == []


def test_course_rules_only_for_course_plan():
    other = copy.deepcopy(golden.load_scenarios(suite="dialogue_actions")[0])
    other["expect"]["must_include"] = {"place_ids": ["kazan_001"]}
    other["expect"]["arrival_departure"] = True
    errors = golden.validate_scenario(other)
    assert any("must_include only for course_plan" in e for e in errors)
    assert any("arrival_departure only for course_plan" in e for e in errors)
    course = copy.deepcopy(golden.load_scenarios(suite="course_plan")[0])
    course["expect"]["arrival_departure"] = {"bounds": [[10, 5]]}
    errors = golden.validate_scenario(course)
    assert any("arrival_departure.bounds" in e for e in errors)
    course["expect"]["must_include"] = {"place_ids": []}
    assert any("must_include.place_ids" in e for e in golden.validate_scenario(course))


def test_course_limits_and_checks_are_available_only_there():
    course = copy.deepcopy(golden.load_scenarios(suite="course_plan")[0])
    course["expect"]["max_calls"] = 24
    course["expect"]["max_cost_rub"] = 12
    course["expect"]["checks_pass"] = list(checks.golden_check_ids())
    assert golden.validate_scenario(course) == []
    course["expect"]["max_calls"] = 97   # ретраи repair/enrich: 12 попыток × concept/days/… → лимит 96
    assert any("must be int 0..96" in e for e in golden.validate_scenario(course))
    course["expect"]["max_calls"] = 24
    course["expect"]["max_cost_rub"] = 31
    assert any("must be a number in (0, 30]" in e for e in golden.validate_scenario(course))
    old = copy.deepcopy(golden.load_scenarios(suite="agent_turn")[0])
    old["expect"]["max_calls"] = 11   # старые операции: лимит не ослаблен
    assert any("must be int 0..10" in e for e in golden.validate_scenario(old))
    old["expect"]["max_calls"] = 1
    old["expect"]["checks_pass"] = ["V1"]
    assert golden.validate_scenario(old) == []


def test_error_must_match_requires_explicit_refusal_reason():
    # course_plan.conflict: не любой LLMError, а именно явный отказ «Уберите часть мест / добавьте дни».
    expect = {"outcome": "error", "error_must_match": ["Уберите часть мест", "добавьте дни"],
              "max_calls": 24, "max_cost_rub": 4}
    ok = {"outcome": "error", "reason": "Не удалось вместить все места. Уберите часть мест или добавьте дни."}
    assert golden.check_expect(expect, ok) == []
    bad = golden.check_expect(expect, {"outcome": "error", "reason": "любая другая ошибка сети"})
    assert any(line.startswith("reason!~") for line in bad), bad
    assert golden.check_expect({"error_must_match": ["x"]}, {"outcome": "ok"}) == []   # не error — правило молчит
    data = copy.deepcopy(golden.load_scenarios(suite="course_plan")[0])
    data["expect"]["error_must_match"] = ["("]
    assert any("bad regex" in e for e in golden.validate_scenario(data))
    conflict = next(s for s in golden.load_scenarios(suite="course_plan") if "conflict" in s["id"])
    assert conflict["expect"]["error_must_match"]


def test_course_must_include_rule_checks_v10_flag():
    expect = {"must_include": {"place_ids": ["kazan_001"]}, "arrival_departure": True}
    assert golden.check_expect(expect, {"outcome": "ok", "checks": {"V10": True, "V11": True}}) == []
    failed = golden.check_expect(expect, {"outcome": "ok", "checks": {"V10": False, "V11": False}})
    assert failed == ["V10=False", "V11=False"]


def test_live_scenarios_exist_two_per_operation_and_course_has_six():
    for op in ("dialogue_actions", "route_intent", "route_edit_intent", "semantic_edit",
               "chat_web_search", "map_web_search"):
        scenarios = golden.load_scenarios(suite=op)
        assert len(scenarios) >= 2, op
    course = golden.load_scenarios(suite="course_plan")
    assert len(course) >= 6
    for scenario in golden.load_scenarios():
        if scenario["operation"] in live_stages.NEW_OPERATIONS:
            # живая модель: сценарий обязан назвать операции, которые должны реально вызваться
            assert scenario["expect"].get("fields", {}).get("operations"), scenario["id"]
            for error in golden.validate_scenario(scenario, path=Path(scenario["_path"])):
                raise AssertionError((scenario["id"], error))
            assert scenario["operation"] in checks.OPERATIONS


def test_aux_operations_are_documented_separately():
    # AUX активны, но не выбирают места/дни: задокументированы в матрице docs/eval.md, не в golden OPERATIONS.
    assert checks.AUX_OPERATIONS == ("regional_hubs", "destinations", "planning_chat", "place_photo",
                                     "multicity_intent")
    assert not set(checks.AUX_OPERATIONS) & set(checks.OPERATIONS)
    doc = (Path(__file__).resolve().parents[1] / "docs" / "eval.md").read_text(encoding="utf-8")
    for op in checks.AUX_OPERATIONS:
        assert op in doc, op


def test_scenario_trip_builds_rich_items():
    scenario = golden.load_scenarios(suite="route_edit_intent")[0]
    trip = live_stages.scenario_trip(scenario["input"]["trip"], assign_ids=True)
    assert trip.destination == "Казань" and trip.status == "planned"
    assert [item.id for item in trip.items] == [1, 2, 3, 4]
    first = trip.items[0]
    assert first.data["duration_min"] == 60 and first.data["hybrid_role"] == "museum"
    assert first.start_time.strftime("%H:%M") == "10:00"
    assert first.lat == pytest.approx(55.7985)
    semantic = golden.load_scenarios(suite="semantic_edit")[0]
    db_trip = live_stages.scenario_trip(semantic["input"]["trip"])
    assert db_trip.start_date.isoformat() == "2030-06-14"
    assert db_trip.items[0].id is None   # id назначит БД


def test_scenario_trip_skips_unnamed_items_and_copies_duration():
    trip = live_stages.scenario_trip({"brief": {"destination": "Казань", "days": 1},
                                      "items": [{"title": "A", "duration_min": 45},
                                                {"title": "", "duration_min": 10}, "bad"]})
    assert len(trip.items) == 1 and trip.items[0].data["duration_min"] == 45


def test_null_session_returns_empty_rows():
    session = live_stages.NullSession()

    async def probe():
        rows = await session.scalars(object())
        assert rows.all() == []
        await session.flush()
        await session.delete(object())
        assert await session.scalar(object()) is None

    asyncio.run(probe())


def test_env_override_restores_values(monkeypatch):
    monkeypatch.setenv("PLACES_WEB_SEARCH_ENABLED", "false")
    with live_stages.env_override({"PLACES_WEB_SEARCH_ENABLED": "true"}):
        assert __import__("os").environ["PLACES_WEB_SEARCH_ENABLED"] == "true"
    assert __import__("os").environ["PLACES_WEB_SEARCH_ENABLED"] == "false"


def test_live_stages_scenarios_have_no_canned_answers():
    for op in live_stages.NEW_OPERATIONS:
        for scenario in golden.load_scenarios(suite=op):
            raw = json.loads(Path(scenario["_path"]).read_text(encoding="utf-8"))
            assert "llm" not in raw and "hybrid" not in raw and "web" not in raw and "mcp" not in raw
            assert scenario["expect"].get("max_calls", 0) >= 1
