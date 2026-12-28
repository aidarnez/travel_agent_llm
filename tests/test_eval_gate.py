"""Гейт качества (app/eval/gate.py, scripts/eval_gate.py): каждый гейт политики, границы (ровно на пороге — pass),
отсутствие baseline, blocking:false не влияет на код выхода, --strict, битая политика → код 2. Без сети."""
import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import eval_gate  # noqa: E402  (scripts/ — не пакет)

from app.eval import gate as G  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads((ROOT / "eval" / "policy.json").read_text(encoding="utf-8"))


def _report(passes, judges=None, costs=None, *, g3=1.0, regressions=None, known_failures=None, schema="eval_run/2"):
    """Отчёт с N сценариями: pass_rate/judge/cost_rub по сценарию, G3, раздел регрессий."""
    judges = judges or [None] * len(passes)
    costs = costs or [0.1] * len(passes)
    scenarios = {f"s{n}": {"operation": "agent_turn", "pass_rate": p, "judge": j, "cost_rub": c}
                 for n, (p, j, c) in enumerate(zip(passes, judges, costs, strict=True))}
    report = {"schema": schema, "run_id": "r", "suite": "all", "scenarios": scenarios,
              "metrics": {"G3_cost_rub_total": g3}}
    if regressions is not None:
        report["regressions"] = regressions
    if known_failures is not None:
        report["metric_values"] = {"regressions_known_failures": {"value": known_failures, "key":
                                                                  "regressions_known_failures"},
                                   "G3": {"value": g3, "key": "G3_cost_rub_total"}}
    return report


def _reg(pass_rate, *, failed=(), not_run=(), known=()):
    return {"pass_rate": pass_rate, "count": 5, "failed": list(failed), "not_run": list(not_run),
            "known_failures": [{"regression": "R6", "scenario": s, "reason": "bug"} for s in known]}


def _gate(gid):
    return next(g for g in POLICY["gates"] if g["id"] == gid)


def _row(gid, report, baseline=None, **kw):
    return G.check_gate(_gate(gid), report, baseline, **kw)


def _policy(*gates):
    return {"version": 1, "gates": list(gates)}


class PolicyFileTests(unittest.TestCase):
    def test_committed_policy_is_valid(self):
        self.assertEqual(G.validate_policy(POLICY), [])
        self.assertEqual([g["id"] for g in POLICY["gates"]],
                         ["G1_drop", "G2_drop", "cost_up", "regressions", "known_failures", "budget",
                          "budget_integration", "route_judge_min"])

    def test_broken_policies(self):
        broken = {
            "not object": [],
            "version": {"version": 2, "gates": [_gate("budget")]},
            "no gates": {"version": 1, "gates": []},
            "two rules": _policy({**_gate("budget"), "max": 1}),
            "no rule": _policy({"id": "x", "metric": "G1_pass_rate", "blocking": True}),
            "unknown field": _policy({**_gate("budget"), "max_rubs": 1}),
            "negative": _policy({**_gate("budget"), "max_rub": -1}),
            "string threshold": _policy({**_gate("budget"), "max_rub": "60"}),
            "no blocking": _policy({"id": "x", "metric": "G3_cost_rub_total", "max_rub": 1}),
            "dup id": _policy(_gate("budget"), _gate("budget")),
            "suite rule without suite": _policy({"id": "r", "metric": "x", "min_pass_rate": 1, "blocking": True}),
            "no metric": _policy({"id": "x", "max": 1, "blocking": True}),
        }
        for name, policy in broken.items():
            with self.subTest(name):
                self.assertTrue(G.validate_policy(policy))
                with self.assertRaises(G.PolicyError):
                    G.evaluate(_report([1.0]), None, policy)


class GateRuleTests(unittest.TestCase):
    def test_g1_drop_boundary_and_common_scenarios(self):
        base = _report([1.0] * 19 + [0.0])                      # 0.95
        exact = _report([1.0] * 18 + [0.0, 0.0])                # 0.90: ровно −5 п.п.
        worse = _report([1.0] * 17 + [0.0, 0.0, 0.0])           # 0.85
        self.assertEqual(_row("G1_drop", exact, base)["status"], G.PASS)
        row = _row("G1_drop", worse, base)
        self.assertEqual((row["status"], row["blocks"]), (G.FAIL, True))
        self.assertAlmostEqual(row["change"], -10.0)
        # регрессионный набор сравнивается только по общим с baseline сценариям
        subset = {"schema": "eval_run/2", "scenarios": {k: base["scenarios"][k] for k in ("s0", "s19")}}
        row = _row("G1_drop", subset, base)
        self.assertEqual((row["value"], row["baseline"], row["status"]), (0.5, 0.5, G.PASS))
        self.assertIn("2 общим", row["detail"])

    def test_g1_known_failures_excluded(self):
        base = _report([1.0, 1.0])
        cur = _report([1.0, 0.0], regressions=_reg(1.0, known=["s1"]))
        row = _row("G1_drop", cur, base)
        self.assertEqual((row["value"], row["status"]), (1.0, G.PASS))

    def test_g2_drop_boundary(self):
        base = _report([1, 1], judges=[4.0, 4.0])
        self.assertEqual(_row("G2_drop", _report([1, 1], judges=[3.7, 3.7]), base)["status"], G.PASS)
        self.assertEqual(_row("G2_drop", _report([1, 1], judges=[3.6, 3.7]), base)["status"], G.FAIL)
        # без общих сценариев с баллом судьи — нет данных
        self.assertEqual(_row("G2_drop", _report([1, 1]), base)["status"], G.SKIP)

    def test_cost_up_boundary_and_non_blocking(self):
        base = _report([1, 1], costs=[0.2, 0.2])
        self.assertEqual(_row("cost_up", _report([1, 1], costs=[0.25, 0.25]), base)["status"], G.PASS)
        row = _row("cost_up", _report([1, 1], costs=[0.3, 0.3]), base)
        self.assertEqual((row["status"], row["blocking"], row["blocks"]), (G.FAIL, False, False))
        zero = _report([1, 1], costs=[0.0, 0.0])
        self.assertEqual(_row("cost_up", zero, zero)["status"], G.PASS)
        self.assertEqual(_row("cost_up", base, zero)["status"], G.FAIL)

    def test_regressions_boundary(self):
        self.assertEqual(_row("regressions", _report([1], regressions=_reg(1.0)))["status"], G.PASS)
        row = _row("regressions", _report([1], regressions=_reg(0.8, failed=["x"])))
        self.assertEqual((row["status"], row["blocks"]), (G.FAIL, True))
        self.assertIn("x", row["detail"])
        self.assertEqual(_row("regressions", _report([1]))["status"], G.SKIP)
        # регрессия не запускалась: обычный режим — по pass rate, --strict — провал
        not_run = _report([1], regressions=_reg(1.0, not_run=["y"]))
        self.assertEqual(_row("regressions", not_run)["status"], G.PASS)
        self.assertEqual(_row("regressions", not_run, strict=True)["status"], G.FAIL)

    def test_known_failures_boundary(self):
        limit = _gate("known_failures")["max"]
        self.assertEqual(_row("known_failures", _report([1], known_failures=limit))["status"], G.PASS)
        self.assertEqual(_row("known_failures", _report([1], known_failures=limit + 1))["status"], G.FAIL)
        self.assertEqual(_row("known_failures", _report([1]))["status"], G.SKIP)

    def test_budget_boundary(self):
        self.assertEqual(_row("budget", _report([1], g3=60.0))["status"], G.PASS)
        self.assertEqual(_row("budget", _report([1], g3=60.01))["status"], G.FAIL)

    def test_integration_report_metric_values(self):
        report = {"schema": "eval_integration/1", "suite": "regressions", "scenarios": {},
                  "metric_values": {"regressions_known_failures": {"value": 0, "key": "regressions_known_failures"}},
                  "regressions": _reg(1.0)}
        result = G.evaluate(report, None, POLICY, strict=True, only=["regressions", "known_failures"])
        self.assertEqual((result["exit_code"], [r["status"] for r in result["gates"]]), (0, [G.PASS, G.PASS]))

    def _integration(self, cost=0):
        return {"schema": "eval_integration/1", "suite": "regressions", "scenarios": {},
                "metric_values": {"regressions_known_failures": {"value": 0, "key": "regressions_known_failures"},
                                  "integration_cost_rub": {"value": cost, "key": "integration_cost_rub"}},
                "regressions": _reg(1.0)}

    def test_strict_integration_report_skips_golden_gates(self):
        """--strict без --only на интеграционном отчёте: golden-гейты не применимы — skip, exit 0."""
        result = G.evaluate(self._integration(), None, POLICY, strict=True)
        statuses = {r["id"]: r["status"] for r in result["gates"]}
        self.assertEqual(result["exit_code"], 0, result["gates"])
        self.assertEqual(statuses, {"G1_drop": G.SKIP, "G2_drop": G.SKIP, "cost_up": G.SKIP, "regressions": G.PASS,
                                    "known_failures": G.PASS, "budget": G.SKIP, "budget_integration": G.PASS,
                                    "route_judge_min": G.SKIP})
        self.assertFalse(any("baseline не задан" in w for w in result["warnings"]))   # относительные не применимы
        budget = next(r for r in result["gates"] if r["id"] == "budget")
        self.assertIn("не применим к отчёту eval_integration/1", budget["detail"])
        self.assertFalse(budget["blocks"])
        self.assertEqual(G.evaluate(self._integration(cost=1.5), None, POLICY, strict=True)["blocking_failed"],
                         ["budget_integration"])

    def test_golden_report_budget_applies(self):
        report = _report([1], g3=10.0, regressions=_reg(1.0), known_failures=0)
        rows = {r["id"]: r for r in G.evaluate(report, None, POLICY, strict=True)["gates"]}
        self.assertEqual(rows["budget"]["status"], G.PASS)
        self.assertEqual(rows["budget_integration"]["status"], G.SKIP)
        self.assertFalse(rows["budget_integration"]["blocks"])
        self.assertEqual(_row("budget", _report([1], g3=61.0), strict=True)["status"], G.FAIL)

    def test_strict_applicable_gate_without_data_fails(self):
        report = self._integration()
        del report["metric_values"]["integration_cost_rub"]
        result = G.evaluate(report, None, POLICY, strict=True)
        self.assertEqual((result["exit_code"], result["blocking_failed"]), (1, ["budget_integration"]))
        self.assertEqual(G.evaluate(report, None, POLICY)["exit_code"], 0)

    def test_applies_to_family_and_validation(self):
        gate = {"id": "x", "metric": "m", "max": 1, "blocking": True, "applies_to": ["eval_run"]}
        self.assertTrue(G.applies(gate, {"schema": "eval_run/1"}))
        self.assertFalse(G.applies(gate, {"schema": "eval_integration/1"}))
        self.assertFalse(G.applies(gate, {}))
        self.assertTrue(G.applies({k: v for k, v in gate.items() if k != "applies_to"}, {}))
        for bad in ([], "eval_run/2", [""]):
            errors = G.validate_policy(_policy({**gate, "applies_to": bad}))
            self.assertTrue(any("applies_to" in e for e in errors), (bad, errors))


class EvaluateTests(unittest.TestCase):
    def test_all_pass(self):
        base = _report([1, 1], judges=[4, 4], costs=[0.1, 0.1], regressions=_reg(1.0), known_failures=0)
        result = G.evaluate(copy.deepcopy(base), base, POLICY)
        self.assertEqual((result["passed"], result["exit_code"]), (True, 0))
        # все применимые к golden-отчёту — pass; интеграционный бюджет к нему не применим
        self.assertEqual({r["id"]: r["status"] for r in result["gates"] if r["status"] != G.PASS},
                         {"budget_integration": G.SKIP, "route_judge_min": G.SKIP})

    def test_without_baseline_relative_skip(self):
        cur = _report([1, 1], judges=[4, 4], regressions=_reg(1.0), known_failures=0)
        result = G.evaluate(cur, None, POLICY)
        statuses = {r["id"]: r["status"] for r in result["gates"]}
        self.assertEqual([statuses[g] for g in ("G1_drop", "G2_drop", "cost_up")], [G.SKIP] * 3)
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(any("baseline не задан" in w for w in result["warnings"]))
        strict = G.evaluate(cur, None, POLICY, strict=True)
        # --strict: блокирующие без данных — провал; неблокирующий cost_up — нет
        self.assertEqual((strict["exit_code"], strict["blocking_failed"]), (1, ["G1_drop", "G2_drop"]))

    def test_non_blocking_does_not_change_exit_code(self):
        base = _report([1, 1], costs=[0.1, 0.1])
        cur = _report([1, 1], costs=[1.0, 1.0])
        result = G.evaluate(cur, base, POLICY, only=["cost_up", "G1_drop"])
        self.assertEqual([r["status"] for r in result["gates"]], [G.PASS, G.FAIL])
        self.assertEqual((result["exit_code"], result["passed"]), (0, True))
        self.assertTrue(any("cost_up" in w for w in result["warnings"]))
        # тот же гейт, но blocking: true — блокирует
        policy = copy.deepcopy(POLICY)
        next(g for g in policy["gates"] if g["id"] == "cost_up")["blocking"] = True
        self.assertEqual(G.evaluate(cur, base, policy, only=["cost_up"])["exit_code"], 1)

    def test_only_unknown_gate(self):
        with self.assertRaises(G.PolicyError):
            G.evaluate(_report([1]), None, POLICY, only=["nope"])


class GateCliTests(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = eval_gate.main(argv)
        return code, out.getvalue(), err.getvalue()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name, data):
        path = self.dir / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)

    def test_exit_codes(self):
        base = self._write("base.json", _report([1, 1], judges=[4, 4]))
        good = self._write("good.json", _report([1, 1], judges=[4, 4], regressions=_reg(1.0), known_failures=0))
        bad = self._write("bad.json", _report([1, 0], judges=[4, 4], regressions=_reg(0.5, failed=["s1"])))
        code, out, _ = self._run(["--report", good, "--baseline", base])
        self.assertEqual(code, 0)
        self.assertIn("| гейт | метрика | значение | порог | статус |", out)
        code, out, _ = self._run(["--report", bad, "--baseline", base, "--format", "json"])
        self.assertEqual(code, 1)
        result = json.loads(out)
        self.assertEqual((result["schema"], result["blocking_failed"]), ("eval_gate/1", ["G1_drop", "regressions"]))
        # без baseline — относительные пропущены, остальное проходит
        self.assertEqual(self._run(["--report", good])[0], 0)
        # каталог прогона вместо файла
        run_dir = self.dir / "runs" / "20260101T000000Z-x"
        run_dir.mkdir(parents=True)
        (run_dir / "report.json").write_text(json.dumps(_report([1], regressions=_reg(1.0))), encoding="utf-8")
        self.assertEqual(self._run(["--report", str(self.dir / "runs"), "--strict", "--only", "regressions"])[0], 0)

    def test_config_errors_exit_2(self):
        good = self._write("good.json", _report([1]))
        cases = {
            "policy not json": ["--policy", self._write("p1.json", "{not json")],
            "policy invalid": ["--policy", self._write("p2.json", {"version": 1, "gates": [{"id": "x"}]})],
            "policy missing": ["--policy", str(self.dir / "nope.json")],
            "report missing": ["--report", str(self.dir / "nope.json")],
            "baseline broken": ["--baseline", self._write("b.json", "[1")],
            "only unknown": ["--only", "G9"],
        }
        for name, extra in cases.items():
            with self.subTest(name):
                argv = ["--report", good, *extra] if extra[0] != "--report" else extra
                code, _, err = self._run(argv)
                self.assertEqual(code, 2)
                self.assertIn("ОШИБКА КОНФИГУРАЦИИ", err)


if __name__ == "__main__":
    unittest.main()
