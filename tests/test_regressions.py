"""Регрессии из инцидентов (P5): реестр R1–R10 ↔ сценарии golden/integration, селектор `regressions`,
известные падения (known_failure), блок отчёта и метрики. Без сети, БД и LLM."""
import copy
import sys
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_integration  # noqa: E402
import eval_run  # noqa: E402

from app.eval import golden, integration, metrics, regressions  # noqa: E402
from app.eval.contract import validate_report  # noqa: E402
from app.eval.renderers import render  # noqa: E402

# Где закреплён каждый инцидент (задача P5): набор → id сценария
EXPECTED = {
    "R1": {"agent_force_plan.discovery.nn_three_days", "routes.v5_duplicates_vladimir"},
    "R2": {"web.chat_bad_request_400"},
    "R3": {"web.chat_timeout"},
    "R4": {"chat_intent.llm.add_traveler", "chat_intent.llm.child_traveler"},
    "R5": {"agent_turn.transport.morning_preference", "bookings.unknown_ids_dropped"},
    "R6": {"agent_turn.planned.edit_keeps_days", "chat.empty_trip_keeps_route"},
    "R7": {"routes.isolated_place_vyborg"},
    "R8": {"chat.plan_without_dates_keeps_dates"},
    "R9": {"chat.patch_dates_updates_brief"},
    "R10": {"bookings.single_flight"},
    # известное продуктовое расхождение: hybrid build отбрасывает ticket_searches/hotel_search/ticket_ids
    "R11": {"bookings.checkout_links", "bookings.choice_shapes_route", "bookings.tutu_disabled"},
    "R13": {"routes.route_edit_conflict"},
}
# R6–R9 исправлены в P7: известных падений нет (новый known_failure — только с причиной и отдельной задачей)
KNOWN_FAILURES = set()
FIXED_IN_P7 = {"chat.empty_trip_keeps_route", "routes.isolated_place_vyborg", "chat.plan_without_dates_keeps_dates",
               "chat.patch_dates_updates_brief"}


@pytest.fixture(scope="module")
def corpus():
    return regressions.corpus()


# ---------- реестр ↔ сценарии ----------

def test_every_incident_has_its_scenarios(corpus):
    got: dict[str, set[str]] = {}
    for e in corpus:
        got.setdefault(e["regression"], set()).add(e["id"])
    assert got == EXPECTED
    assert set(regressions.INCIDENTS) == {f"R{n}" for n in range(1, 12)} | {"R13"}


def test_coverage_is_complete_and_matches_where(corpus):
    cov = regressions.coverage(corpus)
    assert cov["known"] == 1.0
    assert cov["covered"] == list(regressions.INCIDENTS)
    assert cov["missing"] == [] and cov["gaps"] == []   # нет «висящих» инцидентов и пропущенных прогонов


def test_no_dangling_regression_ids(corpus):
    assert all(regressions.is_incident(e["regression"]) for e in corpus)
    # каждый сценарий, у которого regression не пуст, — в корпусе
    golden_ids = {s["id"] for s in golden.load_scenarios() if s.get("regression")}
    integ_ids = {s["id"] for name in integration.suites() for s in integration.load_scenarios(name)
                 if s.get("regression")}
    assert golden_ids | integ_ids == {e["id"] for e in corpus}


def test_golden_selector_returns_exactly_regressions():
    selected = golden.load_scenarios(suite="regressions")
    assert {s["id"] for s in selected} == {sid for ids in EXPECTED.values() for sid in ids
                                            if sid.split(".")[0] not in integration.suites()}
    assert all(s.get("regression") for s in selected)
    assert "regressions" in eval_run.SUITES


def test_integration_selector_returns_exactly_regressions():
    selected = eval_integration.load("regressions", None)
    want = {sid for ids in EXPECTED.values() for sid in ids if sid.split(".")[0] in integration.suites()}
    assert {s["id"] for s in selected} == want
    assert {eval_integration.source_suite(s) for s in selected} == {"chat", "routes", "web", "bookings"}
    assert eval_integration._parser().parse_args(["--suite", "regressions"]).suite == ["regressions"]


def test_known_failures_are_explicit(corpus):
    marked = {e["id"] for e in corpus if e["known_failure"]}
    assert marked == KNOWN_FAILURES
    assert all("вопрос владельцу" in e["known_failure"] for e in corpus if e["known_failure"])
    assert FIXED_IN_P7 <= {e["id"] for e in corpus}   # сценарии остались, сняты только пометки
    for e in corpus:
        if e["known_failure"]:
            assert e["kind"] == "integration" and len(e["known_failure"]) > 20


def test_free_text_regression_moved_to_description():
    for name in integration.suites():
        for s in integration.load_scenarios(name):
            assert s.get("regression") is None or regressions.is_incident(s["regression"]), s["id"]


# ---------- схема ----------

@pytest.mark.parametrize("patch, needle", [
    ({"regression": "R99"}, "regression"),
    ({"regression": "свободный текст"}, "regression"),
    ({"regression": None, "known_failure": "баг"}, "known_failure: только у сценария с regression"),
    ({"regression": "R8", "known_failure": " "}, "known_failure: null или причина"),
])
def test_integration_schema_rejects_bad_marks(patch, needle):
    s = copy.deepcopy(next(x for x in integration.load_scenarios("chat") if x["id"] == "chat.discovery_to_plan_kazan"))
    s.update(patch)
    assert any(needle in e for e in integration.validate_scenario(s)), integration.validate_scenario(s)


def test_golden_schema_accepts_regression_but_not_known_failure():
    s = copy.deepcopy(golden.load_scenarios(suite="chat_intent")[0])
    s["regression"] = "R4"
    assert golden.validate_scenario(s) == []
    s["regression"] = "R0"
    assert any("regression" in e for e in golden.validate_scenario(s))
    s.update(regression="R4", known_failure="x")
    errors = golden.validate_scenario(s)
    assert any("known_failure" in e for e in errors)


# ---------- статусы, блок отчёта, метрики ----------

def _res(sid, ok, reg="R1", kf=None):
    return {"id": sid, "operation": "integration", "repeat": 0, "pass": ok, "failed": [] if ok else ["x"],
            "outcome": "ok", "calls": 0, "cost_rub": 0.0, "judge_requested": False, "judge": None,
            "regression": reg, "known_failure": kf}


def test_status_xfail_xpass_not_run():
    assert regressions.status(None) == "not_run"
    assert regressions.status({"pass": True}) == "pass"
    assert regressions.status({"pass": False}) == "fail"
    assert regressions.status({"pass": False}, "баг") == "xfail"
    assert regressions.status({"pass": True}, "баг") == "xpass"


def test_block_counts_and_warnings():
    expected = [{"id": "a", "regression": "R1"}, {"id": "b", "regression": "R8", "known_failure": "баг"},
                {"id": "c", "regression": "R9", "known_failure": "баг"}, {"id": "d", "regression": "R2"},
                {"id": "e", "regression": "R3"}]
    results = [_res("a", True), _res("b", False, "R8", "баг"), _res("c", True, "R9", "баг"), _res("d", False, "R2")]
    block = regressions.block(results, expected, kind="integration", entries=expected)
    statuses = {r["scenario"]: r["status"] for r in block["rows"]}
    assert statuses == {"a": "pass", "b": "xfail", "c": "xpass", "d": "fail", "e": "not_run"}
    assert block["count"] == 4 and block["pass_rate"] == round(2 / 3, 4)   # xfail не в знаменателе
    assert block["not_run"] == ["e"] and block["xpass"] == ["c"] and block["failed"] == ["d"]
    assert [k["scenario"] for k in block["known_failures"]] == ["b"]
    text = "; ".join(regressions.warnings(block))
    assert "не запускались: e" in text and "known_failure прошёл" in text and "R8 b" in text
    assert "инциденты без сценария" in text   # entries покрывают только 4 инцидента из 10
    assert regressions.block([], [{"id": "x", "regression": None}], kind="golden") is None


def test_xfail_does_not_fail_the_run_or_pass_rate():
    results = [_res("a", True), _res("b", False, "R8", "баг")]
    assert integration.passed(results)
    assert not integration.passed([*results, _res("c", False)])
    ctx = metrics.build_context(results, [])
    assert metrics._scenario_pass(ctx) == [1.0]


def test_regression_metrics_in_both_reports_not_in_legacy_keys():
    ids = {"regressions_pass_rate", "regressions_count", "regressions_known", "regressions_known_failures"}
    assert ids <= {m.id for m in metrics.registry()} & {m.id for m in metrics.registry(group="integration")}
    assert all(not m.legacy for m in metrics.METRICS if m.id in ids)


def test_integration_report_has_regressions_section():
    scenarios = eval_integration.load("regressions", None)
    marked = {s["id"] for s in scenarios if s.get("known_failure")}
    assert not marked
    results = [{**_res(s["id"], s["id"] not in marked, s["regression"], s.get("known_failure")),
                "steps": 1, "db_items": 0, "db": {}, "llm_canned": 0, "network_blocked": 0, "network_served": {},
                "events": {}} for s in scenarios]
    report = integration.build_report(results, [], run_id="r", suite="regressions", db_url="postgresql://u:p@h/db",
                                      alembic_head="0015", selected=scenarios)
    reg = report["regressions"]
    assert {k["scenario"] for k in reg["known_failures"]} == marked
    assert reg["xpass"] == [] and reg["failed"] == [] and reg["not_run"] == []
    assert reg["pass_rate"] == 1.0
    assert report["metric_values"]["regressions_known_failures"]["value"] == len(marked)
    md = render("md", report)
    assert f"известных падений — {len(marked)}" in md and "xfail (известное)" not in md


def test_integration_report_renders_known_failures():
    """Рендер xfail и «не запускался» — на синтетической пометке (в корпусе known_failure нет)."""
    scenarios = copy.deepcopy(eval_integration.load("regressions", None))
    marked = next(s for s in scenarios[1:] if s["id"] == "chat.plan_without_dates_keeps_dates")
    marked["known_failure"] = "синтетическое известное падение для проверки отчёта"
    known = {marked["id"]}
    results = [{**_res(s["id"], s["id"] not in known, s["regression"], s.get("known_failure")),
                "steps": 1, "db_items": 0, "db": {}, "llm_canned": 0, "network_blocked": 0, "network_served": {},
                "events": {}} for s in scenarios[1:]]   # первый — «не запускался»
    report = integration.build_report(results, [], run_id="r", suite="regressions", db_url="postgresql://u:p@h/db",
                                      alembic_head="0015", selected=scenarios)
    reg = report["regressions"]
    assert reg["not_run"] == [scenarios[0]["id"]]
    assert {k["scenario"] for k in reg["known_failures"]} == known
    values = report["metric_values"]
    assert values["regressions_known"]["value"] == 1.0
    assert values["regressions_count"]["value"] == len(scenarios) - 1
    assert values["regressions_known_failures"]["value"] == len(known)
    md = render("md", report)
    assert "## Регрессии из инцидентов" in md and "| R-id | сценарий | статус | что проверяет |" in md
    assert "xfail (известное)" in md and "**не запускался**" in md and "известных падений — 1" in md
    assert any("регрессии не запускались" in w for w in report["warnings"])
    assert not any("не прошли" in w for w in report["warnings"])


def test_golden_report_regressions_block_and_contract():
    selected = golden.load_scenarios(suite="regressions")
    results = [{"id": s["id"], "operation": s["operation"], "repeat": 0, "pass": True, "failed": [],
                "outcome": "ok", "calls": 1, "cost_rub": 0.01, "judge_requested": False, "judge": None,
                "regression": s["regression"]} for s in selected[:-1]]
    args = Namespace(suite="regressions", repeats=1, temperature=0.0)
    report = eval_run.summarize(results, [], model="m", judge_model="j", run_id="r", args=args, stop=None,
                                scenarios=selected)
    report["replay_of"] = None
    assert validate_report(report) == []
    assert report["regressions"]["not_run"] == [selected[-1]["id"]]
    assert "regressions_pass_rate" not in report["metrics"]
    md = render("md", report)
    assert "## Регрессии из инцидентов" in md


# ---------- новые проверки сценариев ----------

def test_check_trip_min_items_per_day():
    trip = {"items": [{"day": 1, "position": 0, "title": "A"}, {"day": 1, "position": 1, "title": "B"},
                      {"day": 2, "position": 0, "title": "C"}]}
    assert integration.check_trip(trip, {"min_items_per_day": 1}) == []
    assert integration.check_trip(trip, {"min_items_per_day": 2}) == ["trip: в днях меньше 2 пунктов: {2: 1}"]


def test_check_db_trip():
    row = {"start_date": "2027-06-14", "meta": {"brief": {"start_date": "2027-06-14"}}}
    assert integration.check_db_trip({"start_date": "2027-06-14", "meta.brief.start_date": "2027-06-14"}, row) == []
    assert integration.check_db_trip({"end_date": "2027-06-15"}, row) == ["db.trips.end_date=нет, ожидали '2027-06-15'"]
    assert integration.check_db_trip({"meta.brief.start_date": "2027-07-01"}, row) == [
        "db.trips.meta.brief.start_date='2027-06-14', ожидали '2027-07-01'"]
