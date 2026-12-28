"""Реестры eval: метрики (app/eval/metrics.py), проверки и правила expect (app/eval/checks.py), рендереры
(app/eval/renderers). Расширяемость: новая метрика/проверка/правило — одна запись в реестре. Без сети и БД."""
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_run  # noqa: E402
import llm_report  # noqa: E402

from app.eval import checks, golden, metrics, thresholds  # noqa: E402
from app.eval.renderers import RENDERERS, render, tables  # noqa: E402

BASELINE = ROOT / "eval" / "baselines" / "qwen-qwen3.8-flash.json"
LEGACY_KEYS = ["G1_pass_rate", "G1_pass_ci95", "G2_judge_mean", "G2_judge_ci95", "G2_judged", "G2_judge_failed",
               "G3_cost_rub_total", "cost_rub_candidate", "cost_rub_judge", "cost_rub_per_scenario", "llm_calls",
               "llm_calls_judge", "judge_cache_hits", "judge_cache_misses", "errors", "scenarios", "runs"]


def _result(sid, ok, judge, cost, *, op="agent_turn", cached=False, outcome="ok"):
    return {"id": sid, "operation": op, "repeat": 0, "pass": ok, "failed": [] if ok else ["calls=3"],
            "outcome": outcome, "calls": 1, "cost_rub": cost, "judge_requested": judge is not None,
            "judge": None if judge is None else {"total": judge, "scores": {}, "cached": cached}}


def _report(results=None):
    results = results or [_result("agent_turn.a", True, 4.0, 0.5),
                          _result("agent_turn.b", False, 3.0, 0.25, cached=True),
                          _result("chat_intent.c", True, None, 0.01, op="chat_intent")]
    events = [{"event": "llm_call_completed", "request_id": "agent_turn.a#0", "cost_rub": 0.5},
              {"event": "llm_call_completed", "request_id": "agent_turn.a#0:judge", "cost_rub": 0.1},
              {"event": "llm_call_completed", "request_id": "agent_turn.b#0", "cost_rub": 0.25},
              {"event": "llm_call_completed", "request_id": "chat_intent.c#0", "cost_rub": 0.01}]
    args = type("A", (), {"suite": "all", "repeats": 1, "temperature": 0.0})()
    return eval_run.summarize(results, events, model="m", judge_model="j", run_id="r1", args=args, stop=None)


class MetricRegistryTests(unittest.TestCase):
    def test_every_metric_in_values_docs_and_legacy_keys(self):
        report = _report()
        all_ids = [m.id for m in metrics.METRICS]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        # eval_run/2 — только golden-группа реестра (интеграционные метрики — в eval_integration/1)
        ids = [m.id for m in metrics.registry()]
        self.assertEqual(list(report["metric_values"]), ids)
        doc_keys = {d["key"] for d in report["metric_docs"]}
        for m in metrics.METRICS:
            with self.subTest(m.id, check="registry"):
                self.assertIn(m.group, metrics.GROUPS)
                self.assertIn(m.section, metrics.SECTIONS)
        for m in metrics.registry():
            with self.subTest(m.id):
                self.assertIn(m.id, doc_keys)
                self.assertIn(m.section, metrics.SECTIONS)
                self.assertIn(m.unit, metrics.UNITS)
                self.assertIn(m.direction, metrics.DIRECTIONS)
                self.assertTrue(m.samples is not None or not m.ci, "ci требует samples")
                entry = report["metric_values"][m.id]
                self.assertEqual(set(entry), {"value", "ci95", "unit", "direction", "title", "short", "section",
                                              "key"})
                if m.legacy:   # legacy=False (регрессии, P5) — только metric_values, без старого ключа
                    self.assertEqual(report["metrics"][m.metrics_key], entry["value"])
                else:
                    self.assertNotIn(m.metrics_key, report["metrics"])
        # report["metrics"] — ровно старые ключи eval_run/1 в старом порядке (baseline, llm_alerts)
        self.assertEqual(list(report["metrics"]), LEGACY_KEYS)
        self.assertEqual(list(report["metrics"]), list(json.loads(BASELINE.read_text(encoding="utf-8"))["metrics"]))

    def test_values(self):
        m = _report()["metrics"]
        self.assertEqual((m["G1_pass_rate"], m["G2_judge_mean"], m["G2_judged"]), (0.6667, 3.5, 2))
        self.assertEqual((m["G3_cost_rub_total"], m["cost_rub_candidate"], m["cost_rub_judge"]), (0.86, 0.76, 0.1))
        self.assertEqual((m["llm_calls"], m["llm_calls_judge"], m["errors"], m["scenarios"], m["runs"]),
                         (4, 1, 0, 3, 3))
        self.assertEqual(m["cost_rub_per_scenario"], round((0.5 + 0.25 + 0.01) / 3, 4))

    def test_new_metric_is_one_registry_entry(self):
        """Доказательство расширяемости: метрика добавлена только в METRICS — и она в json, md и html."""
        extra = metrics.Metric(id="latency_p50", title="латентность сценария, p50", section="cost", unit="ms",
                               direction="lower", short="медиана времени сценария",
                               compute=lambda c: 1234, definition="Медиана latency_ms по запускам.")
        with patch.object(metrics, "METRICS", metrics.METRICS + (extra,)):
            report = _report()
            md, html, js = (render(fmt, report) for fmt in ("md", "html", "json"))
        self.assertEqual(report["metric_values"]["latency_p50"]["value"], 1234)
        self.assertEqual(report["metrics"]["latency_p50"], 1234)
        self.assertIn("latency_p50", {d["key"] for d in report["metric_docs"]})
        self.assertIn("| латентность сценария, p50 | 1234 | — | медиана времени сценария |", md)
        self.assertIn("| **latency_p50** | латентность сценария, p50: Медиана latency_ms по запускам. |", md)
        self.assertIn("<td>латентность сценария, p50</td><td>1234</td>", html)
        self.assertEqual(json.loads(js)["metric_values"]["latency_p50"]["value"], 1234)

    def test_new_comparable_metric_gets_comparison_row(self):
        extra = metrics.Metric(id="G4", title="G4 доля без повторов", section="summary", ci=True,
                               samples=lambda c: [1.0, 0.0, 1.0], compare_as="G4_no_repeats", short="тест")
        with patch.object(metrics, "METRICS", metrics.METRICS + (extra,)):
            report = _report()
            report["comparison"] = eval_run.compare(report, report, "base.json")
            md = render("md", report)
        self.assertEqual(report["comparison"]["G4_no_repeats"]["verdict"], "no significant change")
        self.assertIn("| G4 доля без повторов | 0.667 [", md)
        self.assertIn("G4: no significant change", md)


class CompatibilityTests(unittest.TestCase):
    def test_compare_with_eval_run_1_baseline(self):
        # Фаза 4: коммитимый baseline теперь eval_run/2 (с metric_values). Совместимость со старым
        # eval_run/1 (без metric_values/metric_docs) проверяем на том же baseline, сняв новые поля.
        current = json.loads(BASELINE.read_text(encoding="utf-8"))
        base = {k: v for k, v in current.items() if k not in ("metric_values", "metric_docs", "comparison")}
        base["schema"] = "eval_run/1"
        self.assertNotIn("metric_values", base)
        report = _report()
        cmp_ = eval_run.compare(report, base, BASELINE)
        self.assertEqual(cmp_["G1_pass_rate"]["baseline"], base["metrics"]["G1_pass_rate"])
        self.assertEqual(cmp_["G1_pass_rate"]["baseline_ci95"], base["metrics"]["G1_pass_ci95"])
        self.assertEqual(cmp_["G2_judge"]["delta"], round(3.5 - base["metrics"]["G2_judge_mean"], 4))
        self.assertEqual(cmp_["errors"]["baseline"], base["metrics"].get("errors", 0))
        self.assertIn("G3_cost", cmp_)
        # llm_alerts (Q18) читает comparison.G2_judge.delta
        alerts, skipped = thresholds.evaluate(thresholds.DEFAULT_THRESHOLDS, {}, eval_report={"comparison": cmp_})
        self.assertIn("Q18", {a.name for a in alerts})
        self.assertFalse([s for s in skipped if s.startswith("Q18")])
        md = render("md", {**report, "comparison": cmp_})
        self.assertIn("## Сравнение с baseline", md)

    def test_old_report_renders_from_legacy_keys(self):
        base = json.loads(BASELINE.read_text(encoding="utf-8"))
        md = render("md", base)
        self.assertIn(f"| G1 pass rate | {base['metrics']['G1_pass_rate']:.3f} | [", md)
        self.assertIn("## Как читать метрики", md)


class RendererTests(unittest.TestCase):
    def test_registry_and_unknown_format(self):
        self.assertTrue({"md", "json", "html"} <= set(RENDERERS))
        self.assertEqual(eval_run.formats()[-1], "all")
        with self.assertRaises(ValueError):
            render("pdf", _report())

    def test_same_numbers_in_md_html_json(self):
        report = _report()
        report["comparison"] = eval_run.compare(report, report, "base.json")
        md, html, js = (render(fmt, report) for fmt in ("md", "html", "json"))
        self.assertEqual(json.loads(js), json.loads(json.dumps(report)))
        g1 = json.loads(js)["metric_values"]["G1"]
        shown = f"{g1['value']:.3f}"
        ci = f"[{g1['ci95'][0]:.3f}; {g1['ci95'][1]:.3f}]"
        self.assertIn(f"| G1 pass rate | {shown} | {ci} |", md)
        self.assertIn(f"<td>G1 pass rate</td><td>{shown}</td><td>{ci}</td>", html)
        for mid, v in report["metric_values"].items():   # каждое значение реестра — в обоих текстовых форматах
            with self.subTest(mid):
                from app.eval.renderers.document import fmt
                cell = fmt(v["value"], v["unit"])
                self.assertIn(f"| {v['title']} | {cell} |", md)
                self.assertIn(f"<td>{tables.escape(v['title'])}</td><td>{cell}</td>", html)
        # одинаковые разделы
        for heading in ("Сводка", "Как читать метрики", "По операциям", "Сравнение с baseline"):
            self.assertIn(heading, md)
            self.assertIn(heading, html)

    def test_html_standalone(self):
        html = render("html", {**_report(), "warnings": ["<b>опасно</b> & ещё"]})
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIn("<style>", html)
        self.assertNotRegex(html, r"<script[^>]*\bsrc=")
        self.assertNotRegex(html, r"<link[^>]+href=")
        self.assertNotRegex(html, r"https?://")
        self.assertIn("&lt;b&gt;опасно&lt;/b&gt; &amp; ещё", html)   # экранирование
        self.assertIn('class="callout"', html)
        self.assertEqual(html.count("<table"), html.count("</table>"))

    def test_shared_markdown_table(self):
        self.assertIs(llm_report._table, tables.markdown_table)
        self.assertEqual(tables.markdown_table(["a", "b"], [[1, "x|y"]]), ["| a | b |", "|---|---|", "| 1 | x\\|y |"])
        self.assertEqual(tables.inline_html("**V1** `<x>`"), "<strong>V1</strong> <code>&lt;x&gt;</code>")


class CheckRegistryTests(unittest.TestCase):
    def setUp(self):
        self.scenario = copy.deepcopy(next(s for s in golden.load_scenarios() if s["operation"] == "agent_turn"))

    def test_ids_and_keys_from_registry(self):
        self.assertEqual(golden.CHECK_IDS, ("V1", "V2", "V3", "V4", "V5", "V6", "V7a", "V7b", "V7c", "V8",
                                            "V10", "V11"))
        self.assertEqual(golden._EXPECT_KEYS, {r.key for r in checks.EXPECT_RULES})
        from app.llm_obs import VALIDATOR_DOCS
        self.assertEqual(VALIDATOR_DOCS, checks.check_docs())
        self.assertEqual(list(VALIDATOR_DOCS), list(checks.CHECKS))
        v_doc = next(d for d in metrics.metric_docs() if d.get("kind") == "checks")
        self.assertEqual(v_doc["key"], f"{list(checks.CHECKS)[0]}–{list(checks.CHECKS)[-1]}")  # V1–V11
        self.assertEqual(v_doc["checks"], checks.check_docs())
        self.assertIn("V10", v_doc["checks"])
        self.assertIn("V11", v_doc["checks"])
        expect_doc = next(d for d in metrics.metric_docs() if d["key"] == "expect")
        for rule in checks.EXPECT_RULES:
            self.assertIn(rule.key, expect_doc["definition"])

    def test_unknown_check_id_clear_error(self):
        self.scenario["expect"]["checks_pass"] = ["V1", "V99"]
        errors = golden.validate_scenario(self.scenario)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("unknown check id(s) ['V99']", errors[0])
        self.assertIn("V7a", errors[0])   # перечислены допустимые
        self.scenario["expect"]["checks_pass"] = ["V6"]   # Фаза 4: V6 теперь допустим в golden (course_plan)
        self.assertEqual(golden.validate_scenario(self.scenario), [])
        self.scenario["expect"]["checks_pass"] = ["V10"]   # V10 тоже: agent_turn + course_plan разрешены
        self.assertEqual(golden.validate_scenario(self.scenario), [])
        other = copy.deepcopy(self.scenario)
        other["operation"] = "chat_intent"
        other["expect"]["checks_pass"] = ["V1"]
        self.assertTrue(any("only for agent operations" in e for e in golden.validate_scenario(other)))

    def test_new_check_is_one_registry_entry(self):
        """Новая проверка по agent_postcheck: запись в CHECKS → допустима в checks_pass, считается, в легенде."""
        spec = checks.CheckSpec("ответ короче 2000 символов", lambda e: (e.get("reply_len") or 0) < 2000, "postcheck")
        with patch.dict(checks.CHECKS, {"V9": spec}):
            self.scenario["expect"]["checks_pass"] = ["V8", "V9"]
            self.assertEqual(golden.validate_scenario(self.scenario, path=Path(self.scenario["_path"])), [])
            flags = golden.checks_from_postcheck({"stage_model": "x", "stage_out": "x", "reply_trimmed": False,
                                                  "quick_replies_in": 1, "quick_replies_out": 1, "unknown_ids": 0,
                                                  "reply_len": 5000})
            self.assertEqual(flags["V9"], False)
            failed = golden.check_expect({"checks_pass": ["V8", "V9"], "max_calls": 3, "max_cost_rub": 1},
                                         {"outcome": "ok", "checks": flags, "calls": 1, "cost_rub": 0.1})
            self.assertEqual(failed, ["V9=False"])
            md = render("md", _report())
            self.assertIn("| V9 | ответ короче 2000 символов |", md)

    def test_new_plan_check_runs_in_check_plan(self):
        from app.eval.validators import Check, as_flags, check_plan
        spec = checks.CheckSpec("не больше 5 дней", lambda days, _e: Check("V10", len(days) <= 5), "plan")
        plan = {"days": [{"day": n, "items": [{"title": f"a{n}"}, {"title": f"b{n}"}]} for n in range(1, 7)]}
        with patch.dict(checks.CHECKS, {"V10": spec}):
            self.assertEqual(as_flags(check_plan(plan, expected_days=None))["V10"], False)
        self.assertNotIn("V10", as_flags(check_plan(plan, expected_days=None)))

    def test_check_expect_loops_rules(self):
        rule = checks.ExpectRule("reply_max_len", "максимальная длина ответа",
                                 lambda v, _s: [] if v is None or type(v) is int else ["bad reply_max_len"],
                                 lambda v, obs: [f"reply_len={len(obs.get('reply') or '')}"]
                                 if v is not None and len(obs.get("reply") or "") > v else [])
        with patch.object(checks, "EXPECT_RULES", checks.EXPECT_RULES + (rule,)):
            exp = {"max_calls": 2, "max_cost_rub": 1, "reply_max_len": 3}
            self.assertEqual(golden.check_expect(exp, {"outcome": "ok", "reply": "длинный", "calls": 1}),
                             ["reply_len=7"])
            self.scenario["expect"]["reply_max_len"] = "x"
            self.assertIn("bad reply_max_len", golden.validate_scenario(self.scenario))
        self.assertTrue(any("unknown expect keys" in e for e in golden.validate_scenario(self.scenario)))
        # outcome=error останавливает проверку остальных правил
        self.assertEqual(golden.check_expect({"max_calls": 0, "intent": "plan"}, {"outcome": "error", "calls": 5}),
                         ["outcome=error"])


if __name__ == "__main__":
    unittest.main()
