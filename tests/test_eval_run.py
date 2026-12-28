"""Чистые функции scripts/eval_run.py: бутстреп-CI, сравнение по CI, фикстуры поиска, сводка. Без сети."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import eval_run  # noqa: E402  (scripts/ — не пакет)

from app.eval import metrics  # noqa: E402
from app.eval.fixtures import Fixtures  # noqa: E402


class EvalRunTests(unittest.TestCase):
    def test_bootstrap_ci_and_verdict(self):
        self.assertIsNone(metrics.bootstrap_ci([]))
        self.assertEqual(metrics.bootstrap_ci([4.2]), [4.2, 4.2])
        values = [1, 0, 1, 1, 0, 1, 1, 1]
        ci = metrics.bootstrap_ci(values)
        self.assertEqual(ci, metrics.bootstrap_ci(values))   # детерминирован (seed)
        self.assertLessEqual(ci[0], sum(values) / len(values))
        self.assertGreaterEqual(ci[1], sum(values) / len(values))
        self.assertEqual(metrics.ci_verdict([0.8, 0.9], [0.5, 0.7]), "better")
        self.assertEqual(metrics.ci_verdict([0.4, 0.6], [0.5, 0.7]), "no significant change")
        self.assertEqual(metrics.ci_verdict([3.0, 3.5], [4.0, 4.5]), "worse")
        self.assertEqual(metrics.ci_verdict(None, [1, 2]), "n/a")
        self.assertEqual(eval_run.slug("qwen/qwen3.8-flash"), "qwen-qwen3.8-flash")

    def test_fixture_search_tickets_and_hotels(self):
        fx = Fixtures()
        fx.use({"search_tickets": "fixtures/tickets_msk_kzn.json"})
        found = fx.lookup(
            "tickets", {"direction": "outbound", "mode": "rail", "date": "2030-05-04", "passengers": 2,
                        "origin": "Москва", "destination": "Казань", "sort": "departure"})
        self.assertTrue(found["items"])
        self.assertTrue(all(t["mode"] == "rail" for t in found["items"]))
        first = found["items"][0]
        self.assertEqual(first["departure_at"], "2030-05-04T06:15:00")   # sort=departure
        self.assertEqual(first["price_total"], 4280 * 2)
        night = next(t for t in found["items"] if t["id"] == "t-kzn-o4")
        self.assertTrue(night["arrival_at"].startswith("2030-05-05"))
        fx.tool_fixtures["search_hotels"] = "fixtures/hotels_kzn.json"
        hotels = fx.lookup("hotels", {"city": "Казань", "check_in": "2030-05-04", "check_out": "2030-05-06",
                                      "breakfast_included": True})
        self.assertEqual({h["id"] for h in hotels["hotels"]}, {"h-kzn-1", "h-kzn-4"})
        self.assertEqual(hotels["nights"], 2)
        self.assertEqual(hotels["hotels"][0]["price_total"], 6200 * 2)
        fx.tool_fixtures.pop("search_hotels")
        none = fx.lookup("hotels", {"city": "X"})   # фикстуры нет — пустой поиск
        self.assertEqual(none["hotels"], [])
        self.assertEqual(len(fx.served), 3)
        fx.use(None)   # новый сценарий — журнал выдачи пуст
        self.assertEqual((fx.served, fx.tool_fixtures), ([], {}))

    def test_summarize_and_compare(self):
        def res(sid, ok, judge, cost, cached=False):
            return {"id": sid, "operation": "agent_turn", "repeat": 0, "pass": ok, "failed": [] if ok else ["x"],
                    "outcome": "ok", "calls": 1, "cost_rub": cost, "judge_requested": True,
                    "judge": {"total": judge, "scores": {}, "cached": cached}}
        events = [{"event": "llm_call_completed", "request_id": "a#0", "cost_rub": 0.5},
                  {"event": "llm_call_completed", "request_id": "a#0:judge", "cost_rub": 0.1},
                  {"event": "llm_call_completed", "request_id": "b#0", "cost_rub": None}]
        args = type("A", (), {"suite": "all", "repeats": 1, "temperature": 0.0})()
        report = eval_run.summarize([res("a", True, 4.0, 0.5), res("b", False, 3.0, 0.0, True)], events,
                                    model="m", judge_model="m", run_id="r", args=args, stop=None)
        m = report["metrics"]
        self.assertEqual((m["G1_pass_rate"], m["G2_judge_mean"]), (0.5, 3.5))
        self.assertEqual((m["G3_cost_rub_total"], m["cost_rub_judge"], m["llm_calls_judge"]), (0.6, 0.1, 1))
        self.assertEqual((m["judge_cache_hits"], m["judge_cache_misses"]), (1, 1))
        self.assertTrue(any("самооценка" in w for w in report["warnings"]))
        self.assertTrue(any("без стоимости" in w for w in report["warnings"]))
        cmp_ = eval_run.compare(report, report, "base.json")
        self.assertEqual(cmp_["G1_pass_rate"]["delta"], 0)
        self.assertEqual(cmp_["G2_judge"]["verdict"], "no significant change")
        self.assertEqual(cmp_["G3_cost"]["delta_pct"], 0.0)
        md = eval_run.render_md({**report, "comparison": cmp_})
        self.assertIn("## Сравнение с baseline", md)
        # легенда: отчёт объясняет свои метрики и в markdown, и в json
        self.assertIn("## Как читать метрики", md)
        self.assertIn("**G1**", md)
        self.assertIn("**G2**", md)
        self.assertIn("**G3**", md)
        self.assertIn("**CI 95%**", md)
        self.assertIn("**judge_cache_hits**", md)
        from app.llm_obs import VALIDATOR_DOCS
        for key, text in VALIDATOR_DOCS.items():   # V1–V8 расшифрованы построчно
            self.assertIn(f"| {key} | {text} |", md)
        # структура: предупреждения и сводка наверху, легенда сразу после сводки, затем детали
        order = ["> **Предупреждения:**", "## Сводка", "## Как читать метрики", "## По операциям",
                 "## Сравнение с baseline"]
        positions = [md.index(s) for s in order]
        self.assertEqual(positions, sorted(positions))
        summary = md[md.index("## Сводка"):md.index("## Как читать метрики")]
        self.assertIn("| G1 pass rate | 0.500 | [", summary)   # значение и CI
        self.assertIn("| судья: из кэша | 1 | — |", summary)     # разделы реестра — под сводкой
        self.assertIn("| судья: новых | 1 | — |", summary)
        self.assertIn("| вердикт сравнения | G1: ", summary)
        # непройденные сценарии — не разделом, а строкой со ссылкой на report.json
        self.assertNotIn("Непройденные сценарии", md)
        self.assertIn("Не прошли 1 из 2; детали — в report.json", md)
        self.assertNotIn("## Предупреждения", md)
        self.assertNotIn("\n- ", md)
        self.assertEqual(report["schema"], "eval_run/2")
        keys = [doc["key"] for doc in report["metric_docs"]]
        self.assertEqual(keys[:3], ["G1", "G2", "G2_judged"])
        self.assertTrue({"CI 95%", "comparison", "expect", "V1–V11"} <= set(keys))
        self.assertTrue(all(doc.get("definition") for doc in report["metric_docs"]))
        self.assertEqual(report["metric_values"]["G1"]["value"], m["G1_pass_rate"])
        self.assertEqual(report["metric_values"]["G1"]["ci95"], m["G1_pass_ci95"])


class ReplayWithoutKeyTests(unittest.TestCase):
    """--replay не вызывает кандидата: ключ polza нужен, только если вердиктов судьи нет в кэше."""
    JUDGE = "test/judge-model"

    def setUp(self):
        from app.config import get_settings
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache = self.tmp / "judge.sqlite3"
        self.run_dir = self.tmp / "runs" / "prev"
        self.run_dir.mkdir(parents=True)
        self._use_suite("route_description")
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        self.addCleanup(os.chdir, os.getcwd())   # страховка: main() больше не делает chdir

    def _use_suite(self, suite):
        """Артефакты «прошлого прогона» по всем сценариям набора suite (одинаковой формы)."""
        from app.eval import golden
        self.suite = suite
        self.records = []
        for s in golden.load_scenarios(suite=suite):
            self.records.append({"request_id": f"{s['id']}#0", "error_type": None, "latency_ms": 10,
                                 "observed": {"outcome": "ok", "reply": "День 1: прогулка.", "calls": 1,
                                              "cost_rub": 0.01, "cost_unknown_calls": 0},
                                 "judged": ["chat_reply", f"описание {s['id']}"],
                                 "context": {"operation": s["operation"]}})
        (self.run_dir / "artifacts.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.records), encoding="utf-8")

    def _main(self, *extra):
        argv = ["--suite", self.suite, "--replay", str(self.run_dir), "--format", "json",
                "--judge-model", self.JUDGE, "--judge-cache", str(self.cache), "--out-dir", str(self.tmp / "out"),
                *extra]
        out, err = io.StringIO(), io.StringIO()
        post = AsyncMock(side_effect=AssertionError("в replay с тёплым кэшем HTTP не нужен"))
        # patch.dict откатывает и PERF_LOG_DIR/JUDGE_MODEL, которые main() пишет в окружение
        with patch.dict(os.environ, {"POLZA_API_KEY": ""}), patch("app.llm_transport.post_chat", post), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = eval_run.main(argv)
        return code, out.getvalue(), err.getvalue(), post

    def test_replay_without_key_warm_judge_cache(self):
        from app.eval import judge
        for r in self.records:
            key = judge.cache_key(r["judged"][0], r["judged"][1], r["context"], self.JUDGE)
            judge._cache_put(self.cache, key, {"relevance": 5, "grounded": 4, "rules": 5, "wishes": 4,
                                               "timing": 5, "language": 5},
                             self.JUDGE)
        code, out, err, post = self._main()
        self.assertEqual(code, 0, err)
        self.assertEqual(post.await_count, 0)
        report = json.loads(out)
        self.assertEqual(report["replay_of"], "prev")
        self.assertEqual(report["metrics"]["judge_cache_hits"], len(self.records))
        self.assertEqual(report["metrics"]["llm_calls"], 0)
        # в replay стоимость не нулевая: она перенесена из исходного прогона по сценариям
        carried = sum(r["observed"]["cost_rub"] for r in self.records)
        self.assertAlmostEqual(report["metrics"]["G3_cost_rub_total"], carried, places=6)
        self.assertAlmostEqual(report["metrics"]["cost_rub_candidate"], carried, places=6)
        self.assertEqual(report["metrics"]["cost_rub_judge"], 0)
        self.assertTrue(any("replay:" in w for w in report["warnings"]))
        # все форматы пишутся в каталог прогона, что бы ни печаталось в stdout
        run_dir = self.tmp / "out" / report["run_id"]
        self.assertEqual({p.name for p in run_dir.glob("report.*")}, {"report.json", "report.md", "report.html"})
        self.assertEqual(json.loads((run_dir / "report.json").read_text(encoding="utf-8")), report)
        self.assertTrue((run_dir / "report.html").read_text(encoding="utf-8").startswith("<!DOCTYPE html>"))

    def _warm_cache(self, records):
        from app.eval import judge
        for r in records:
            key = judge.cache_key(r["judged"][0], r["judged"][1], r["context"], self.JUDGE)
            judge._cache_put(self.cache, key, {"relevance": 5, "grounded": 4, "rules": 5, "wishes": 4,
                                               "timing": 5, "language": 5},
                             self.JUDGE)

    def _drop_artifacts(self, n):
        """Артефакты прогона, старшего набора (chat_answer): без последних n сценариев."""
        self._use_suite("chat_answer")
        kept, dropped = self.records[:-n], self.records[-n:]
        (self.run_dir / "artifacts.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), encoding="utf-8")
        return kept, [r["request_id"].split("#")[0] for r in dropped]

    def test_replay_missing_artifacts_warns_and_skips(self):
        kept, dropped = self._drop_artifacts(2)
        self.assertTrue(kept)
        self._warm_cache(kept)
        code, out, err, post = self._main()
        self.assertEqual(code, 0, err)
        self.assertEqual(post.await_count, 0)
        report = json.loads(out)
        self.assertEqual(set(report["scenarios"]), {r["request_id"].split("#")[0] for r in kept})
        self.assertIsNotNone(report["metrics"]["G1_pass_rate"])
        self.assertEqual((report["metrics"]["llm_calls"], report["metrics"]["cost_rub_judge"]), (0, 0))
        warning = next(w for w in report["warnings"] if "нет артефактов" in w)
        self.assertIn("нет артефактов для 2 сценариев", warning)
        self.assertTrue(all(sid in warning for sid in dropped))
        self.assertIn("нет артефактов для 2 сценариев", err)

    def test_replay_missing_artifacts_strict_fails(self):
        kept, dropped = self._drop_artifacts(2)
        self._warm_cache(kept)
        code, _out, err, post = self._main("--require-all-scenarios")
        self.assertEqual(code, 2)
        self.assertIn("нет 2 сценариев (--require-all-scenarios)", err)
        self.assertIn(dropped[0], err)
        self.assertEqual(post.await_count, 0)

    def test_replay_missing_warning_is_truncated(self):
        text = eval_run.replay_missing_warning([f"s{n}" for n in range(7)])
        self.assertIn("для 7 сценариев", text)
        self.assertTrue(text.endswith("s0, s1, s2, s3, s4, …"))

    def test_replay_divergence_is_not_tolerated(self):
        """Толерантность — только к отсутствию артефактов: битый артефакт по-прежнему валит сценарий."""
        self._warm_cache(self.records)
        broken = [{**r, "observed": {**r["observed"], "outcome": "error"}, "error_type": "boom"}
                  if n == 0 else r for n, r in enumerate(self.records)]
        (self.run_dir / "artifacts.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in broken), encoding="utf-8")
        code, out, err, _post = self._main()
        report = json.loads(out)
        self.assertEqual(code, 0, err)
        self.assertEqual(report["scenarios"][broken[0]["request_id"].split("#")[0]]["pass_rate"], 0)
        self.assertFalse(any("нет артефактов" in w for w in report["warnings"]))

    def test_replay_without_key_cold_cache_explains(self):
        code, _out, err, post = self._main()
        self.assertEqual(code, 2)
        self.assertIn(f"нужен POLZA_API_KEY: {len(self.records)} вердиктов не в кэше", err)
        self.assertEqual(post.await_count, 0)


class ReplayV5Tests(unittest.TestCase):
    """--replay пересчитывает V5 текущим валидатором по сохранённому плану."""

    DAYS = [{"day": 1, "items": [{"kind": "place", "title": "Кремль"}, {"kind": "place", "title": "Обед в Суздале"}]},
            {"day": 2, "items": [{"kind": "place", "title": "Обед в Суздале"}, {"kind": "place", "title": "Музей"}]}]

    def judged(self, days):
        return ["plan", "Ответ\n\nМаршрут:\n" + json.dumps(days, ensure_ascii=False)]

    def test_slot_repeat_rechecked_from_judged_text(self):
        observed = {"checks": {"V3": True, "V5": False}}
        out = eval_run.recheck_v5(observed, self.judged(self.DAYS))
        self.assertEqual(out["checks"], {"V3": True, "V5": True})
        self.assertFalse(observed["checks"]["V5"])   # исходный артефакт не меняется

    def test_real_place_repeat_stays_failed(self):
        days = [{"day": 1, "items": [{"title": "Кремль"}]}, {"day": 2, "items": [{"title": "кремль"}]}]
        self.assertFalse(eval_run.recheck_v5({"checks": {"V5": True}}, self.judged(days))["checks"]["V5"])

    def test_full_plan_preferred_over_judged(self):
        plan = [{"day": 1, "items": [{"title": "Обед", "location_name": "Тюбетей"}]},
                {"day": 2, "items": [{"title": "Обед", "location_name": "Тюбетей"}]}]
        out = eval_run.recheck_v5({"checks": {"V5": True}, "plan": plan}, self.judged(self.DAYS))
        self.assertFalse(out["checks"]["V5"])

    def test_no_plan_or_no_v5_untouched(self):
        observed = {"checks": {"V5": False}}
        self.assertIs(eval_run.recheck_v5(observed, ["chat_reply", "Привет"]), observed)
        self.assertIs(eval_run.recheck_v5(observed, None), observed)
        no_v5 = {"checks": {}}
        self.assertIs(eval_run.recheck_v5(no_v5, self.judged(self.DAYS)), no_v5)


class JudgeDefaultsTests(unittest.TestCase):
    def test_judge_model_differs_from_candidate(self):
        from app.config import Settings
        fields = Settings.model_fields
        self.assertNotEqual(fields["judge_model"].default, fields["llm_model"].default)
        self.assertEqual(fields["judge_model"].default, "openai/gpt-6.1-sol")
        self.assertNotEqual(fields["judge_reasoning_effort"].default, "none")   # gpt-6.1-sol: effort=none → 400


if __name__ == "__main__":
    unittest.main()
