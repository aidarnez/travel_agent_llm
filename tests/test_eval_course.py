"""Курс: V10 must_include, V11 arrival_departure, метрики и сценарии набора course (без БД и сети)."""
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import eval_integration as cli  # noqa: E402

from app.eval import checks, course  # noqa: E402
from app.eval import integration as I
from app.eval import metrics as M
from app.eval.renderers import render  # noqa: E402


def item(day, title, start="10:00", duration=60, *, uid=None, attr=None, **extra):
    data = {"duration_min": duration, **extra}
    if uid is not None:
        data["hybrid_uid"] = uid
    if attr is not None:
        data["attraction_id"] = attr
    return {"day": day, "position": extra.pop("position", 0) if isinstance(extra, dict) else 0,
            "title": title, "start_time": start, "kind": "place", "data": data}


# ---------- V10 must_include ----------

def test_v10_pass_by_attraction_id_and_hybrid_uid():
    items = [item(1, "A", attr="kazan_001"), item(1, "B", uid="node930000")]
    res = course.must_include(["kazan_001", "node930000"], items)
    assert res.check.id == "V10" and res.check.passed
    assert res.included == ("kazan_001", "node930000")
    assert res.missing == () and res.rate == 1.0


def test_v10_negative_control_missing_uid_is_named():
    """Негативный контроль: план без обязательного uid и без отказа → fail с этим uid."""
    items = [item(1, "A", attr="kazan_001")]
    res = course.must_include(["kazan_001", "kazan_002"], items)
    assert not res.check.passed
    assert res.missing == ("kazan_002",)
    assert "kazan_002" in res.check.detail
    assert res.rate == 0.5


def test_v10_explicit_refusal_by_uid_or_title_or_global():
    missing = ["kazan_002"]
    assert course.must_include(missing, [], meta={"hybrid": {"unresolved": ["не влезло: kazan_002"]}}).check.passed
    titled = course.must_include(missing, [], meta={"hybrid": {"decisions": [
        {"kind": "kept", "title": "Мечеть Кул-Шариф", "reason": "нет времени"}]}},
        titles={"kazan_002": "Мечеть Кул-Шариф"})
    assert titled.excused == ("kazan_002",) and titled.included == ()
    # глобальный отказ «уберите часть мест или добавьте дни» (текст InvalidPlan/LLMError)
    refusal = course.must_include(missing, [], refusals=[
        "Не удалось вместить все места с учётом расписаний и дороги. Уберите часть мест или добавьте дни."])
    assert refusal.check.passed and refusal.excused == ("kazan_002",)
    # stats.rejected тоже считается сигналом
    assert course.must_include(["x"], [], stats={"rejected": [{"reason": "закрыто x"}]}).check.passed


def test_v10_empty_and_rate_and_non_text_dedup():
    assert course.must_include([], []).check.passed
    assert course.must_include([], []).rate is None
    res = course.must_include(["a", "a", "b"], [{"data": {"hybrid_uid": "a"}}])
    assert res.required == ("a", "b") and res.included == ("a",)


def test_v10_ignores_warning_without_uid():
    res = course.must_include(["kazan_002"], [item(1, "A", attr="kazan_001")],
                              meta={"hybrid": {"warnings": ["Даты не выбраны."]}})
    assert not res.check.passed


# ---------- V11 arrival_departure ----------

BOUNDS = [(600, 720)]


def test_v11_pass_inside_window_boundaries_inclusive():
    ok = course.arrival_departure([item(1, "A", "10:00", 60), item(1, "B", "11:00", 60)], bounds=BOUNDS)
    assert ok.check.id == "V11" and ok.check.passed and ok.checked == 2
    assert ok.bounds == ((600, 720),)


def test_v11_negative_control_night_arrival_0100():
    """Негативный контроль: пункт в 01:00 при окне ночного приезда с 02:45 → fail."""
    night = [(165, 1440)]
    res = course.arrival_departure([item(1, "Ночная прогулка", "01:00", 30)], bounds=night)
    assert not res.check.passed
    assert res.violations[0].day == 1 and res.violations[0].start == 60
    assert "01:00" in res.check.detail and "02:45" in res.check.detail


def test_v11_negative_control_after_departure_and_buffer():
    """Негативный контроль: пункт, заканчивающийся после отъезда-буфера → fail."""
    res = course.arrival_departure([item(3, "Поздний музей", "11:00", 100)], bounds=[(0, 1440), (0, 1440), (0, 735)])
    assert not res.check.passed
    assert res.violations[0].day == 3 and res.violations[0].end == 760
    # ровно до границы (end == hi) — проходит
    bounds3 = [(0, 1440), (0, 1440), (0, 735)]
    assert course.arrival_departure([item(3, "Успел", "10:35", 100)], bounds=bounds3).check.passed


def test_v11_day_without_window_and_missing_start_time():
    no_window = course.arrival_departure([item(2, "A"), item(2, "B")], bounds=BOUNDS)
    assert not no_window.check.passed
    missing = course.arrival_departure(
        [{"day": 1, "title": "Без времени", "data": {"duration_min": 60}}], bounds=BOUNDS)
    assert not missing.check.passed and missing.violations[0].start is None
    # день без пунктов, но окна нет — тоже нарушение (для каждого дня есть окно)
    short = course.arrival_departure([item(1, "A")], bounds=BOUNDS, days=2)
    assert not short.check.passed and any(v.day == 2 for v in short.violations)


def test_v11_duration_extends_past_window():
    res = course.arrival_departure([item(1, "Долгий", "11:30", 45)], bounds=BOUNDS)
    assert not res.check.passed and res.violations[0].end == 735


def test_windows_from_tickets_matches_personal_trip_bounds():
    tickets = {"outbound": {"mode": "rail", "time": 885, "buffer": 45, "offset": 0},
               "return": {"mode": "rail", "time": 1060, "buffer": 45, "offset": 0}}
    assert course.windows_from_tickets(tickets, 3) == ((930, 1440), (0, 1440), (0, 1015))
    night = {"outbound": {"mode": "rail", "time": 120, "buffer": 45, "offset": 0},
             "return": {"mode": "rail", "time": 1060, "buffer": 45, "offset": 0}}
    assert course.windows_from_tickets(night, 3)[0] == (165, 1440)
    with pytest.raises(ValueError):
        course.windows_from_tickets({"outbound": {"time": "x"}}, 1)


def test_resolve_windows_priority_and_meta():
    meta = {"brief": {"days": 3},
            "hybrid": {"tickets": {"outbound": {"time": 120, "buffer": 45, "offset": 0},
                                   "return": {"time": 1060, "buffer": 45, "offset": 0}}}}
    bounds, source = course.resolve_windows(True, meta)
    assert source == "hybrid.tickets" and bounds[0] == (165, 1440) and len(bounds) == 3
    assert course.resolve_windows({"bounds": [[600, 720]]}, meta)[1] == "bounds"
    tickets = {"outbound": {"time": 600, "buffer": 0, "offset": 0}, "return": {"time": 1200, "buffer": 0, "offset": 0}}
    assert course.resolve_windows({"tickets": tickets, "days": 1}, meta)[1] == "tickets"
    assert course.resolve_windows(True, {"brief": {"days": 2}})[0] is None
    choice = {"outbound": {"arrival_at": "2030-06-14T02:00:00"},
              "return": {"departure_at": "2030-06-16T13:00:00"}}
    bounds, source = course.resolve_windows(True, {"brief": {"days": 3, "start_date": "2030-06-14",
                                                             "end_date": "2030-06-16"},
                                                    "ticket_choice": choice})
    assert source == "ticket_choice" and bounds[0] == (165, 1440) and bounds[-1] == (0, 735)


def test_check_arrival_departure_wrappers():
    assert course.check_arrival_departure([item(1, "A")], bounds=BOUNDS).passed
    assert course.check_arrival_departure([item(1, "A")], tickets={"outbound": {"time": 600, "buffer": 0}}).passed
    assert not course.check_arrival_departure([item(1, "A")], meta={"brief": {"days": 1}}).passed
    assert course.check_arrival_departure([item(1, "A")], bounds=[[600, 720]], days=1).passed
    assert course.check_arrival_departure([item(2, "A")], bounds=[[600, 720]]).passed is False


def test_item_data_accepts_objects_and_planitem_agent_data():
    class Obj:
        data = {"hybrid_uid": "u1"}

    class Agent:
        _agent_data = {"attraction_id": "u2"}

    assert course.item_uids([Obj(), Agent(), {"attraction_id": "u3", "hybrid_uid": "u4"}]) == {"u1", "u2", "u3", "u4"}
    assert course.item_uids([object()]) == set()


def test_validation_of_expect_shapes():
    assert course.validate_must_include({"place_ids": ["a"]}) == []
    assert course.validate_must_include({"place_ids": []})
    assert course.validate_must_include({"place_ids": ["a"], "bogus": 1})
    assert course.validate_must_include("a")
    assert course.validate_arrival_departure(True) == []
    assert course.validate_arrival_departure({"bounds": [[0, 1440]], "days": 1}) == []
    bad = course.validate_arrival_departure({"bounds": [[10, 5]], "days": 0, "bogus": 1})
    assert len(bad) == 3
    assert course.validate_arrival_departure("x")


# ---------- реестр ----------

def test_v10_v11_registered_only_for_course():
    # Фаза 4: V10/V11 (и V6) стали доступны golden — только для course_plan (живой гибрид).
    assert checks.CHECKS["V10"].source == "course" and checks.CHECKS["V10"].golden is True
    assert checks.CHECKS["V11"].source == "course" and checks.CHECKS["V11"].golden is True
    assert "V10" in checks.golden_check_ids() and "V11" in checks.golden_check_ids()
    plan_ids = [cid for cid, _ in checks.checks_by_source("plan")]
    assert plan_ids == ["V1", "V2", "V3", "V4", "V5"]  # V1–V5 не изменились
    assert "V10" in checks.check_docs() and "V11" in checks.check_docs()


# ---------- шаг интеграции: expect.must_include / arrival_departure ----------

def test_check_course_step_plan_and_refusal():
    trip = {"items": [item(1, "A", "10:00", 60, attr="kazan_001")],
            "meta": {"brief": {"days": 1}, "hybrid": {"warnings": []}}}
    fails, info = I.check_course_step({"must_include": {"place_ids": ["kazan_001"]},
                                       "arrival_departure": {"bounds": [[600, 720]], "days": 1}},
                                      {"trip": trip})
    assert fails == [] and info["flags"] == {"V10": True, "V11": True}
    assert info["must_include"]["included"] == ["kazan_001"] and info["arrival_departure"]["checked"] == 1
    # нет плана: 502 с явным отказом проходит V10 (все uid в excused), но не V11
    fails, info = I.check_course_step({"must_include": {"place_ids": ["kazan_001", "kazan_003"]},
                                       "arrival_departure": True},
                                      {"detail": "Не удалось вместить все места. Уберите часть мест или добавьте дни."})
    assert any("arrival_departure" in f for f in fails) and not any("V10" in f for f in fails)
    assert info["must_include"]["excused"] == ["kazan_001", "kazan_003"]
    assert info["flags"]["V10"] is True and info["flags"]["V11"] is False
    # без отказа и без плана V10 падает с перечнем uid
    fails, _ = I.check_course_step({"must_include": {"place_ids": ["kazan_001"]}}, {"detail": "сбой"})
    assert any("V10" in f and "kazan_001" in f for f in fails)
    # trip_from_body: сам TripDetail тоже подходит
    assert I.trip_from_body(trip) == trip and I.trip_from_body({"detail": "x"}) is None


def test_course_summary_merges_last_state_and_flags():
    infos = [{"course": {"must_include": {"required": ["a", "b"], "included": ["a"], "excused": ["b"],
                                          "missing": []}, "flags": {"V10": True}}},
             {"course": {"must_include": {"required": ["a", "b"], "included": ["a", "b"], "excused": [],
                                          "missing": []}, "flags": {"V10": True},
                          "arrival_departure": {"violations": [{"day": 1}], "checked": 2,
                                                "bounds": [[600, 720]], "source": "bounds"}}}]
    summary = I.course_summary(infos)
    assert summary["must_include"] == {"required": 2, "included": 2, "excused": 0, "missing": 0, "rate": 1.0}
    assert summary["arrival_departure"]["violations"] == 1 and summary["arrival_departure"]["days"] == 1
    assert summary["checks"] == {"V10": True}
    assert I.course_summary([]) is None
    events = [{"event": "trip_planned", "checks": {"V1": True}}, {"event": "trip_created"}]
    annotated = I.annotate_course_events(events, {"checks": {"V10": True, "V11": False}})
    assert annotated[0]["checks"] == {"V1": True, "V10": True, "V11": False}
    assert annotated[1] == events[1] and "V10" not in events[0]["checks"]
    assert I.annotate_course_events(events, None)[0]["checks"] == {"V1": True}


def test_course_block_and_metrics():
    r1 = {"course": {"label": True, "must_include": {"required": 2, "included": 1, "excused": 1, "missing": 0},
                     "arrival_departure": {"violations": 2, "checked": 4, "days": 2},
                     "checks": {"V10": True, "V11": False}}}
    r2 = {"course": {"label": True, "must_include": {"required": 2, "included": 2, "excused": 0, "missing": 0},
                     "arrival_departure": {"violations": 0, "checked": 3, "days": 1},
                     "checks": {"V10": True, "V11": True}}}
    block = I.course_block([r1, r2])
    # satisfied = included + excused: явный отказ — правильное поведение, а не потеря
    assert block["labeled"] == 2 and block["must_include"]["rate"] == 1.0
    assert block["arrival_departure"] == {"violations": 2, "checked": 7, "days": 3}
    assert block["checks"] == {"V10": True, "V11": False}
    assert I.course_block([{"id": "x"}]) is None

    ctx = M.Context(results=[r1, r2], by_id={}, scenarios={}, requested=[], calls=[], judge_calls=[],
                    total_cost=0.0, judge_cost=0.0, candidate_cost=0.0, unknown_cost_calls=0)
    values = {m.id: m.value(ctx) for m in M.registry(group="integration")}
    assert values["must_include_rate"] == 1.0     # (included 3 + excused 1) / required 4
    assert values["must_include_included"] == 3
    assert values["must_include_excused"] == 1
    assert values["must_include_missing"] == 0
    assert values["arrival_departure_violations"] == 2
    assert values["course_scenarios"] == 2
    # missing не считается удовлетворённым: (1+0)/2 = 0.5
    missing = M.Context(results=[{"course": {"label": True, "must_include": {
        "required": 2, "included": 1, "excused": 0, "missing": 1}}}],
        by_id={}, scenarios={}, requested=[], calls=[], judge_calls=[], total_cost=0.0,
        judge_cost=0.0, candidate_cost=0.0, unknown_cost_calls=0)
    assert {m.id: m.value(missing) for m in M.registry(group="integration")}["must_include_rate"] == 0.5
    assert _course_value(missing, "must_include_missing") == 1
    empty = M.Context(results=[], by_id={}, scenarios={}, requested=[], calls=[], judge_calls=[], total_cost=0.0,
                      judge_cost=0.0, candidate_cost=0.0, unknown_cost_calls=0)
    ev = {m.id: m.value(empty) for m in M.registry(group="integration")}
    assert ev["must_include_rate"] is None and ev["arrival_departure_violations"] is None
    assert ev["must_include_included"] is None and ev["must_include_excused"] is None
    assert ev["must_include_missing"] is None
    assert ev["course_scenarios"] == 0
    for mid in ("must_include_rate", "must_include_included", "must_include_excused", "must_include_missing",
                "arrival_departure_violations", "course_scenarios"):
        metric = next(m for m in M.METRICS if m.id == mid)
        assert metric.group == "integration" and metric.section == "course"
    assert M.SECTIONS["course"] == "Курс: план поездки"


def _course_value(ctx, mid):
    return next(m for m in M.registry(group="integration") if m.id == mid).value(ctx)


# ---------- набор course ----------

def test_course_suite_has_six_valid_labeled_scenarios():
    scenarios = I.load_scenarios("course")
    assert {s["id"] for s in scenarios} == {
        "course.must_include_all", "course.must_include_conflict",
        "course.night_arrival_no_plans_before_checkin", "course.early_departure_buffer",
        "course.wishes_respected", "course.day_bounds_respected"}
    assert all(s.get("course") is True for s in scenarios)
    for s in scenarios:
        assert I.validate_scenario(s) == [], s["id"]
    by_id = {s["id"]: s for s in scenarios}
    assert "V10" in by_id["course.must_include_all"]["expect_checks"]
    assert "V11" in by_id["course.night_arrival_no_plans_before_checkin"]["expect_checks"]
    assert "V11" in by_id["course.early_departure_buffer"]["expect_checks"]
    assert "V11" in by_id["course.day_bounds_respected"]["expect_checks"]
    assert by_id["course.must_include_conflict"]["steps"][-1]["expect"]["status"] == 502
    assert by_id["course.must_include_conflict"]["expect_checks"] == []
    # все наборы видны селектору, course — отдельный набор
    assert "course" in I.suites() and "chat" in I.suites()


def test_course_scenario_uses_dates_and_tickets_for_windows():
    s = next(x for x in I.load_scenarios("course") if x["id"] == "course.night_arrival_no_plans_before_checkin")
    expect = s["steps"][-1]["expect"]
    assert expect["arrival_departure"]["bounds"][0] == [165, 1440]
    assert expect["json"]["trip.meta.hybrid.tickets.outbound.time"] == 120


def test_validate_scenario_rejects_course_expect_without_label_and_bad_shapes():
    s = copy.deepcopy(I.load_scenarios("course")[0])
    s.pop("course")
    assert any("course" in e for e in I.validate_scenario(s))
    s = copy.deepcopy(I.load_scenarios("course")[0])
    s["steps"][-1]["expect"]["must_include"] = {"place_ids": []}
    assert any("must_include" in e for e in I.validate_scenario(s))
    s = copy.deepcopy(I.load_scenarios("course")[0])
    s["steps"][-1]["expect"]["arrival_departure"] = {"bounds": [[10, 5]]}
    assert any("arrival_departure" in e for e in I.validate_scenario(s))
    s = copy.deepcopy(I.load_scenarios("course")[0])
    s["course"] = "yes"
    assert any("course: bool" in e for e in I.validate_scenario(s))


def test_cli_label_selector_dry_run(capsys):
    assert cli.main(["--suite", "course", "--dry-run"]) == 0
    assert "course.must_include_all" in capsys.readouterr().out
    assert cli.main(["--label", "course", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert out.count("шагов") == 6
    assert cli.main(["--suite", "course", "--label", "course", "--only", "night", "--dry-run"]) == 0
    assert cli.main(["--label", "no-such-label", "--dry-run"]) == 2


def _result(sid, *, ok=True, **kw):
    base = {"id": sid, "operation": "integration", "repeat": 0, "pass": ok, "failed": [] if ok else ["шаг 1: x"],
            "outcome": "ok", "calls": 0, "cost_rub": 0.0, "judge_requested": False, "judge": None, "steps": 2,
            "db_items": 4, "db": {"trips": 1}, "llm_canned": 0, "network_blocked": 0, "network_served": {},
            "events": {}, "description": None, "regression": None}
    return {**base, **kw}


def test_report_renders_course_section_and_metrics():
    results = [_result("course.must_include_all", db_items=22, steps=1,
                       course={"label": True, "must_include": {"required": 3, "included": 3, "excused": 0,
                                                                "missing": 0, "rate": 1.0},
                               "checks": {"V10": True}})]
    report = I.build_report(results, [], run_id="r", suite="course", db_url="postgresql+asyncpg://u:p@h:1/d",
                            alembic_head="0015")
    md, html, js = (render(fmt, report) for fmt in ("md", "html", "json"))
    assert "## Курс: план поездки" in md
    assert "Курс: план поездки" in html
    assert report["metric_values"]["must_include_rate"]["value"] == 1.0
    assert report["metric_values"]["course_scenarios"]["value"] == 1
    assert report["course"]["must_include"]["required"] == 3
    assert report["scenarios"]["course.must_include_all"]["course"]["label"] is True
    assert "must_include_rate" in js and "course_scenarios" in js
    assert report["metric_values"]["must_include_included"]["value"] == 3
    assert report["metric_values"]["must_include_excused"]["value"] == 0
    assert report["metric_values"]["must_include_missing"]["value"] == 0
    assert report["metrics"]["must_include_included"] == 3
    for mid in ("must_include_rate", "must_include_included", "must_include_excused", "must_include_missing"):
        assert mid in js and report["metric_docs"]
    assert "must_include_included" in md and "must_include_excused" in md and "must_include_missing" in md

    # явный отказ (conflict): included=0, excused=3 → satisfied 3/3 = 1.0 (не потеря)
    refused = _result("course.must_include_conflict", course={
        "label": True, "must_include": {"required": 3, "included": 0, "excused": 3, "missing": 0, "rate": 1.0},
        "checks": {"V10": True}})
    conflict = I.build_report([refused], [], run_id="r3", suite="course",
                              db_url="postgresql+asyncpg://u:p@h:1/d", alembic_head="0015")
    assert conflict["metric_values"]["must_include_rate"]["value"] == 1.0
    assert conflict["metric_values"]["must_include_included"]["value"] == 0
    assert conflict["metric_values"]["must_include_excused"]["value"] == 3
    assert conflict["metric_values"]["must_include_missing"]["value"] == 0
    assert conflict["course"]["must_include"]["rate"] == 1.0

    # отчёт без курса тоже содержит раздел (метрики пусты), но без course-блока
    plain = I.build_report([_result("chat.a")], [], run_id="r2", suite="chat",
                           db_url="postgresql+asyncpg://u:p@h:1/d", alembic_head="0015")
    assert "course" not in plain
    assert "Курс: план поездки" in render("md", plain)
    assert plain["metric_values"]["must_include_included"]["value"] is None
