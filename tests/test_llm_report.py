"""Отчёт scripts/llm_report.py на фикстурах tests/fixtures/llm_logs (v1 + v2, битые строки, отмена, вызов без цены)."""
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "tests" / "fixtures" / "llm_logs"
EXPECTED_MD = ROOT / "tests" / "fixtures" / "llm_report_expected.md"
WINDOW = ["--log-dir", str(LOGS), "--since", "7d", "--until", "2026-12-05"]

_spec = importlib.util.spec_from_file_location("llm_report", ROOT / "scripts" / "llm_report.py")
llm_report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(llm_report)


def run(*argv, now=None):
    out = io.StringIO()
    code = llm_report.main(list(argv), now=now, stdout=out)
    return code, out.getvalue()


def run_json(*argv, now=None):
    code, text = run(*argv, "--format", "json", now=now)
    return code, json.loads(text)


def group(report, key):
    return next(g for g in report["groups"] if g["key"] == key)


class ReportTests(unittest.TestCase):
    def test_empty_dir_exit_2_and_empty_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, report = run_json("--log-dir", tmp)
        self.assertEqual(code, 2)
        self.assertEqual(report["report_schema_version"], 1)
        self.assertEqual(report["warnings"], ["no records"])
        self.assertEqual(report["groups"], [])
        self.assertIsNone(report["totals"]["cost_rub"])
        self.assertEqual(report["input"]["records"], 0)
        with tempfile.TemporaryDirectory() as tmp:
            code, text = run("--log-dir", tmp)
        self.assertEqual(code, 2)
        self.assertIn("no records", text)
        # Нечитаемый каталог и плохие аргументы — код 1, а не 2
        self.assertEqual(run("--log-dir", "/nonexistent/logs")[0], 1)
        self.assertEqual(run(*WINDOW, "--group-by", "bogus")[0], 1)
        self.assertEqual(run(*WINDOW[:2], "--since", "yesterday")[0], 1)

    def test_default_log_dir_env_or_cwd_logs(self):
        """Без --log-dir: PERF_LOG_DIR, иначе ./logs от текущего каталога (в контейнере — /app/logs)."""
        from unittest import mock
        with mock.patch.dict("os.environ", {"PERF_LOG_DIR": "/srv/perf"}):
            self.assertEqual(llm_report.default_log_dir(), "/srv/perf")
        with mock.patch.dict("os.environ", {"PERF_LOG_DIR": ""}), tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(llm_report.Path, "cwd", return_value=Path(tmp)):
            self.assertEqual(llm_report.default_log_dir(), str(Path(tmp) / "logs"))
            self.assertEqual(run("--since", "7d", "--until", "2026-12-05")[0], 1)   # ./logs нет — ошибка каталога

    def test_bad_lines_counted_not_fatal(self):
        code, report = run_json(*WINDOW)
        self.assertEqual(code, 0)
        self.assertEqual(report["input"]["bad_lines"], 2)   # обрезанная строка (день 1) и не-JSON (день 2)
        self.assertEqual(report["input"]["files"], 3)
        self.assertEqual(report["input"]["records"], 44)   # 7 + 20 + 17 (день 3 — события Ф2)
        self.assertEqual(report["input"]["v1_records"], 7)
        self.assertEqual(report["input"]["git_shas"], ["abc1234"])

    def test_group_by_stage_and_operation(self):
        _, by_op = run_json(*WINDOW)
        self.assertEqual(by_op["group_by"], "operation")
        self.assertEqual([g["key"] for g in by_op["groups"]],
                         ["agent_turn", "agent_turn_or_force", "chat_web_search", "map_web_search",
                          "route_description", "route_intent"])
        turn = group(by_op, "agent_turn")
        self.assertEqual((turn["calls"], turn["outcomes"], turn["tokens"]),
                         (3, {"ok": 1}, {"input": 7500, "cached": 4400, "output": 600}))
        self.assertEqual(group(by_op, "route_intent")["cancelled"], 1)
        self.assertEqual(group(by_op, "map_web_search")["errors"], 1)
        self.assertEqual(group(by_op, "agent_turn_or_force")["truncated"], 1)
        self.assertEqual(group(by_op, "route_description")["retries"], 1)
        self.assertIsNone(group(by_op, "agent_turn_or_force")["outcomes"])   # v1: событий операций нет
        _, by_stage = run_json(*WINDOW, "--group-by", "stage")
        self.assertEqual({g["key"]: g["calls"] for g in by_stage["groups"]},
                         {"ideas": 1, "planned": 2, "transport": 2, "-": 3})
        _, by_endpoint = run_json(*WINDOW, "--group-by", "endpoint")
        self.assertEqual({g["key"]: g["calls"] for g in by_endpoint["groups"]},
                         {"/chat": 7, "/trips/{id}/map-locations": 1})
        _, by_model = run_json(*WINDOW, "--group-by", "model")
        self.assertEqual({g["key"] for g in by_model["groups"]},
                         {"qwen/qwen3.8-flash", "openai/gpt-6.1-sol", "vendor/unpriced-model"})

    def test_percentiles_match_analyze_perf(self):
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "analyze_perf.py"), str(LOGS)],
                                capture_output=True, text=True, check=True)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        old = next(r for r in rows if r["group"] == ["llm_call_completed", "transport", "qwen/qwen3.8-flash"])
        _, report = run_json(*WINDOW, "--group-by", "stage")
        new = group(report, "transport")["latency_ms"]
        self.assertEqual((new["p50"], new["p95"]), (old["duration_ms"]["p50"], old["duration_ms"]["p95"]))
        values = [5.0, 1.0, 3.0, 2.0, 4.0, 10.0]
        for p in (.5, .9, .95):
            self.assertEqual(llm_report.percentile(values, p),
                             round(sorted(values)[round((len(values) - 1) * p)], 1))
        self.assertIsNone(llm_report.percentile([], .5))
        # analyze_perf по-прежнему читает и v1, и v2 записи
        self.assertTrue(any(r["group"][0] == "request_completed" for r in rows))

    def test_route_source_joined_from_request_completed(self):
        _, report = run_json(*WINDOW, "--group-by", "route_source")
        calls = {g["key"]: g["calls"] for g in report["groups"]}
        # route_source есть только в request_completed — на вызовы попадает join-ом по request_id
        self.assertEqual(calls, {"llm": 3, "template": 2, "-": 3})
        self.assertAlmostEqual(group(report, "llm")["cost_rub"], 0.8839, places=4)

    def test_cost_per_first_plan_by_route_source(self):
        _, report = run_json(*WINDOW)
        routes = report["routes"]
        # Поездка 42: 0.5 + 0.3 (agent_turn) + 0.5163875 (поиск) до trip_planned; ошибка карты — позже.
        # Поездка 44 (день 3): вызовов с ценой нет → 0. Итого (1.3164 + 0) / 2
        self.assertEqual(routes["llm"], {"first_plans": 2, "cost_per_plan_rub": 0.6582, "rebuilds": 0, "share": 0.5})
        # Поездка 43: route_description без цены, отменённый route_intent не оценивается
        self.assertEqual(routes["template"]["cost_per_plan_rub"], 0.0)
        self.assertEqual(routes["template_manual"]["first_plans"], 1)
        # Пересборка (first=false) — не первый маршрут: в C4 не входит, считается в rebuilds
        self.assertEqual(routes["route_edit"],
                         {"first_plans": 0, "cost_per_plan_rub": None, "rebuilds": 1, "share": 0.0})
        self.assertEqual(report["totals"]["deterministic_route_share"], 0.5)

    def test_quality_from_postcheck_and_trip_planned(self):
        _, report = run_json(*WINDOW)
        q = report["quality"]
        # 3 agent_postcheck: перехват этапа, обрезка вопроса и кнопок — в r8; чужие id и досборка — в r9
        self.assertEqual((q["postchecks"], q["stage_override"], q["reply_trimmed"], q["buttons_dropped"],
                          q["unknown_ids"], q["forced_plan"]), (3, 0.3333, 0.3333, 0.3333, 0.3333, 0.3333))
        # trip_planned v1-формата (без checks) в Q5 не входят: учтены 3 плана дня 3
        self.assertEqual(q["plans_checked"], 3)
        self.assertEqual(q["plan_checks"], {"V1": 1.0, "V2": 1.0, "V3": 0.6667, "V4": 1.0, "V5": 1.0, "V6": 0.6667})
        self.assertEqual(q["geo_coverage_p50"], 0.9)
        # Q8: 3 из 6 предложенных карточек подтверждены; ошибка поиска считается отдельно
        self.assertEqual((q["web_searches"], q["web_errors"], q["web_verified"]), (3, 1, 0.5))
        self.assertIsNone(q["web_verified_map"])

    def test_funnel_created_reached_turns_rebuilds(self):
        _, report = run_json(*WINDOW)
        f = report["funnel"]
        # Когорта: 44 (chat, маршрут), 45 (prepare, шаблон вручную), 46 (chat, без маршрута)
        self.assertEqual((f["trips_created"], f["reached_plan"], f["reach_rate"]), (3, 2, 0.6667))
        self.assertEqual(f["by_entry"], {"chat": {"created": 2, "reached_plan": 1, "reach_rate": 0.5},
                                         "prepare": {"created": 1, "reached_plan": 1, "reach_rate": 1.0}})
        # P2: у 44 — 2 хода (ход сборки маршрута включён), у 45 — 1; percentile как в analyze_perf
        self.assertEqual(f["turns_to_plan_p50"], 1)
        # P3: первые маршруты 42, 43, 44, 45; одна пересборка 44
        self.assertEqual((f["first_plans"], f["rebuilds"], f["rebuild_rate"]), (4, 1, 0.25))

    def test_v1_backfill_cost_marked(self):
        prices = llm_report.llm_obs.load_prices(LOGS / "llm_prices.json")
        v1 = {"event": "llm_call_completed", "model": "qwen/qwen3.8-flash", "input_tokens": 2000,
              "output_tokens": 800, "cached_tokens": 0}
        cost, source = llm_report.call_cost(v1, prices)
        self.assertEqual(source, "table_backfill")
        self.assertAlmostEqual(cost, (2000 * 17.982 + 800 * 59.94) / 1e6)
        self.assertEqual(llm_report.call_cost({**v1, "model": "x/y"}, prices), (None, "unknown"))
        # v2 с явным unknown не досчитывается задним числом
        self.assertEqual(llm_report.call_cost({**v1, "cost_rub": None, "cost_source": "unknown"}, prices),
                         (None, "unknown"))
        _, report = run_json(*WINDOW)
        self.assertIn("2 v1 calls costed by current price table (table_backfill)", report["warnings"])
        self.assertAlmostEqual(group(report, "agent_turn_or_force")["cost_rub"], 0.0839, places=4)
        # Без таблицы цен v1-вызовы остаются без стоимости
        with tempfile.TemporaryDirectory() as tmp:
            _, bare = run_json(*WINDOW, "--prices", str(Path(tmp) / "missing.json"))
        self.assertIsNone(group(bare, "agent_turn_or_force")["cost_rub"])

    def test_strict_low_coverage_exit_3(self):
        code, report = run_json(*WINDOW, "--strict")
        self.assertEqual(code, 3)
        self.assertEqual(report["totals"]["cost_coverage"], 0.8333)   # 5 из 6 успешных вызовов с ценой
        self.assertTrue(report["totals"]["cost_lower_bound"])
        self.assertEqual(run(*WINDOW)[0], 0)   # без --strict — 0
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(LOGS / "agent_2026-12-02.jsonl", tmp)
            path = Path(tmp) / "agent_2026-12-02.jsonl"
            rows = [line for line in path.read_text().splitlines() if '"llm_call_completed"' in line
                    and '"provider"' in line and "unpriced" not in line]
            path.write_text("\n".join(rows) + "\n")
            self.assertEqual(run("--log-dir", tmp, "--since", "7d", "--until", "2026-12-05", "--strict")[0], 0)
            with path.open("a") as fh:
                record = {"timestamp": "2026-12-02T15:00:00+00:00", "event": "x", "schema_version": 3}
                fh.write(json.dumps(record) + "\n")
            self.assertEqual(run("--log-dir", tmp, "--since", "7d", "--until", "2026-12-05", "--strict")[0], 3)

    def test_since_relative_and_absolute(self):
        _, day2 = run_json("--log-dir", str(LOGS), "--since", "2026-12-02", "--until", "2026-12-02")
        self.assertEqual(day2["period"], {"from": "2026-12-02T00:00:00Z", "to": "2026-12-03T00:00:00Z"})
        self.assertEqual((day2["input"]["records"], day2["input"]["v1_records"]), (20, 0))
        _, day1 = run_json("--log-dir", str(LOGS), "--since", "24h", "--until", "2026-12-01")
        self.assertEqual((day1["input"]["records"], day1["input"]["v1_records"]), (7, 7))
        now = datetime(2026, 12, 2, 10, 30, tzinfo=UTC)
        code, morning = run_json("--log-dir", str(LOGS), "--since", "2h", now=now)
        self.assertEqual(code, 0)
        self.assertEqual(morning["period"], {"from": "2026-12-02T08:30:00Z", "to": "2026-12-02T10:30:00Z"})
        self.assertEqual(morning["input"]["records"], 10)
        code, _ = run_json("--log-dir", str(LOGS), "--since", "7d", now=datetime(2027, 1, 1, tzinfo=UTC))
        self.assertEqual(code, 2)

    def test_prices_catalog_strings_and_max_over_providers(self):
        spec = importlib.util.spec_from_file_location("llm_prices", ROOT / "scripts" / "llm_prices.py")
        llm_prices = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(llm_prices)
        # Форма каталога polza (§12): цены строками, несколько провайдеров, провайдер в ответе не указан
        catalog = {"data": [
            {"id": "qwen/qwen3.8-flash", "providers": [
                {"name": "a", "pricing": {"prompt_per_million": "17.98200000", "completion_per_million": "59.94000000",
                                          "input_cache_read_per_million": "3.59640000", "currency": "RUB"}},
                {"name": "b", "pricing": {"prompt_per_million": "20", "completion_per_million": "50",
                                          "currency": "RUB", "unknown_key": {"x": 1}}},
                {"name": "c", "pricing": {"prompt_per_million": "1", "completion_per_million": "1", "currency": "USD"}},
                {"name": "d"}]},
            {"id": "no/pricing", "providers": [{"name": "a"}]},
            {"id": "top/level", "pricing": {"prompt_per_million": 5, "completion_per_million": "7"}},
            "garbage"]}
        models = llm_prices.parse_catalog(catalog)
        self.assertEqual(models["qwen/qwen3.8-flash"], {"input_per_m": 20.0, "output_per_m": 59.94,
                                                        "cached_per_m": 3.5964, "web_search": None, "request": None})
        self.assertEqual(set(models), {"qwen/qwen3.8-flash", "top/level"})
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp) / "catalog.json", Path(tmp) / "logs" / "llm_prices.json"
            source.write_text(json.dumps(catalog))
            self.assertEqual(llm_prices.main(["--input", str(source), "--out", str(out)]), 0)
            written = json.loads(out.read_text())
            self.assertEqual(written["currency"], "RUB")
            prices = llm_report.llm_obs.load_prices(out)
            self.assertEqual(prices["qwen/qwen3.8-flash"].input_per_m, 20.0)

    def test_quality_and_funnel_null_without_phase2_events(self):
        # День 1 — только v1-записи: разделы есть, но без данных — null, а не 0, и отчёт не падает
        code, report = run_json("--log-dir", str(LOGS), "--since", "2026-12-01", "--until", "2026-12-01")
        self.assertEqual(code, 0)
        quality, funnel = report["quality"], report["funnel"]
        for field in ("stage_override", "reply_trimmed", "buttons_dropped", "unknown_ids", "plan_checks",
                      "geo_coverage_p50", "web_verified"):
            self.assertIsNone(quality[field], field)
        for field in ("trips_created", "reached_plan", "turns_to_plan_p50", "rebuild_rate"):
            self.assertIsNone(funnel[field], field)
        self.assertEqual(report["routes"], {})
        code, text = run("--log-dir", str(LOGS), "--since", "2026-12-01", "--until", "2026-12-01")
        for section in ("## Пути маршрута", "## Качество", "## Воронка"):
            self.assertIn(section, text)
        # Пустой каталог: та же структура разделов
        with tempfile.TemporaryDirectory() as tmp:
            code, empty = run_json("--log-dir", tmp)
        self.assertEqual(code, 2)
        self.assertIsNone(empty["quality"]["stage_override"])
        self.assertIsNone(empty["funnel"]["trips_created"])

    def test_markdown_snapshot(self):
        code, text = run(*WINDOW)
        self.assertEqual(code, 0)
        self.assertEqual(text, EXPECTED_MD.read_text(encoding="utf-8"))
        # Сводка и предупреждения — наверху, детали ниже, легенда в конце
        sections = ("> **Предупреждения:**", "## Сводка", "## Стоимость по операциям", "## Техника по операциям",
                    "## Сложность по этапам", "## Качество", "### Структура плана (Q5): V1–V6", "## Воронка",
                    "## Пути маршрута", "## Как читать метрики")
        positions = [text.index(section) for section in sections]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("## Предупреждения", text)
        # Итоги, качество и воронка — таблицы, а не списки
        self.assertNotIn("\n- ", text)
        self.assertIn("| итого, ₽ | ≥ 1.4185 |", text)
        quality = text[text.index("## Качество"):text.index("## Воронка")]
        self.assertIn("| метрика | значение | что значит |", quality)
        self.assertIn("| Q1 перехват этапа | 33.3% |", quality)
        # V1–V6 расшифрованы
        self.assertIn("| валидатор | pass | что проверяет |", quality)
        for check in llm_report.PLAN_CHECKS:
            self.assertIn(f"| {check} | ", quality)
            self.assertIn(llm_report.llm_obs.VALIDATOR_DOCS[check], quality)

    def test_markdown_without_warnings_or_quality(self):
        # День 1: без событий качества — одна строка внутри таблицы; пустых предупреждений нет вовсе
        code, text = run("--log-dir", str(LOGS), "--since", "2026-12-01", "--until", "2026-12-01")
        quality = text[text.index("## Качество"):text.index("## Воронка")]
        self.assertIn("| — | нет событий качества в окне |", quality)
        self.assertNotIn("\n- ", text)
        no_warn = llm_report.render_markdown({**run_json(*WINDOW)[1], "warnings": []})
        self.assertNotIn("Предупреждения", no_warn)


if __name__ == "__main__":
    unittest.main()
