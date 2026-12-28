"""Судья итогового маршрута (app/eval/route_judge.py, scripts/eval_judge_route.py, --judge курса).

Рубрика j2 и контекст brief+required+windows, кэш и бюджет, калибровка good > bad на замоканном судье,
отчёт route_judge_mean и гейт route_judge_min. Сеть не трогаем: post_chat подменяется.
Живой smoke — отдельный тест с маркером slow и RUN_LIVE_JUDGE=1 (по умолчанию пропускается).
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.eval import gate as G
from app.eval import integration as I
from app.eval import judge as J
from app.eval import route_judge as RJ
from app.eval.renderers import render

ROOT = Path(__file__).resolve().parents[1]
CALIB = ROOT / "eval" / "judge_calibration"
sys.path.insert(0, str(ROOT / "scripts"))
import eval_integration as cli  # noqa: E402
import eval_judge_route as route_cli  # noqa: E402

GOOD = {"relevance": 4, "grounded": 5, "rules": 3, "wishes": 4, "timing": 2, "language": 5}
HIGH = {"relevance": 5, "grounded": 5, "rules": 4, "wishes": 5, "timing": 4, "language": 5}
LOW = {"relevance": 3, "grounded": 4, "rules": 4, "wishes": 1, "timing": 1, "language": 4}


def _reply(scores, cost=0.01):
    return {"choices": [{"message": {"content": json.dumps(scores)}}], "usage": {"cost_rub": cost}}


def _fixture(name):
    return json.loads((CALIB / name).read_text(encoding="utf-8"))


def _target(name, artifact="план", context=None):
    return RJ.Target(name, artifact, context if context is not None else {})


def test_rubric_j2_weights_and_prompt():
    assert J.RUBRIC_VERSION == "j2"
    assert list(J.CRITERIA) == ["relevance", "grounded", "rules", "wishes", "timing", "language"]
    assert J.CRITERIA == {"relevance": 0.2, "grounded": 0.3, "rules": 0.15, "wishes": 0.15,
                          "timing": 0.1, "language": 0.1}
    assert sum(J.CRITERIA.values()) == pytest.approx(1.0)
    for word in ("wishes", "timing", "обязательн", "интересы", "темп", "дет", "приезда", "часов работы",
                 "переезд"):
        assert word in J._SYSTEM, word
    assert "wishes" in J._SYSTEM.split("JSON-объектом")[-1]
    assert J.weighted_total(dict.fromkeys(J.CRITERIA, 5)) == 5.0
    assert J.weighted_total(GOOD) == pytest.approx(4.05)
    # j2 читает новый ключ wishes/timing: старые 4-критериальные баллы невалидны
    assert J.parse_verdict({"relevance": 4, "grounded": 5, "rules": 3, "language": 5}) is None


def test_plan_messages_include_brief_required_and_windows():
    fixture = _fixture("good_kazan.json")
    context = {**fixture["context"], "known_places": ["Казанский кремль", "Мечеть Кул-Шариф"]}
    messages = J.build_messages("plan", RJ.artifact_text(fixture["artifact"]), context)
    assert "wishes" in messages[0]["content"] and "timing" in messages[0]["content"]
    user = messages[1]["content"]
    for needle in ("Казань", "Музеи", "relaxed", '"children": 0', "kazan_002", "Мечеть Кул-Шариф",
                   '"arrival": "09:00"', '"departure": "18:00"', "Казанский кремль", "known_places"):
        assert needle in user, needle


def test_brief_allowlist_required_and_windows_context():
    brief = RJ.brief_for_judge({"destination": "Казань", "days": 2, "interests": ["Музеи"],
                                "pace": "relaxed", "children": 1, "api_key": "SECRET", "tokens": ["x"],
                                "origin": "Москва", "transport": "поезд"})
    assert "api_key" not in brief
    assert "SECRET" not in json.dumps(brief, ensure_ascii=False) and "tokens" not in brief
    assert brief["destination"] == "Казань" and brief["children"] == 1 and brief["interests"] == ["Музеи"]
    assert brief["origin"] == "Москва" and brief["transport"] == "поезд"
    empty = RJ.brief_for_judge(None)
    assert {"destination", "days", "interests", "pace", "children"} <= set(empty)
    assert empty["interests"] == [] and empty["children"] == 0 and empty["pace"] is None

    assert RJ.required_for_judge(["u1", "u2", "u1"], {"u1": "Место"}) == [
        {"uid": "u1", "title": "Место"}, {"uid": "u2", "title": None}]
    windows = RJ.window_context([[540, 1440], [0, 1080]], "bounds")
    assert windows["arrival"] == "09:00" and windows["departure"] == "18:00"
    assert windows["bounds"] == [[540, 1440], [0, 1080]] and windows["source"] == "bounds"
    assert RJ.window_context(None)["bounds"] == [] and RJ.window_context(None)["arrival"] is None
    assert RJ.known_places_for_judge([" Б ", "А", "Б", "", None]) == ["А", "Б"]
    assert RJ.known_places_for_judge("Казань") == ["Казань"] and RJ.known_places_for_judge(None) == []
    assert RJ.plan_context()["known_places"] == []


def test_plan_artifact_from_trip_and_artifact_record():
    fixture = _fixture("good_kazan.json")
    trip = {"destination": "Казань", "meta": {"brief": fixture["context"]["brief"]},
            "items": [
                {"day": 2, "position": 1, "title": "Улица Баумана", "kind": "place", "start_time": "14:30:00",
                 "location_name": "Казань", "data": {"duration_min": 60, "attraction_id": "kazan_004"}},
                {"day": 1, "position": 0, "title": "Казанский кремль", "kind": "place", "start_time": "10:00",
                 "data": {"duration_min": 90, "hybrid_uid": "kazan_001"}},
            ]}
    days = RJ.plan_artifact_from_trip(trip)
    assert [day["day"] for day in days] == [1, 2]
    first = days[0]["items"][0]
    assert (first["time"], first["duration_min"], first["uid"], first["title"]) == (
        "10:00", 90, "kazan_001", "Казанский кремль")
    assert days[1]["items"][0]["uid"] == "kazan_004"
    assert RJ.titles_from_artifact(days)["kazan_001"] == "Казанский кремль"
    target = RJ.target_from_record({"id": "course.x", "artifact": days, "context": fixture["context"]})
    assert target is not None and target.scenario == "course.x"
    assert json.loads(target.artifact) == days
    assert RJ.target_from_record({"id": "course.x", "artifact": None, "context": None}) is None

    record = RJ.artifact_record("course.x", trip, brief=fixture["context"]["brief"],
                                required_ids=["kazan_001", "kazan_004"], titles={"kazan_004": "Баумана"},
                                windows=RJ.window_context([[540, 1440], [0, 1080]], "bounds"),
                                known_places=["Казанский кремль", "Казанский кремль", "Улица Баумана"])
    assert record["id"] == "course.x" and record["context"]["brief"]["destination"] == "Казань"
    assert {r["uid"] for r in record["context"]["required"]} == {"kazan_001", "kazan_004"}
    assert record["context"]["required"][0]["title"] == "Казанский кремль"
    assert record["context"]["required"][1]["title"] == "Баумана"
    assert record["context"]["windows"]["arrival"] == "09:00"
    assert record["context"]["known_places"] == ["Казанский кремль", "Улица Баумана"]
    assert RJ.window_context_for({"days": 1}, spec={"bounds": [[540, 1440]]}, days=1)["arrival"] == "09:00"


def test_judge_targets_cache_cost_and_mean(tmp_path):
    cache = tmp_path / "judge.sqlite3"
    targets = [_target("s1", "план 1"), _target("s2", "план 2")]
    post = AsyncMock(side_effect=[_reply(GOOD, 0.02), _reply(GOOD, 0.03)])
    with patch("app.llm_transport.post_chat", post):
        first = asyncio.run(RJ.judge_targets(targets, model="m1", cache_path=cache, max_cost_rub=1.0))
    assert post.await_count == 2 and {c.kwargs["label"] for c in post.await_args_list} == {"judge"}
    assert first["route_judge_mean"] == pytest.approx(4.05)
    assert (first["judge_calls"], first["cache_hits"], first["judged"]) == (2, 0, 2)
    assert first["cost_rub"] == pytest.approx(0.05)
    assert [v["status"] for v in first["verdicts"]] == ["judged", "judged"]
    assert not first["budget_exceeded"] and first["stop_reason"] is None
    with patch("app.llm_transport.post_chat", AsyncMock(side_effect=AssertionError("должен быть кэш"))):
        again = asyncio.run(RJ.judge_targets(targets, model="m1", cache_path=cache, max_cost_rub=1.0))
    assert (again["judge_calls"], again["cache_hits"], again["cost_rub"]) == (0, 2, 0.0)
    assert again["route_judge_mean"] == first["route_judge_mean"]
    assert [v["status"] for v in again["verdicts"]] == ["cached", "cached"]


def test_budget_stops_before_next_call_and_reports_code_2(tmp_path):
    calls = []

    async def fake(kind, artifact, context, *, model, cache_path, strict):
        calls.append(artifact)
        return J.Verdict(GOOD, 4.05, model, "j2", False, cost_rub=0.6)

    targets = [_target(f"s{i}", f"план {i}") for i in range(3)]
    out = asyncio.run(RJ.judge_targets(targets, model="m", cache_path=tmp_path / "c.sqlite3", max_cost_rub=0.5,
                                       judge_fn=fake, is_cached_fn=lambda *a, **k: False))
    assert len(calls) == 1 and out["budget_exceeded"] and "превышен" in out["stop_reason"]
    assert [v["status"] for v in out["verdicts"]] == ["judged", "skipped", "skipped"]
    assert out["judge_calls"] == 1 and out["cost_rub"] == 0.6 and out["route_judge_mean"] == 4.05
    zero = asyncio.run(RJ.judge_targets(targets, model="m", cache_path=None, max_cost_rub=0.0,
                                        judge_fn=fake, is_cached_fn=lambda *a, **k: False))
    assert (zero["judge_calls"], zero["budget_exceeded"], all(v["status"] == "skipped"
                                                              for v in zero["verdicts"])) == (0, True, True)
    assert "исчерпан" in zero["stop_reason"]


def _run_dir(tmp_path, *, good=True, embedded=False):
    run_dir = tmp_path / ("embedded" if embedded else "run")
    run_dir.mkdir(parents=True, exist_ok=True)
    fixture = _fixture("good_kazan.json")
    report = {"schema": "eval_integration/1", "run_id": "r1", "suite": "course", "scenarios": {
        "course.good": {"operation": "integration", "pass_rate": 1.0, "course": {"label": True}},
        "course.conflict": {"operation": "integration", "pass_rate": 1.0, "course": {"label": True}},
    }}
    if embedded:
        report["route_judge_mean"] = 4.05
        report["route_judge"] = {"mean": 4.05, "judged": 1, "rubric": "j2", "model": "m1", "cost_rub": 0.01}
        report["scenarios"]["course.good"]["route_judge"] = {
            "total": 4.05, "scores": GOOD, "cached": False, "cost_rub": 0.01, "model": "m1", "rubric": "j2"}
    (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    if good:
        record = {"id": "course.good", "artifact": fixture["artifact"], "context": fixture["context"]}
        (run_dir / "artifacts.jsonl").write_text(
            json.dumps(record, ensure_ascii=False) + "\n"
            + json.dumps({"id": "course.conflict", "artifact": None, "context": None}) + "\n", encoding="utf-8")
    return run_dir, report, fixture


def test_cli_run_dir_caches_and_prints(tmp_path, capsys):
    run_dir, _report, fixture = _run_dir(tmp_path)
    cache = tmp_path / "judge.sqlite3"
    post = AsyncMock(return_value=_reply(GOOD, 0.01))
    with patch("app.llm_transport.post_chat", post):
        code = route_cli.main(["--run-dir", str(run_dir), "--judge-cache", str(cache), "--max-cost-rub", "3"])
    stdout = capsys.readouterr().out
    assert code == 0 and post.await_count == 1
    assert "G2_route course.good: 4.050 (судья)" in stdout
    assert "G2_route course.conflict: пропущен" in stdout
    assert "G2_route (route_judge_mean): 4.050 по 1 сценариям" in stdout
    payload = json.loads((run_dir / "judge_verdicts.json").read_text(encoding="utf-8"))
    assert payload["schema"] == "eval_judge_route/1" and payload["rubric"] == "j2"
    assert payload["route_judge_mean"] == 4.05 and payload["judged"] == 1 and payload["scenarios"] == 2
    assert payload["cost_rub"] == pytest.approx(0.01) and payload["judge_calls"] == 1
    assert [v["status"] for v in payload["verdicts"]] == ["judged", "skipped"]
    assert payload["verdicts"][1]["reason"] == "нет финального плана"
    assert payload["verdicts"][0]["scores"] == GOOD
    # --report берёт artifacts.jsonl рядом; тёплый кэш — 0 вызовов
    with patch("app.llm_transport.post_chat", AsyncMock(side_effect=AssertionError("кэш должен быть тёплым"))):
        code = route_cli.main(["--report", str(run_dir / "report.json"), "--judge-cache", str(cache)])
    assert code == 0
    again = json.loads((run_dir / "judge_verdicts.json").read_text(encoding="utf-8"))
    assert (again["judge_calls"], again["cache_hits"], again["cost_rub"]) == (0, 1, 0.0)
    assert again["route_judge_mean"] == 4.05


def test_cli_budget_zero_and_report_only_without_artifacts(tmp_path, capsys):
    run_dir, _report, _fixture = _run_dir(tmp_path)
    cache = tmp_path / "judge.sqlite3"
    post = AsyncMock(side_effect=AssertionError("при бюджете 0 вызовов быть не должно"))
    with patch("app.llm_transport.post_chat", post):
        code = route_cli.main(["--run-dir", str(run_dir), "--judge-cache", str(cache), "--max-cost-rub", "0"])
    assert code == 2 and post.await_count == 0
    payload = json.loads((run_dir / "judge_verdicts.json").read_text(encoding="utf-8"))
    assert payload["budget_exceeded"] and "исчерпан" in payload["stop_reason"]
    assert payload["judge_calls"] == 0 and payload["route_judge_mean"] is None
    assert [v["status"] for v in payload["verdicts"]] == ["skipped", "skipped"]

    # --report без artifacts.jsonl, но с route_judge из --judge — свод без вызовов судьи
    embedded_dir, _report, _fixture = _run_dir(tmp_path, good=False, embedded=True)
    with patch("app.llm_transport.post_chat", post):
        code = route_cli.main(["--report", str(embedded_dir / "report.json")])
    assert code == 0 and post.await_count == 0
    embedded = json.loads((embedded_dir / "judge_verdicts.json").read_text(encoding="utf-8"))
    assert embedded["route_judge_mean"] == 4.05 and embedded["verdicts"][0]["total"] == 4.05
    assert embedded["verdicts"][0]["status"] == "judged"

    # без artifacts и без встроенных вердиктов — конфигурационная ошибка 2
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "report.json").write_text(json.dumps({"schema": "eval_integration/1", "scenarios": {
        "course.good": {"course": {"label": True}}}}), encoding="utf-8")
    assert route_cli.main(["--report", str(bare / "report.json")]) == 2


def test_calibration_fixtures_and_mocked_good_gt_bad(tmp_path):
    good, bad = _fixture("good_kazan.json"), _fixture("bad_kazan.json")
    assert good["label"] == "good" and bad["label"] == "bad"
    assert good["context"] == bad["context"]
    required = {row["uid"] for row in good["context"]["required"]}
    good_uids = {item["uid"] for day in good["artifact"] for item in day["items"] if item.get("uid")}
    bad_uids = {item["uid"] for day in bad["artifact"] for item in day["items"] if item.get("uid")}
    assert required <= good_uids and "kazan_002" not in bad_uids       # обязательное место пропущено
    bad_times = {item["time"] for day in bad["artifact"] for item in day["items"]}
    assert "07:00" in bad_times and "23:30" in bad_times               # до приезда и ночью
    bounds = good["context"]["windows"]["bounds"]
    day1 = good["artifact"][0]["items"]
    assert all(540 <= int(item["time"][:2]) * 60 + int(item["time"][3:5])
               and int(item["time"][:2]) * 60 + int(item["time"][3:5]) + item["duration_min"] <= bounds[0][1]
               for item in day1)
    # «Музеи» в интересах: хороший план содержит музеи, плохой — только рестораны
    assert any("музей" in item["title"].lower() for item in day1 + good["artifact"][1]["items"])
    assert not any("музей" in item["title"].lower() for day in bad["artifact"] for item in day["items"])
    assert all("ресторан" in item["title"].lower() for item in bad["artifact"][1]["items"])

    cache = tmp_path / "judge.sqlite3"
    post = AsyncMock(side_effect=[_reply(HIGH), _reply(LOW)])
    good_artifact, bad_artifact = RJ.artifact_text(good["artifact"]), RJ.artifact_text(bad["artifact"])
    with patch("app.llm_transport.post_chat", post):
        good_v = asyncio.run(J.judge("plan", good_artifact, good["context"], model="m1", cache_path=cache,
                                     strict=True))
        bad_v = asyncio.run(J.judge("plan", bad_artifact, bad["context"], model="m1", cache_path=cache,
                                    strict=True))
    assert good_v is not None and bad_v is not None and good_v.total > bad_v.total
    assert good_v.total == pytest.approx(4.75) and bad_v.total == pytest.approx(3.05)
    assert post.await_count == 2
    assert good_v.rubric == "j2" and good_v.model == "m1"
    with patch("app.llm_transport.post_chat", AsyncMock(side_effect=AssertionError("должен быть кэш"))):
        again = asyncio.run(J.judge("plan", good_artifact, good["context"], model="m1", cache_path=cache))
    assert again is not None and again.cached and again.total == good_v.total


@pytest.mark.slow
@pytest.mark.skipif(os.getenv("RUN_LIVE_JUDGE") != "1",
                    reason="живой smoke: RUN_LIVE_JUDGE=1 pytest -m slow tests/test_eval_route_judge.py")
def test_live_smoke_good_gt_bad():
    """Один живой smoke калибровки j2 (2 вызова судьи, кэшируются в eval/.cache/judge.sqlite3)."""
    from app.config import get_settings
    cache = Path(os.getenv("JUDGE_CACHE") or J.DEFAULT_CACHE_PATH)
    good, bad = _fixture("good_kazan.json"), _fixture("bad_kazan.json")
    model = os.getenv("JUDGE_MODEL") or get_settings().judge_model
    good_v = asyncio.run(J.judge("plan", RJ.artifact_text(good["artifact"]), good["context"], model=model,
                                 cache_path=cache, strict=True))
    bad_v = asyncio.run(J.judge("plan", RJ.artifact_text(bad["artifact"]), bad["context"], model=model,
                                cache_path=cache, strict=True))
    print("live smoke:", model, "good", good_v.total, good_v.scores, good_v.cost_rub,
          "bad", bad_v.total, bad_v.scores, bad_v.cost_rub)
    assert good_v.total > bad_v.total


def _result(sid, *, route_judge=None, course=None, **kw):
    base = {"id": sid, "operation": "integration", "repeat": 0, "pass": True, "failed": [], "outcome": "ok",
            "calls": 0, "cost_rub": 0.0, "judge_requested": False, "judge": None, "steps": 1, "db_items": 1,
            "db": {}, "llm_canned": 0, "network_blocked": 0, "network_served": {}, "events": {},
            "description": None, "regression": None}
    if course is not None:
        base["course"] = course
    if route_judge is not None:
        base["route_judge"] = route_judge
    return {**base, **kw}


def test_course_report_route_judge_metric_render_and_gate(tmp_path):
    scores = GOOD

    def rj(total):
        return {"total": total, "scores": scores, "cached": False, "cost_rub": 0.02,
                "model": "m1", "rubric": "j2"}

    results = [_result("course.a", course={"label": True}, route_judge=rj(4.0)),
               _result("course.b", course={"label": True}, route_judge=rj(3.0))]
    report = I.build_report(results, [], run_id="r", suite="course", db_url="postgresql+asyncpg://u:p@h:1/d",
                            alembic_head="0015")
    assert report["route_judge_mean"] == 3.5
    assert report["route_judge"]["judged"] == 2 and report["route_judge"]["mean"] == 3.5
    assert report["route_judge"]["cost_rub"] == pytest.approx(0.04)
    assert report["metric_values"]["route_judge_mean"]["value"] == 3.5
    assert report["metrics"]["route_judge_mean"] == 3.5
    assert report["scenarios"]["course.a"]["route_judge"]["total"] == 4.0
    md, html, _js = (render(fmt, report) for fmt in ("md", "html", "json"))
    assert "судья маршрута" in md and "4.000" in md and "G2_route" in md
    assert "судья маршрута" in html and "G2_route" in html
    policy = json.loads((ROOT / "eval" / "policy.json").read_text(encoding="utf-8"))
    row = next(r for r in G.evaluate(report, None, policy, strict=True)["gates"] if r["id"] == "route_judge_min")
    assert (row["status"], row["value"], row["blocks"]) == (G.PASS, 3.5, False)

    low = I.build_report([_result("course.a", course={"label": True}, route_judge=rj(3.49))], [],
                         run_id="r2", suite="course", db_url="postgresql+asyncpg://u:p@h:1/d", alembic_head="0015")
    result = G.evaluate(low, None, policy, strict=True, only=["route_judge_min"])
    assert result["blocking_failed"] == ["route_judge_min"]
    # без route_judge (прогон без --judge) поля нет — гейт skip и не блокирует даже strict
    plain = I.build_report([_result("course.a", course={"label": True})], [], run_id="r3", suite="course",
                           db_url="postgresql+asyncpg://u:p@h:1/d", alembic_head="0015")
    assert "route_judge_mean" not in plain and "route_judge" not in plain
    assert plain["metric_values"]["route_judge_mean"]["value"] is None
    result = G.evaluate(plain, None, policy, strict=True, only=["route_judge_min"])
    gate_row = next(r for r in result["gates"] if r["id"] == "route_judge_min")
    assert (gate_row["status"], gate_row["blocks"], result["exit_code"]) == (G.SKIP, False, 0)
    assert "только если поле есть" in gate_row["detail"]


def test_gate_min_and_if_present_rules():
    policy = {"version": 1, "gates": [
        {"id": "rj", "applies_to": ["eval_integration/1"], "metric": "route_judge_mean", "min": 3.5,
         "if_present": True, "blocking": True}]}
    assert G.validate_policy(policy) == []
    for bad in (
        {"version": 1, "gates": [{"id": "rj", "metric": "route_judge_mean", "min": 3.5, "if_present": "yes",
                                  "blocking": True}]},
        {"version": 1, "gates": [{"id": "rj", "min": 3.5, "blocking": True}]},
        {"version": 1, "gates": [{"id": "rj", "min": -1, "metric": "m", "blocking": True}]},
        {"version": 1, "gates": [{"id": "rj", "min_pass_rate": 1.0, "suite": "regressions",
                                  "if_present": True, "blocking": True}]},
    ):
        assert G.validate_policy(bad), bad
    missing = {"schema": "eval_integration/1", "metric_values": {}}
    assert G.applies(policy["gates"][0], missing) is False
    assert G.evaluate(missing, None, policy, strict=True)["exit_code"] == 0
    none_value = {"schema": "eval_integration/1", "metric_values": {"route_judge_mean": {"value": None}}}
    assert G.evaluate(none_value, None, policy, strict=True)["exit_code"] == 0
    ok_report = {"schema": "eval_integration/1", "metric_values": {"route_judge_mean": {"value": 3.5}}}
    ok = G.evaluate(ok_report, None, policy, strict=True)
    assert (ok["exit_code"], ok["gates"][0]["status"]) == (0, G.PASS)
    low_report = {"schema": "eval_integration/1", "metric_values": {"route_judge_mean": {"value": 3.499}}}
    low = G.evaluate(low_report, None, policy, strict=True)
    assert (low["exit_code"], low["gates"][0]["status"]) == (1, G.FAIL)


def test_apply_route_judge_attaches_verdicts_to_results(tmp_path):
    """eval_integration --judge: финальные планы из artifacts.jsonl → route_judge у results, свод и файл."""
    run_dir, _report, fixture = _run_dir(tmp_path)
    results = [_result("course.good", course={"label": True}),
               _result("course.conflict", course={"label": True})]
    cache = tmp_path / "judge.sqlite3"
    post = AsyncMock(return_value=_reply(GOOD, 0.01))
    with patch("app.llm_transport.post_chat", post):
        outcome = cli.apply_route_judge(run_dir, results, cache_path=cache, model="m1", max_cost_rub=3.0)
    assert post.await_count == 1 and outcome["route_judge_mean"] == 4.05
    assert results[0]["route_judge"]["total"] == 4.05 and results[0]["route_judge"]["model"] == "m1"
    assert "route_judge" not in results[1] and "route_judge_error" not in results[1]
    payload = json.loads((run_dir / "judge_verdicts.json").read_text(encoding="utf-8"))
    assert payload["route_judge_mean"] == 4.05 and [v["status"] for v in payload["verdicts"]] == ["judged", "skipped"]
    report = I.build_report(results, [], run_id="r", suite="course", db_url="postgresql+asyncpg://u:p@h:1/d",
                            alembic_head="0015")
    assert report["route_judge_mean"] == 4.05 and report["scenarios"]["course.good"]["route_judge"]["cached"] is False
    # повторный --judge с тёплым кэшем — 0 вызовов судьи и cached=True
    results2 = [_result("course.good", course={"label": True})]
    with patch("app.llm_transport.post_chat", AsyncMock(side_effect=AssertionError("кэш должен быть тёплым"))):
        again = cli.apply_route_judge(run_dir, results2, cache_path=cache, model="m1", max_cost_rub=3.0)
    assert (again["judge_calls"], again["cache_hits"]) == (0, 1)
    assert results2[0]["route_judge"]["cached"] is True


def test_append_artifact_from_runner_infos(tmp_path):
    """IntegrationRunner._append_artifact: brief+required+windows из сценарных expect и финального плана."""
    trip = {"destination": "Казань", "meta": {"brief": {"destination": "Казань", "days": 1, "interests": ["Музеи"],
                                                        "pace": "relaxed", "children": 0},
                                              "hybrid": {"secret_internal": "не для судьи"}},
            "items": [{"day": 1, "position": 0, "title": "Казанский кремль", "kind": "place",
                       "start_time": "10:00", "data": {"duration_min": 90, "attraction_id": "kazan_001"}}]}
    infos = [{"final_plan": trip,
              "course_expect": {"must_include": {"place_ids": ["kazan_001", "kazan_004"],
                                                 "titles": {"kazan_001": "Кремль из сценария"}},
                                "arrival_departure": {"bounds": [[540, 1440]]}}}]
    scenario = {"id": "course.x", "steps": [{"request": {"json": {"brief": {"destination": "Казань", "days": 1}}}}]}
    runner = I.IntegrationRunner(db=None, run_dir=tmp_path)   # _append_artifact не трогает БД
    runner._append_artifact(scenario, infos)
    line = (tmp_path / "artifacts.jsonl").read_text(encoding="utf-8").strip()
    record = json.loads(line)
    assert record["id"] == "course.x"
    assert record["artifact"][0]["items"][0] == {"time": "10:00", "duration_min": 90,
                                                "title": "Казанский кремль"}   # компактно: без uid/адреса
    context = record["context"]
    assert context["brief"] == {"destination": "Казань", "days": 1, "interests": ["Музеи"], "pace": "relaxed",
                                "children": 0}
    assert context["required"] == [{"uid": "kazan_001", "title": "Кремль из сценария"},
                                   {"uid": "kazan_004", "title": "Улица Баумана"}]
    assert context["windows"]["arrival"] == "09:00" and context["windows"]["bounds"] == [[540, 1440]]
    assert "Казанский кремль" in context["known_places"] and "Ресторан «Волга»" in context["known_places"]
    assert all(isinstance(name, str) and name for name in context["known_places"])
    dump = json.dumps(record, ensure_ascii=False)
    assert "secret_internal" not in dump and "hybrid" not in dump
    # сценарий без плана → запись с artifact/context = None
    runner._append_artifact({"id": "course.conflict"}, [])
    lines = (tmp_path / "artifacts.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[-1]) == {"id": "course.conflict", "artifact": None, "context": None}
