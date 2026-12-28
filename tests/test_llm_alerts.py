"""Пороги (app/eval/thresholds.py) и алерты (scripts/llm_alerts.py): без сети и Postgres."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import llm_alerts  # noqa: E402
import llm_report  # noqa: E402

from app.eval import thresholds as th  # noqa: E402

LOGS = ROOT / "tests" / "fixtures" / "llm_logs"
NO_MIN = {name: {"min_samples": 0} for name in ("T6", "T1", "T8", "P1", "Q2", "C4")}


def fixture_report():
    out = io.StringIO()
    llm_report.main(["--log-dir", str(LOGS), "--since", "2026-12-01", "--until", "2026-12-03", "--format", "json"],
                    stdout=out)
    return json.loads(out.getvalue())


def settings(**kw):
    return SimpleNamespace(**{"llm_thresholds_path": "", "llm_thresholds": {}, "daily_cost_limit_rub": 0,
                              "alert_webhook_url": "", **kw})


class ThresholdTests(unittest.TestCase):
    def evaluate(self, report, overrides=NO_MIN, limit=None, **kw):
        ts = th.load_thresholds(env_json=overrides)
        return th.evaluate(ts, th.augment(report, daily_cost_limit_rub=limit), **kw)

    def test_warn_and_critical_on_fixture_report(self):
        alerts, skipped = self.evaluate(fixture_report(), overrides={**NO_MIN, "T1": {"min_samples": 0, "warn": 3000}})
        got = {(a.name, a.label): a.level for a in alerts}
        self.assertEqual(got[("T6", "map_web_search")], "critical")   # 1 ошибка из 1
        self.assertEqual(got[("T6", "route_intent")], "critical")     # отмена тоже не success
        self.assertEqual(got[("Q2", None)], "critical")               # stage_override 33% > 10%
        self.assertEqual(got[("T1", "agent_turn")], "warn")           # 4 с > 3 с, < 45 с
        self.assertNotIn(("T1", "route_intent"), got)                 # не диалоговая операция
        self.assertNotIn(("P1", None), got)                           # 66.7% ≥ 60%
        self.assertEqual(alerts[0].level, "critical")                 # critical — первыми
        self.assertTrue(any(s.startswith("C4:") for s in skipped))    # нет базы — пропуск, не ошибка

    def test_min_samples_guard_skips_small_groups(self):
        alerts, skipped = self.evaluate(fixture_report(), overrides=None)
        self.assertFalse([a for a in alerts if a.name in ("T6", "T1", "Q2")])
        self.assertIn("T6: нет данных (или выборка < 20)", skipped)

    def test_schema_pass_budget_baseline_and_eval(self):
        report = {"group_by": "operation",
                  "groups": [{"key": "agent_turn", "calls": 200, "errors": 0, "cancelled": 0,
                              "outcomes": {"ok": 196, "invalid_json": 2, "schema_error": 1, "llm_error": 1},
                              "latency_ms": {"p95": 50_000}}],
                  "totals": {"monthly_run_rate_rub": 3300.0},
                  "turns": {"ideas": {"turns": 50, "cost_p95": 0.8}, "lodging": {"turns": 50, "cost_p95": 0.3},
                            "transport": {"turns": 50, "cost_p95": 0.75}},
                  "funnel": {"trips_created": 40, "reach_rate": 0.45},
                  "quality": {"postchecks": 100, "stage_override": 0.07}}
        base = {"turns": {s: {"turns": 40, "cost_p95": 0.25} for s in ("ideas", "lodging", "transport")}}
        ev = {"comparison": {"G2_judge": {"delta": -0.2}}}
        alerts, skipped = self.evaluate(report, overrides=None, limit=100, baseline=base, eval_report=ev)
        got = {(a.name, a.label): (a.level, a.value) for a in alerts}
        self.assertEqual(got[("T8", "agent_turn")], ("critical", 0.985))   # (200−3)/200, llm_error не схема
        self.assertEqual(got[("T1", "agent_turn")], ("critical", 50_000))
        self.assertEqual(got[("C12", None)], ("warn", 1.1))                # 3300 / (100 × 30)
        self.assertEqual(got[("C4", "ideas")], ("critical", 3.2))          # 0.8 / 0.25
        self.assertEqual(got[("C4", "transport")], ("warn", 3.0))          # ровно 3× — не «> 3×»
        self.assertNotIn(("C4", "lodging"), got)                            # 1.2× — норма
        self.assertEqual(got[("Q18", None)], ("warn", -0.2))
        self.assertEqual(got[("P1", None)], ("critical", 0.45))
        self.assertEqual(got[("Q2", None)], ("warn", 0.07))
        self.assertEqual(skipped, [])
        self.assertEqual(th.status(alerts), "critical")

    def test_overrides_env_beats_file_and_typos_rejected(self):
        ts = {t.name: t for t in th.load_thresholds(file_text='{"T6": {"warn": 0.5, "critical": 0.6}}',
                                                    env_json={"T6": {"critical": 0.9}, "Q2": {"enabled": False}})}
        self.assertEqual((ts["T6"].warn, ts["T6"].critical, ts["Q2"].enabled), (0.5, 0.9, False))
        with self.assertRaises(ValueError):
            th.load_thresholds(env_json={"T66": {"warn": 1}})
        with self.assertRaises(ValueError):
            th.load_thresholds(env_json={"T6": {"wran": 1}})


class AlertsCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.report = self.dir / "report.json"
        self.report.write_text(json.dumps(fixture_report()), encoding="utf-8")

    def run_main(self, *argv, cfg=None, post=None):
        out = io.StringIO()
        post = post or unittest.mock.Mock(return_value=httpx.Response(200))
        with patch("app.config.get_settings", return_value=cfg or settings()), patch("httpx.post", post):
            code = llm_alerts.main(["--report", str(self.report), *argv], stdout=out)
        return code, out.getvalue(), post

    def test_critical_exit_1_and_dry_run_without_webhook(self):
        code, out, post = self.run_main(cfg=settings(llm_thresholds=NO_MIN))
        self.assertEqual(code, 1)
        self.assertIn("CRITICAL T6", out)
        self.assertIn("dry-run", out)
        post.assert_not_called()

    def test_only_warn_exit_0(self):
        cfg = settings(llm_thresholds={"T1": {"min_samples": 0, "warn": 3000}})
        code, out, _ = self.run_main("--json", cfg=cfg)
        result = json.loads(out)
        self.assertEqual((code, result["status"]), (0, "warn"))
        self.assertTrue(all(a["level"] == "warn" for a in result["alerts"]))

    def test_no_alerts_exit_0_no_post(self):
        code, out, post = self.run_main("--webhook", "https://hook.test/x")
        self.assertEqual(code, 0)
        self.assertIn("OK", out)
        post.assert_not_called()

    def test_webhook_posts_text_and_hides_url(self):
        url = "https://api.telegram.org/botSECRET/sendMessage?chat_id=1"
        code, out, post = self.run_main("--webhook", url, cfg=settings(llm_thresholds=NO_MIN))
        self.assertEqual(code, 1)
        self.assertEqual(post.call_args.args[0], url)
        body = post.call_args.kwargs["json"]
        self.assertEqual(set(body), {"text"})
        self.assertIn("CRITICAL", body["text"])
        self.assertNotIn("SECRET", out)
        self.assertIn("sent (HTTP 200)", out)

    def test_webhook_failure_exit_2_unless_critical(self):
        down = unittest.mock.Mock(return_value=httpx.Response(500))
        cfg = settings(llm_thresholds={"T1": {"min_samples": 0, "warn": 3000}}, alert_webhook_url="https://hook.test/x")
        self.assertEqual(self.run_main(cfg=cfg, post=down)[0], 2)
        cfg = settings(llm_thresholds=NO_MIN, alert_webhook_url="https://hook.test/x")
        self.assertEqual(self.run_main(cfg=cfg, post=down)[0], 1)   # critical важнее сбоя доставки

    def test_budget_from_settings_and_bad_report(self):
        code, out, _ = self.run_main("--json", cfg=settings(daily_cost_limit_rub=0.4))
        result = json.loads(out)
        c12 = next(a for a in result["alerts"] if a["name"] == "C12")   # 14.19 ₽/мес / 12 ₽ = 1.18
        self.assertEqual((code, c12["level"]), (0, "warn"))
        self.report.write_text("[]", encoding="utf-8")
        self.assertEqual(self.run_main()[0], 2)

    def test_builds_report_from_logs(self):
        out = io.StringIO()
        with patch("app.config.get_settings", return_value=settings(llm_thresholds=NO_MIN)):
            code = llm_alerts.main(["--log-dir", str(LOGS), "--since", "2026-12-01", "--until", "2026-12-03",
                                    "--json"], stdout=out)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["period"]["from"], "2026-12-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
