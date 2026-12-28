"""Сравнение A/B (app/eval/compare.py, scripts/eval_compare.py): правило вывода по сценарию, метрики группы
comparison, md/json/html через document.py, --run в бюджете с частичным отчётом. Без сети: прогон моделей
подменяется функцией run_model."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import eval_compare  # noqa: E402  (scripts/ — не пакет)

from app.eval import compare as C  # noqa: E402
from app.eval import metrics as M  # noqa: E402
from app.eval.renderers import render  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _report(model, rows, *, g3=1.0, repeats=1, regressions=None, completed=True, stopped_reason=None):
    """rows: id → (pass_rate, judge, cost_rub)."""
    scenarios = {sid: {"operation": sid.split(".")[0], "pass_rate": p, "judge": j, "cost_rub": c, "calls": 1.0,
                       "errors": 0, "failed": []} for sid, (p, j, c) in rows.items()}
    report = {"schema": "eval_run/2", "run_id": f"run-{model}", "suite": "regressions", "model": model,
              "judge_model": "judge/x", "rubric": "j1", "repeats": repeats, "completed": completed,
              "stopped_reason": stopped_reason, "scenarios": scenarios, "metrics": {"G3_cost_rub_total": g3}}
    if regressions is not None:
        report["regressions"] = regressions
    return report


A_ROWS = {"agent_turn.a": (1.0, 4.0, 0.2), "agent_turn.b": (0.0, 3.0, 0.2), "agent_turn.c": (1.0, 4.0, 0.2),
          "chat_intent.d": (1.0, None, 0.01), "only_a": (1.0, None, 0.1)}
B_ROWS = {"agent_turn.a": (1.0, 4.6, 0.1), "agent_turn.b": (1.0, 3.0, 0.1), "agent_turn.c": (0.0, 5.0, 0.1),
          "chat_intent.d": (1.0, None, 0.01), "only_b": (1.0, None, 0.1)}


class VerdictTests(unittest.TestCase):
    def test_pass_beats_judge_and_noise(self):
        self.assertEqual(C.scenario_verdict(0.0, 1.0, 5.0, 1.0), C.BETTER)    # pass важнее судьи
        self.assertEqual(C.scenario_verdict(1.0, 0.0, 1.0, 5.0), C.WORSE)
        self.assertEqual(C.scenario_verdict(1.0, 1.0, 4.0, 4.5), C.BETTER)    # равный pass — судья, |Δ| ≥ 0.5
        self.assertEqual(C.scenario_verdict(1.0, 1.0, 4.0, 3.5), C.WORSE)
        self.assertEqual(C.scenario_verdict(1.0, 1.0, 4.0, 4.4), C.NOISE)
        self.assertEqual(C.scenario_verdict(1.0, 1.0, None, 4.4), C.NOISE)

    def test_overall_verdict_by_ci(self):
        self.assertEqual(C.overall_verdict({"pass_delta": {"ci95": [0.1, 0.5]}})["verdict"], C.BETTER)
        self.assertEqual(C.overall_verdict({"pass_delta": {"ci95": [-0.5, 0.2]},
                                            "judge_delta": {"ci95": [-1.0, -0.2]}})["verdict"], C.WORSE)
        self.assertEqual(C.overall_verdict({"pass_delta": {"ci95": [-0.5, 0.2]}})["verdict"], C.NOISE)


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.report = C.compare(_report("m1", A_ROWS), _report("m2", B_ROWS), a_path="a.json", b_path="b.json")

    def test_rows_and_metrics(self):
        r = self.report
        self.assertEqual(r["schema"], "eval_compare/1")
        self.assertEqual((r["common_scenarios"], r["only_a"], r["only_b"]), (4, ["only_a"], ["only_b"]))
        rows = {row["id"]: row for row in r["scenarios"]}
        self.assertEqual({k: v["verdict"] for k, v in rows.items()},
                         {"agent_turn.a": "better", "agent_turn.b": "better", "agent_turn.c": "worse",
                          "chat_intent.d": "noise"})
        self.assertEqual(rows["agent_turn.a"]["delta_cost"], -0.1)
        v = {k: e["value"] for k, e in r["metric_values"].items()}
        self.assertEqual(v["win_rate"], 0.25)       # только agent_turn.b: судья в win rate не участвует
        self.assertEqual(v["loss_rate"], 0.25)
        self.assertEqual(v["pass_delta"], 0.0)
        self.assertIsNotNone(r["metric_values"]["pass_delta"]["ci95"])
        self.assertAlmostEqual(v["judge_delta"], 0.5333, places=4)
        self.assertEqual(v["cost_delta_pct"], -49.2)
        self.assertIsNone(v["regressions_delta"])
        self.assertIsNone(v["stability_a"])
        self.assertEqual(r["verdict_counts"], {"better": 2, "worse": 1, "noise": 1})
        self.assertTrue(any("только в A: 1" in w for w in r["warnings"]))

    def test_comparison_metrics_are_registry_group(self):
        ids = [m.id for m in M.registry(group="comparison")]
        self.assertEqual(list(self.report["metric_values"]), ids)
        self.assertTrue(all(not m.legacy for m in M.registry(group="comparison")))
        golden = {m.id for m in M.registry()} | {m.id for m in M.registry(group="integration")}
        self.assertFalse(golden & set(ids), "метрики сравнения не попадают в отчёты прогонов")

    def test_regressions_and_stability(self):
        reg_a = {"pass_rate": 0.5, "known_failures": [{"scenario": "agent_turn.b"}]}
        reg_b = {"pass_rate": 1.0, "known_failures": []}
        a = _report("m1", {"x": (0.5, None, 0.1), "y": (1.0, None, 0.1)}, repeats=3, regressions=reg_a)
        b = _report("m2", {"x": (1.0, None, 0.1), "y": (1.0, None, 0.1)}, repeats=3, regressions=reg_b)
        v = {k: e["value"] for k, e in C.compare(a, b)["metric_values"].items()}
        self.assertEqual((v["regressions_delta"], v["known_failures_delta"]), (0.5, -1))
        self.assertEqual((v["stability_a"], v["stability_b"]), (0.5, 1.0))

    def test_renderers(self):
        md = render("md", self.report)
        self.assertTrue(md.startswith("# Сравнение A/B: m1 vs m2"))
        self.assertIn("| сценарий | A pass | B pass | A judge | B judge | Δcost, ₽ | вывод |", md)
        self.assertIn("| `agent_turn.c` | 1.000 | 0.000 | 4.000 | 5.000 | -0.1000 | **B хуже** |", md)
        self.assertIn("win rate B", md)
        html = render("html", self.report)
        self.assertIn('<table class="ab">', html)
        self.assertIn("eval_compare · eval_compare/1", html)
        self.assertEqual(json.loads(render("json", self.report))["schema"], "eval_compare/1")

    def test_partial_report_without_b(self):
        report = C.compare(_report("m1", A_ROWS), {})
        self.assertFalse(report["completed"])
        self.assertEqual(report["common_scenarios"], 0)
        self.assertIsNone(report["metric_values"]["win_rate"]["value"])
        self.assertIn("не запускался", render("md", report))


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 2, 3, 4, 5, tzinfo=tz)


class CompareCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, argv, run_model=None):
        out, err = io.StringIO(), io.StringIO()
        kw = {"run_model": run_model} if run_model else {}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = eval_compare.main(argv, **kw)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def _file(self, name, report):
        path = self.dir / name
        path.write_text(json.dumps(report), encoding="utf-8")
        return str(path)

    def _no_run(self, *a):
        raise AssertionError("без --run модели не вызываются")

    def test_compare_files_all_formats(self):
        a, b = self._file("a.json", _report("m1", A_ROWS)), self._file("b.json", _report("m2", B_ROWS))
        for fmt in ("md", "json", "html"):
            # id каталога сравнения — время с точностью до секунды: три прогона могли попасть в разные секунды
            # (и в разные каталоги) — фиксируем часы, иначе тест мигает на границе секунды.
            with self.subTest(fmt), mock.patch.object(eval_compare, "datetime", _FixedDatetime):
                code, out, _ = self._run(["--a", a, "--b", b, "--format", fmt, "--out-dir", str(self.dir / "o")],
                                         run_model=self._no_run)
                self.assertEqual(code, 0)
                self.assertTrue(out)
        (cmp_dir,) = {p.parent for p in (self.dir / "o").glob("*/compare.json")}
        self.assertEqual({p.name for p in cmp_dir.iterdir()}, {"compare.json", "compare.md", "compare.html"})

    def test_compare_with_policy_exit_code(self):
        a = self._file("a.json", _report("m1", A_ROWS, regressions={"pass_rate": 1.0, "failed": []}))
        b = self._file("b.json", _report("m2", B_ROWS, regressions={"pass_rate": 0.5, "failed": ["x"]}))
        code, out, err = self._run(["--a", a, "--b", b, "--policy", str(ROOT / "eval" / "policy.json"),
                                    "--out-dir", str(self.dir), "--format", "json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["gate"]["blocking_failed"], ["regressions"])
        self.assertIn("ГЕЙТ", err)

    def test_bad_args_and_reports(self):
        a = self._file("a.json", _report("m1", A_ROWS))
        self.assertEqual(self._run(["--a", a])[0], 2)
        self.assertEqual(self._run(["--run", "--models", "m1,m2"])[0], 2)                 # бюджет обязателен
        self.assertEqual(self._run(["--run", "--models", "m1", "--budget-rub", "5"])[0], 2)
        self.assertEqual(self._run(["--run", "--models", "m1,m2", "--budget-rub", "100"])[0], 2)
        self.assertEqual(self._run(["--a", a, "--b", str(self.dir / "nope.json")])[0], 2)
        self.assertEqual(self._run(["--a", a, "--b", self._file("x.json", {"x": 1})])[0], 2)

    def _fake_runner(self, plan):
        """run_model: plan — список (код, отчёт) по очереди; запоминает лимиты ₽."""
        self.caps = []

        def run_model(model, cap, out_dir, args):
            self.caps.append((model, cap))
            code, report = plan[len(self.caps) - 1]
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / "r" / "report.json"
            path.parent.mkdir()
            path.write_text(json.dumps(report), encoding="utf-8")
            return code, report, path
        return run_model

    def test_run_budget_split(self):
        runner = self._fake_runner([(0, _report("m1", A_ROWS, g3=1.5)), (0, _report("m2", B_ROWS, g3=2.0))])
        code, out, err = self._run(["--run", "--suite", "regressions", "--models", "m1,m2", "--budget-rub", "10",
                                    "--out-dir", str(self.dir), "--format", "json"], runner)
        self.assertEqual(code, 0)
        self.assertEqual(self.caps, [("m1", 5.0), ("m2", 8.5)])   # A — половина, B — остаток после A
        report = json.loads(out)
        self.assertEqual((report["budget_rub"], report["spent_rub"], report["completed"]), (10.0, 3.5, True))
        self.assertLessEqual(report["spent_rub"], report["budget_rub"])

    def test_run_budget_stop_saves_partial(self):
        stopped = _report("m1", {"agent_turn.a": (1.0, 4.0, 0.2)}, g3=4.9, completed=False,
                          stopped_reason="бюджет денег")
        runner = self._fake_runner([(3, stopped)])
        code, out, err = self._run(["--run", "--models", "m1,m2", "--budget-rub", "10", "--out-dir", str(self.dir),
                                    "--format", "json"], runner)
        self.assertEqual(code, 2)
        self.assertEqual(len(self.caps), 1, "после остановки A прогон B не запускается")
        report = json.loads(out)
        self.assertFalse(report["completed"])
        self.assertIn("бюджет", report["stopped_reason"])
        saved = json.loads(next(self.dir.glob("*/compare.json")).read_text(encoding="utf-8"))
        self.assertEqual(saved["stopped_reason"], report["stopped_reason"])
        self.assertIn("ОСТАНОВЛЕНО", err)

    def test_run_no_budget_left_for_b(self):
        runner = self._fake_runner([(0, _report("m1", A_ROWS, g3=10.0))])
        code, out, _ = self._run(["--run", "--models", "m1,m2", "--budget-rub", "10", "--out-dir", str(self.dir),
                                  "--format", "json"], runner)
        self.assertEqual((code, len(self.caps)), (2, 1))
        self.assertIn("осталось", json.loads(out)["stopped_reason"])

    def test_run_config_error(self):
        runner = self._fake_runner([(2, _report("m1", A_ROWS))])
        self.assertEqual(self._run(["--run", "--models", "m1,m2", "--budget-rub", "5", "--out-dir",
                                    str(self.dir)], runner)[0], 2)


if __name__ == "__main__":
    unittest.main()
