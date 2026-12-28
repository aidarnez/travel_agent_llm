"""Суточный rollup (scripts/llm_rollup.py): чистая агрегация и CLI без Postgres."""
import io
import json
import random
import sys
import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import llm_rollup  # noqa: E402

DAY = date(2026, 12, 2)


def ts(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def call(t, **fields):
    return {"event": "llm_call_completed", "_ts": ts(t), "status": "success", "model": "m1", "git_sha": "aaa",
            **fields}


def event(name, t, **fields):
    return {"event": name, "_ts": ts(t), **fields}


RECORDS = [
    event("request_completed", "2026-12-02T10:00:05", request_id="r1", route_source="llm", trip_id=7,
          endpoint="/chat"),
    call("2026-12-02T10:00:01", request_id="r1", operation="agent_turn", stage="ideas", duration_ms=1000,
         input_tokens=1000, cached_tokens=400, output_tokens=100, cost_rub=0.5, trip_id=7),
    call("2026-12-02T10:00:02", request_id="r1", operation="agent_turn", stage="ideas", duration_ms=3000,
         input_tokens=2000, cached_tokens=0, output_tokens=200, cost_rub=0.25, trip_id=7, git_sha="bbb"),
    call("2026-12-02T10:00:03", request_id="r1", operation="agent_turn", stage="ideas", duration_ms=9000,
         status="error", cost_source="unknown", cost_rub=None, trip_id=7),
    call("2026-12-02T11:00:00", operation="chat_web_search", stage=None, duration_ms=8000, input_tokens=250,
         output_tokens=214, web_search_requests=1, cost_rub=0.5164),
    call("2026-12-02T12:00:00", operation="route_description", model="vendor/unpriced", duration_ms=1500,
         input_tokens=400, output_tokens=120, cost_source="unknown", cost_rub=None),
    call("2026-12-02T13:00:00", operation="route_intent", status="cancelled", duration_ms=5000,
         cost_source="unknown", cost_rub=None),
    call("2026-12-01T23:59:59", operation="agent_turn", stage="ideas", cost_rub=100.0),   # вчера — мимо
    call("2026-12-03T00:00:00", operation="agent_turn", stage="ideas", cost_rub=100.0),   # завтра — мимо
]


class UsageTests(unittest.TestCase):
    def rows(self, records=RECORDS):
        return {(r["operation"], r["stage"], r["route_source"], r["model"]): r
                for r in llm_rollup.aggregate_usage(records, day=DAY)}

    def test_counts_cost_percentiles_git_shas(self):
        rows = self.rows()
        agent = rows[("agent_turn", "ideas", "llm", "m1")]   # route_source — join по request_id
        self.assertEqual((agent["calls"], agent["errors"], agent["cancelled"]), (3, 1, 0))
        self.assertEqual((agent["input_tokens"], agent["cached_tokens"], agent["output_tokens"]), (3000, 400, 300))
        self.assertEqual(agent["cost_rub"], 0.75)
        self.assertEqual(agent["cost_unknown_calls"], 0)   # ошибка без usage — не «без цены»
        self.assertEqual((agent["latency_p50_ms"], agent["latency_p95_ms"]), (3000.0, 9000.0))
        self.assertEqual(agent["git_shas"], ["aaa", "bbb"])
        self.assertEqual(agent["day"], DAY)
        web = rows[("chat_web_search", "", "", "m1")]
        self.assertEqual((web["web_search_requests"], web["cost_rub"]), (1, 0.5164))
        self.assertEqual(rows[("route_description", "", "", "vendor/unpriced")]["cost_unknown_calls"], 1)
        self.assertEqual(rows[("route_intent", "", "", "m1")]["cancelled"], 1)
        self.assertEqual(sum(r["calls"] for r in rows.values()), 6)   # соседние сутки не попали

    def test_key_unique_no_nulls_and_idempotent(self):
        rows = llm_rollup.aggregate_usage(RECORDS, day=DAY)
        keys = [tuple(r[k] for k in llm_rollup.USAGE_KEY) for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(isinstance(v, (str, date)) for k in keys for v in k))   # '' вместо NULL
        shuffled = RECORDS[:]
        random.Random(1).shuffle(shuffled)
        self.assertEqual(rows, llm_rollup.aggregate_usage(shuffled, day=DAY))
        self.assertEqual(rows, llm_rollup.aggregate_usage(RECORDS, day=DAY))

    def test_v1_label_and_long_values_cut_to_columns(self):
        rows = llm_rollup.aggregate_usage(
            [call("2026-12-02T09:00:00", label="ideas", model="x" * 300, stage="s" * 40, cost_rub=0.1)], day=DAY)
        self.assertEqual(rows[0]["operation"], "agent_turn")   # v1-метка этапа → операция
        self.assertEqual((len(rows[0]["model"]), len(rows[0]["stage"])), (100, 16))

    def test_empty_day(self):
        self.assertEqual(llm_rollup.aggregate_usage([], day=DAY), [])
        self.assertEqual(llm_rollup.aggregate_trips([], day=DAY), [])


class TripTests(unittest.TestCase):
    def test_outcome_until_first_plan(self):
        records = [
            event("trip_created", "2026-11-30T09:00:00", trip_id=7, entry="chat"),
            event("request_completed", "2026-11-30T09:00:10", request_id="a", trip_id=7, endpoint="/chat"),
            call("2026-11-30T09:00:05", request_id="a", trip_id=7, cost_rub=0.2),
            *[r for r in RECORDS if r.get("trip_id") == 7],
            event("trip_planned", "2026-12-02T10:00:04", request_id="r1", trip_id=7, first=True,
                  route_source="llm", checks={"V1": True, "V3": False}, geo_coverage=0.8),
            call("2026-12-02T15:00:00", trip_id=7, cost_rub=9.0),   # после первого маршрута — не в стоимость
            event("trip_planned", "2026-12-02T15:00:01", trip_id=7, first=False, route_source="llm"),
            event("trip_planned", "2026-12-02T16:00:00", trip_id=8, first=False, route_source="template"),
            event("trip_created", "2026-12-01T08:00:00", trip_id=9, entry="prepare"),   # не в этих сутках
        ]
        rows = {r["trip_id"]: r for r in llm_rollup.aggregate_trips(records, day=DAY)}
        self.assertEqual(set(rows), {7, 8})
        t = rows[7]
        self.assertEqual((t["entry"], t["created_at"]), ("chat", ts("2026-11-30T09:00:00")))
        self.assertEqual((t["first_planned_at"], t["route_source"]), (ts("2026-12-02T10:00:04"), "llm"))
        # Ход r1 (в нём собран маршрут) считается, хотя его request_completed позже trip_planned
        self.assertEqual((t["turns_to_plan"], t["llm_calls_to_plan"]), (2, 4))
        self.assertEqual(t["cost_to_plan_rub"], 0.95)
        self.assertEqual(t["rebuilds"], 1)
        self.assertEqual(t["checks"], {"V1": True, "V3": False, "geo_coverage": 0.8})
        only_rebuild = rows[8]   # создание и первый маршрут вне окна — поля плана пустые, не нули
        self.assertEqual((only_rebuild["entry"], only_rebuild["first_planned_at"], only_rebuild["rebuilds"]),
                         (None, None, 1))
        self.assertEqual(llm_rollup.aggregate_trips(list(reversed(records)), day=DAY),
                         llm_rollup.aggregate_trips(records, day=DAY))


class PruneTests(unittest.TestCase):
    def test_cutoff_boundary(self):
        cutoff = llm_rollup.prune_cutoff(date(2026, 12, 3))
        self.assertEqual(cutoff, date(2025, 10, 29))   # day < cutoff удаляется, ровно 400 дней — остаётся
        self.assertEqual((date(2026, 12, 3) - cutoff).days, 400)
        self.assertEqual(llm_rollup.prune_cutoff(date(2026, 12, 3), days=1), date(2026, 12, 2))


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_main(self, *argv):
        out = io.StringIO()
        write = AsyncMock(return_value={"usage_upserted": 0})
        with patch.object(llm_rollup, "write", write):
            code = llm_rollup.main(["--log-dir", str(self.dir), *argv], stdout=out)
        return code, out.getvalue(), write

    def test_bad_lines_skipped_and_dry_run_writes_nothing(self):
        lines = [json.dumps({"timestamp": "2026-12-02T10:00:00+00:00", "event": "llm_call_completed",
                             "operation": "agent_turn", "model": "m1", "status": "success", "cost_rub": 0.3}),
                 "{не json", json.dumps({"event": "llm_call_completed"})]   # без timestamp — тоже битая
        (self.dir / "agent_2026-12-02.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, out, write = self.run_main("--day", "2026-12-02", "--dry-run")
        self.assertEqual(code, 0)
        write.assert_not_awaited()
        report = json.loads(out)
        self.assertEqual(report["warnings"], ["2 bad lines skipped"])
        self.assertEqual([r["cost_rub"] for r in report["llm_usage_daily"]], [0.3])

    def test_empty_day_does_not_touch_db(self):
        code, out, write = self.run_main("--day", "2026-12-02")
        self.assertEqual(code, 2)
        write.assert_not_awaited()
        self.assertIn("no records for day", out)

    def test_empty_day_with_prune_keeps_day_rows(self):
        code, _out, write = self.run_main("--day", "2026-12-02", "--prune")
        self.assertEqual(code, 2)
        kwargs = write.await_args.kwargs
        self.assertEqual((kwargs["replace_day"], kwargs["prune_before"]), (False, date(2025, 10, 28)))

    def test_bad_day_and_missing_dir(self):
        self.assertEqual(self.run_main("--day", "02.12.2026")[0], 1)
        self.assertEqual(llm_rollup.main(["--log-dir", str(self.dir / "nope"), "--day", "2026-12-02"],
                                         stdout=io.StringIO()), 1)


if __name__ == "__main__":
    unittest.main()
