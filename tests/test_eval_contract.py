"""Контракт report.json (app/eval/report.schema.json + app/eval/contract.py), HTML-инварианты, replay-smoke
(CI-гейт на committed-фикстуре без ключа) и Runner с явными зависимостями. Без сети."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_run  # noqa: E402  (scripts/ — не пакет)

from app.eval import contract, golden  # noqa: E402
from app.eval.fixtures import Fixtures  # noqa: E402
from app.eval.renderers import render  # noqa: E402

SMOKE = ROOT / "eval" / "fixtures" / "replay-smoke"
BASELINE = ROOT / "eval" / "baselines" / "qwen-qwen3.8-flash.json"


def _report(with_comparison: bool = True) -> dict:
    results = [{"id": "agent_turn.a", "operation": "agent_turn", "repeat": 0, "pass": True, "failed": [],
                "outcome": "ok", "calls": 1, "cost_rub": 0.5, "judge_requested": True,
                "judge": {"total": 4.0, "scores": {}, "cached": False}},
               {"id": "chat_intent.b", "operation": "chat_intent", "repeat": 0, "pass": False,
                "failed": ["intent=answer"], "outcome": "ok", "calls": 1, "cost_rub": 0.01,
                "judge_requested": False, "judge": None}]
    events = [{"event": "llm_call_completed", "request_id": "agent_turn.a#0", "cost_rub": 0.5},
              {"event": "llm_call_completed", "request_id": "agent_turn.a#0:judge", "cost_rub": 0.1},
              {"event": "llm_call_completed", "request_id": "chat_intent.b#0", "cost_rub": None}]
    args = type("A", (), {"suite": "all", "repeats": 1, "temperature": 0.0, "max_cost_rub": 60.0})()
    report = eval_run.summarize(results, events, model="m", judge_model="j", run_id="r1", args=args, stop=None)
    report["replay_of"] = None
    if with_comparison:
        report["comparison"] = eval_run.compare(report, json.loads(BASELINE.read_text(encoding="utf-8")), BASELINE)
    return report


class ContractTests(unittest.TestCase):
    def test_current_report_is_valid(self):
        self.assertEqual(contract.validate_report(_report(with_comparison=False)), [])
        self.assertEqual(contract.validate_report(_report()), [])   # comparison — необязателен, но если есть — по схеме
        self.assertEqual(contract.validate_report(json.loads((SMOKE / "report.json").read_text(encoding="utf-8"))),
                         [])

    def test_broken_report_is_caught(self):
        report = _report()
        del report["metrics"]["G1_pass_rate"]
        self.assertEqual(contract.validate_report(report), ["$.metrics: missing required 'G1_pass_rate'"])
        cases = {
            "$.metric_values.G1.unit": lambda r: r["metric_values"]["G1"].__setitem__("unit", "percent"),
            "$.metrics.G1_pass_ci95": lambda r: r["metrics"].__setitem__("G1_pass_ci95", [0.1]),
            "$.scenarios.agent_turn.a.errors": lambda r: r["scenarios"]["agent_turn.a"].__setitem__("errors", "0"),
            "$: unexpected key 'typo'": lambda r: r.__setitem__("typo", 1),
            "$.comparison.G1_pass_rate.verdict": lambda r: r["comparison"]["G1_pass_rate"].__setitem__("verdict", "?"),
            "$.repeats: expected integer, got bool": lambda r: r.__setitem__("repeats", True),
        }
        for needle, spoil in cases.items():
            with self.subTest(needle):
                report = _report()
                spoil(report)
                errors = contract.validate_report(report)
                self.assertTrue(errors and any(e.startswith(needle) for e in errors), errors)

    def test_unsupported_schema_keyword_is_an_error(self):
        with self.assertRaises(contract.SchemaError):
            contract.validate({"a": "x"}, {"type": "object", "properties": {"a": {"pattern": "^x$"}}})
        with self.assertRaises(contract.SchemaError):
            contract.validate(1, {"$ref": "other.json#/x"})

    def test_main_returns_5_and_still_writes_files_on_contract_violation(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch("app.eval.contract.validate_report", return_value=["$.metrics: boom"]):
            code, _out, err = _run_main(["--replay", str(SMOKE), "--format", "json", "--out-dir", tmp])
            self.assertEqual(code, eval_run.EXIT_CONTRACT)
            self.assertIn("КОНТРАКТ report.json нарушен", err)
            [run_dir] = Path(tmp).iterdir()
            self.assertEqual({p.name for p in run_dir.glob("report.*")}, {"report.json", "report.md", "report.html"})


class HtmlSnapshotTests(unittest.TestCase):
    """Не полный HTML, а инварианты: standalone-документ без внешних скриптов, с G1 и легендой."""

    def test_html_invariants(self):
        report = _report()
        html = render("html", report)
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertNotIn("<script src=", html)
        self.assertNotIn("<link rel=\"stylesheet\"", html)
        self.assertIn("Как читать метрики", html)
        self.assertIn("G1 pass rate", html)
        self.assertIn(f"{report['metrics']['G1_pass_rate']:.3f}", html)
        self.assertIn("Сравнение с baseline", html)
        self.assertTrue(html.rstrip().endswith("</html>"))


def _run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    post = AsyncMock(side_effect=AssertionError("replay-smoke не должен вызывать модель"))
    from app.config import get_settings
    get_settings.cache_clear()
    try:
        with patch.dict(os.environ, {"POLZA_API_KEY": ""}), patch("app.llm_transport.post_chat", post), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = eval_run.main(argv)
    finally:
        get_settings.cache_clear()
    assert post.await_count == 0
    return code, out.getvalue(), err.getvalue()


class ReplaySmokeGateTests(unittest.TestCase):
    """CI-гейт: `eval_run.py --replay eval/fixtures/replay-smoke` без POLZA_API_KEY — 0 вызовов, 0 ₽, код 0."""

    def test_committed_fixture_replays_offline(self):
        artifacts = eval_run.load_artifacts(SMOKE)
        self.assertTrue(2 <= len(artifacts) <= 3)
        for record in artifacts.values():   # без текстов пользователей
            self.assertEqual(record["context"]["operation"], "route_description")
            self.assertNotIn("message", record["context"])
        cache_before = (SMOKE / eval_run.REPLAY_JUDGE_CACHE).read_bytes()
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = _run_main(["--replay", str(SMOKE), "--format", "json", "--out-dir", tmp])
            self.assertEqual(code, 0, err)
        self.assertEqual(os.getcwd(), cwd)   # main() не делает chdir
        report = json.loads(out)
        self.assertEqual(report["suite"], "route_description")   # набор — из report.json фикстуры
        self.assertEqual((report["metrics"]["llm_calls"], report["metrics"]["cost_rub_judge"]), (0, 0))
        self.assertEqual(report["metrics"]["judge_cache_hits"], len(artifacts))
        self.assertEqual(contract.validate_report(report), [])
        self.assertEqual((SMOKE / eval_run.REPLAY_JUDGE_CACHE).read_bytes(), cache_before)


class RunnerDependencyTests(unittest.IsolatedAsyncioTestCase):
    """Runner получает поиск/геокодинг/судью через конструктор; модули app не подменяются (кроме LLM)."""

    def test_eval_run_has_no_monkeypatch_or_chdir(self):
        source = (ROOT / "scripts" / "eval_run.py").read_text(encoding="utf-8")
        for banned in ("unittest.mock", "patch(", "os.chdir("):
            self.assertNotIn(banned, source)
        self.assertEqual(source.count("sys.path.insert("), 1)   # один раз, в _ensure_repo_on_path()

    def test_budget_stop_reason(self):
        budget = eval_run.Budget(max_calls=10, max_cost_rub=1.0)
        self.assertIsNone(budget.stop_reason(calls_done=5, spent_rub=0.5, need_calls=5, need_rub=0.5,
                                             scenario_id="s"))
        self.assertIn("бюджет вызовов", budget.stop_reason(calls_done=6, spent_rub=0, need_calls=5, need_rub=0,
                                                           scenario_id="s"))
        self.assertIn("бюджет денег", budget.stop_reason(calls_done=0, spent_rub=0.9, need_calls=1, need_rub=0.2,
                                                         scenario_id="s"))

    async def test_agent_search_goes_through_injected_fixtures(self):
        [scenario] = [s for s in golden.load_scenarios(suite="agent_turn") if s["id"].endswith("cheap_center")]
        fixtures = Fixtures()
        fixtures.use(scenario["tool_fixtures"])
        judge = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp:
            runner = eval_run.Runner(fixtures=fixtures, judge=judge, budget=eval_run.Budget(), run_id="t",
                                     run_dir=Path(tmp))
            seen = {}

            async def fake_llm(messages, *, tools=None, tool_handler=None, **_kw):
                if tools:
                    seen["tools"] = [t["function"]["name"] for t in tools or []]
                    seen["result"] = await tool_handler("search_hotels", {"city": "Казань", "check_in": "2030-05-04",
                                                                          "check_out": "2030-05-06"})
                    return {"reply": "Нашёл два варианта в центре.", "stage": "lodging", "hotel_ids": ["h-kzn-1"]}
                # Бриф полный (даты есть) — main принудительно просит маршрут вторым вызовом.
                return {"reply": "Готово, маршрут на два дня.", "stage": "planned", "trip": {
                    "title": "Казань на три дня", "destination": "Казань",
                    "start_date": "2030-05-04", "end_date": "2030-05-06",
                    "days": [
                        {"day": 1, "title": "Кремль и центр", "items": [
                            {"kind": "place", "title": "Казанский Кремль", "location_name": "Казанский Кремль",
                             "start_time": "10:00", "duration_minutes": 120},
                            {"kind": "place", "title": "Улица Баумана", "location_name": "Улица Баумана",
                             "start_time": "13:00", "duration_minutes": 90}]},
                        {"day": 2, "title": "Старая Казань", "items": [
                            {"kind": "place", "title": "Старо-Татарская слобода", "start_time": "10:00",
                             "duration_minutes": 120},
                            {"kind": "place", "title": "Озеро Кабан", "start_time": "13:00",
                             "duration_minutes": 90}]},
                        {"day": 3, "title": "Перед отъездом", "items": [
                            {"kind": "place", "title": "Площадь Тукая", "start_time": "10:00",
                             "duration_minutes": 30},
                            {"kind": "place", "title": "Парк Тысячелетия", "start_time": "11:00",
                             "duration_minutes": 60}]},
                    ]}}

            settings = SimpleSettings()
            with patch("app.agent.complete_json", new=fake_llm), patch("app.agent.get_settings", return_value=settings):
                observed, judged, context = await runner.run_agent_op(scenario, scenario["input"])
        self.assertEqual(seen["tools"], ["search_hotels"])
        self.assertIn("h-kzn-1", json.dumps(seen["result"], ensure_ascii=False))
        # оба пути поиска агента — presearch по брифу и вызов инструмента моделью — ушли в фикстуры
        self.assertEqual([s["tool"] for s in fixtures.served], ["search_hotels", "search_hotels"])
        self.assertIs(context["search_results"], fixtures.served)
        # контекст судьи плана: brief (5 полей) + required + windows (пустые, если мест/окон нет)
        self.assertTrue({"destination", "days", "interests", "pace", "children"} <= set(context["brief"]))
        self.assertEqual(context["required"], [])
        self.assertIn("windows", context)
        self.assertIn("known_places", context)
        self.assertEqual(observed["stage_out"], "planned")
        self.assertEqual(observed["plan_days"], 3)
        self.assertEqual(context["brief"]["days"], 3)
        self.assertEqual(observed["reply"], "Готово, маршрут на 3 дня.")
        self.assertEqual(judged[0], "plan")
        judge.assert_not_called()

    async def test_answer_uses_injected_place_lookup(self):
        from app import chat_consultation
        lookup = AsyncMock(return_value=None)
        cards = await chat_consultation.verified_cards({"places": [{"title": "Музей", "city": "Казань"}]}, {},
                                                       "Казань", place_lookup=lookup)
        self.assertEqual(cards, [])
        lookup.assert_awaited_once()


class SimpleSettings:
    """Минимум настроек для run_agent: инструменты включены, без размышлений."""
    tutu_enabled = True
    llm_reasoning_search = "none"
    llm_reasoning_plan = "low"

    def __getattr__(self, name):
        from app.config import Settings
        return Settings.model_fields[name].default


if __name__ == "__main__":
    unittest.main()
