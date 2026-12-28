"""Суточный rollup JSONL-логов LLM в Postgres (docs/design/llm-metrics-design.md §3.4, Ф4).

    python scripts/llm_rollup.py [--day YYYY-MM-DD] [--log-dir DIR] [--dry-run] [--prune] [--prices PATH]

- `--day` по умолчанию — вчера (UTC); cron: 03:10 UTC.
- `llm_usage_daily`: вызовы `llm_call_completed` за сутки по `(operation, stage, route_source, model)`;
  `route_source` — join по `request_id` с `request_completed` (как в llm_report.py), пустая строка вместо NULL.
- `trip_outcomes`: поездки, у которых за сутки было `trip_created`/`trip_planned`. Чтобы досчитать ходы и
  стоимость до первого маршрута, читается окно в 29 дней до конца суток (столько живёт JSONL).
- Запись идемпотентна: `INSERT … ON CONFLICT DO UPDATE … WHERE значения изменились` — повторный запуск
  за тот же день не меняет ни одной строки (даже `updated_at`). Группы дня, которых больше нет в логах,
  удаляются. Если за день нет ни одной записи (лог уже удалён ротацией) — БД не трогается, код 2.
- В `trip_outcomes` старые значения не затираются пустыми: если окно уже не видит первый маршрут или
  создание поездки (ротация), остаются ранее записанные; `rebuilds` только растёт (GREATEST).
- Поездки, которых уже нет в `trips`, пропускаются (FK); их `trip_outcomes` удалил `ON DELETE CASCADE`.
- `--prune` удаляет `llm_usage_daily` с `day < --day − LLM_RETENTION_DAYS` (400); `trip_outcomes` не чистится.
- `--dry-run` печатает JSON строк и ничего не пишет в БД (и без подключения к ней).

Коды выхода: 0 — записано (или dry-run); 1 — ошибка аргументов, каталога или БД; 2 — за день нет записей.
Агрегация — чистые функции (`aggregate_usage`, `aggregate_trips`, `prune_cutoff`), тестируются без БД.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:   # sqlalchemy импортируется лениво (--dry-run работает без БД)
    from sqlalchemy import ColumnElement, CursorResult, Executable, Table
    from sqlalchemy.ext.asyncio import AsyncSession

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import llm_report  # noqa: E402  (percentile, call_cost, read_records — одни числа с отчётом)

from app import llm_obs  # noqa: E402  (после sys.path: запуск как скрипт)

LOOKBACK_DAYS = 29          # срок жизни JSONL (perf.py) — глубже логов всё равно нет
DEFAULT_RETENTION_DAYS = 400
EXIT_OK, EXIT_ERROR, EXIT_EMPTY = 0, 1, 2
USAGE_KEY = ("day", "operation", "stage", "route_source", "model")
_LIMITS = {"operation": 40, "stage": 16, "route_source": 20, "model": 100, "entry": 16}
_num = llm_report._num


def _cut(value, field) -> str:
    return str(value or "")[:_LIMITS[field]]


def prune_cutoff(day: date, days: int = DEFAULT_RETENTION_DAYS) -> date:
    """Первый сохраняемый день: удаляются строки с day < cutoff (ровно `days` дней назад — ещё храним)."""
    return day - timedelta(days=days)


def day_window(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, UTC)
    return start, start + timedelta(days=1)


def _requests(records) -> dict:
    return {r["request_id"]: r for r in records if r.get("event") == "request_completed" and r.get("request_id")}


def aggregate_usage(records, *, day: date, prices: dict | None = None, requests: dict | None = None) -> list[dict]:
    """Строки llm_usage_daily за `day` (записи вне суток игнорируются). `requests` — для join route_source,
    по умолчанию собираются из тех же records."""
    start, end = day_window(day)
    requests = _requests(records) if requests is None else requests
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in records:
        if row.get("event") != "llm_call_completed" or not (start <= row["_ts"] < end):
            continue
        operation = row.get("operation") or llm_obs.operation_for(str(row.get("label") or ""))
        route_source = (requests.get(row.get("request_id")) or {}).get("route_source")
        key = (day, _cut(operation, "operation"), _cut(row.get("stage"), "stage"),
               _cut(route_source, "route_source"), _cut(row.get("model") or "unknown", "model"))
        groups[key].append(row)
    out = []
    for key, rows in sorted(groups.items()):
        costs = [llm_report.call_cost(r, prices or {})[0] for r in rows]
        durations = [r["duration_ms"] for r in rows if _num(r.get("duration_ms")) is not None]
        out.append({
            **dict(zip(USAGE_KEY, key, strict=True)),
            "calls": len(rows),
            "errors": sum(r.get("status") == "error" for r in rows),
            "cancelled": sum(r.get("status") == "cancelled" for r in rows),
            "input_tokens": sum(_num(r.get("input_tokens")) or 0 for r in rows),
            "cached_tokens": sum(_num(r.get("cached_tokens")) or 0 for r in rows),
            "output_tokens": sum(_num(r.get("output_tokens")) or 0 for r in rows),
            "web_search_requests": sum(_num(r.get("web_search_requests")) or 0 for r in rows),
            "cost_rub": round(sum(c for c in costs if c is not None), 4),
            # как в отчёте: без цены — успешные вызовы; ошибки и отмены без usage считаются отдельно
            "cost_unknown_calls": sum(r.get("status") == "success" and c is None
                                      for r, c in zip(rows, costs, strict=True)),
            "latency_p50_ms": llm_report.percentile(durations, .5),
            "latency_p95_ms": llm_report.percentile(durations, .95),
            "git_shas": sorted({r["git_sha"] for r in rows if isinstance(r.get("git_sha"), str)}),
        })
    return out


def aggregate_trips(records, *, day: date, prices: dict | None = None) -> list[dict]:
    """Строки trip_outcomes для поездок с trip_created/trip_planned за `day`. `records` — окно до конца суток
    (обычно 29 дней): ходы и стоимость до первого маршрута считаются по всему окну."""
    start, end = day_window(day)
    records = [r for r in records if r["_ts"] < end]
    touched = {r["trip_id"] for r in records if r.get("event") in ("trip_created", "trip_planned")
               and isinstance(r.get("trip_id"), int) and start <= r["_ts"] < end}
    by_trip: dict[int, list[dict]] = defaultdict(list)
    for r in sorted(records, key=lambda r: r["_ts"]):
        if r.get("trip_id") in touched:
            by_trip[r["trip_id"]].append(r)
    out = []
    for trip_id in sorted(touched):
        rows = by_trip[trip_id]
        created = next((r for r in rows if r.get("event") == "trip_created"), None)
        planned = [r for r in rows if r.get("event") == "trip_planned"]
        first = next((r for r in planned if r.get("first") is True), None)
        row = {"trip_id": trip_id, "entry": (_cut(created.get("entry"), "entry") or None) if created else None,
               "created_at": created["_ts"] if created else None,
               "first_planned_at": None, "route_source": None, "turns_to_plan": None, "llm_calls_to_plan": None,
               "cost_to_plan_rub": None, "rebuilds": sum(r.get("first") is False for r in planned), "checks": {}}
        if first is not None:
            # Ход, в котором маршрут собран, тоже считается: trip_planned пишется раньше его request_completed
            turns = [r for r in rows if r.get("event") == "request_completed"
                     and (r.get("endpoint") or "/chat") == "/chat"
                     and (r["_ts"] <= first["_ts"] or r.get("request_id") == first.get("request_id"))]
            calls = [r for r in rows if r.get("event") == "llm_call_completed"
                     and (r["_ts"] <= first["_ts"] or r.get("request_id") == first.get("request_id"))]
            costs = [c for c in (llm_report.call_cost(r, prices or {})[0] for r in calls) if c is not None]
            checks = {k: v for k, v in (first.get("checks") or {}).items() if isinstance(v, bool)}
            if _num(first.get("geo_coverage")) is not None:
                checks["geo_coverage"] = first["geo_coverage"]
            row.update(first_planned_at=first["_ts"], route_source=_cut(first.get("route_source"), "route_source")
                       or None, turns_to_plan=len(turns), llm_calls_to_plan=len(calls),
                       cost_to_plan_rub=round(sum(costs), 4) if costs else None, checks=checks)
        out.append(row)
    return out


# ---------- чтение ----------

def load(log_dir: Path, day: date):
    """(records окна LOOKBACK_DAYS до конца суток, есть ли записи за сами сутки, bad_lines)."""
    start, end = day_window(day)
    records, _files, bad = llm_report.read_records(log_dir, start - timedelta(days=LOOKBACK_DAYS - 1), end)
    return records, any(start <= r["_ts"] for r in records), bad


# ---------- запись в Postgres ----------

async def write(usage_rows: list[dict], trip_rows: list[dict], *, day: date, replace_day: bool,
                prune_before: date | None) -> dict:
    """replace_day=False (за день нет записей) — строки дня не трогаем вовсе, только prune."""
    from sqlalchemy import delete, func, not_, or_, select, tuple_
    from sqlalchemy.dialects.postgresql import insert

    from app.db import SessionLocal, engine
    from app.models import LlmUsageDaily, Trip, TripOutcome

    stats = {"usage_upserted": 0, "usage_stale_deleted": 0, "trips_upserted": 0, "trips_skipped_missing": 0,
             "pruned": 0}
    try:
        async with SessionLocal() as session, session.begin():
            usage = cast("Table", LlmUsageDaily.__table__)
            # Группы дня, которых больше нет в логах (перезапуск после правки логики) — удаляем
            keep = [tuple(r[k] for k in USAGE_KEY[1:]) for r in usage_rows]
            if replace_day:
                stale = delete(usage).where(usage.c.day == day)
                if keep:
                    stale = stale.where(not_(tuple_(usage.c.operation, usage.c.stage, usage.c.route_source,
                                                    usage.c.model).in_(keep)))
                stats["usage_stale_deleted"] = await _rowcount(session, stale)
            if usage_rows:
                stmt = insert(usage).values(usage_rows)
                values = {c: stmt.excluded[c] for c in usage_rows[0] if c not in USAGE_KEY}
                stmt = stmt.on_conflict_do_update(
                    constraint="uq_llm_usage_daily_key", set_=values,
                    where=or_(*(usage.c[c].is_distinct_from(v) for c, v in values.items())))
                stats["usage_upserted"] = await _rowcount(session, stmt)

            if trip_rows:
                ids = [r["trip_id"] for r in trip_rows]
                existing = set((await session.execute(select(Trip.id).where(Trip.id.in_(ids)))).scalars())
                rows = [r for r in trip_rows if r["trip_id"] in existing]
                stats["trips_skipped_missing"] = len(trip_rows) - len(rows)
                if rows:
                    t = cast("Table", TripOutcome.__table__)
                    stmt = insert(t).values(rows)
                    ex = stmt.excluded
                    lost_plan = ex.first_planned_at.is_(None)   # окно больше не видит первый маршрут
                    merged: dict[str, ColumnElement[Any]] = {c: func.coalesce(ex[c], t.c[c])
                                                             for c in ("entry", "created_at")}
                    for c in ("first_planned_at", "route_source", "turns_to_plan", "llm_calls_to_plan",
                              "cost_to_plan_rub", "checks"):
                        merged[c] = _case(lost_plan, t.c[c], ex[c])
                    merged["rebuilds"] = func.greatest(ex.rebuilds, t.c.rebuilds)
                    stmt = stmt.on_conflict_do_update(
                        index_elements=[t.c.trip_id], set_={**merged, "updated_at": func.now()},
                        where=or_(*(t.c[c].is_distinct_from(v) for c, v in merged.items())))
                    stats["trips_upserted"] = await _rowcount(session, stmt)

            if prune_before is not None:
                stats["pruned"] = await _rowcount(session, delete(usage).where(usage.c.day < prune_before))
    finally:
        await engine.dispose()
    return stats


async def _rowcount(session: AsyncSession, stmt: Executable) -> int:
    """Число затронутых строк DML (INSERT/UPDATE/DELETE возвращают CursorResult)."""
    result = cast("CursorResult[Any]", await session.execute(stmt))
    return result.rowcount or 0


def _case(cond, then, other):
    from sqlalchemy import case
    return case((cond, then), else_=other)


# ---------- CLI ----------

def _json_default(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else str(value)


def main(argv=None, *, stdout=None) -> int:
    stdout = stdout or sys.stdout
    parser = argparse.ArgumentParser(description="Суточный rollup LLM-логов в Postgres")
    parser.add_argument("--day", help="YYYY-MM-DD (UTC), по умолчанию вчера")
    parser.add_argument("--log-dir", default=llm_report.default_log_dir())
    parser.add_argument("--prices",
                        help="таблица цен для v1-записей без cost_rub (по умолчанию <log-dir>/llm_prices.json)")
    parser.add_argument("--dry-run", action="store_true", help="напечатать строки JSON, БД не трогать")
    parser.add_argument("--prune", action="store_true", help="удалить llm_usage_daily старше LLM_RETENTION_DAYS")
    args = parser.parse_args(argv)
    try:
        day = date.fromisoformat(args.day) if args.day else datetime.now(UTC).date() - timedelta(days=1)
    except ValueError:
        print(f"llm_rollup: bad --day: {args.day}", file=sys.stderr)
        return EXIT_ERROR
    log_dir = Path(args.log_dir)
    if not log_dir.is_dir():
        print(f"llm_rollup: log dir not readable: {log_dir}", file=sys.stderr)
        return EXIT_ERROR

    from app.config import get_settings
    retention = get_settings().llm_retention_days
    prices = llm_obs.load_prices(Path(args.prices) if args.prices else log_dir / "llm_prices.json")
    records, has_day, bad = load(log_dir, day)
    warnings = [f"{bad} bad lines skipped"] if bad else []
    usage_rows = aggregate_usage(records, day=day, prices=prices) if has_day else []
    trip_rows = aggregate_trips(records, day=day, prices=prices) if has_day else []
    if not has_day:
        warnings.append("no records for day: database not touched")
    cutoff = prune_cutoff(day, retention) if args.prune else None
    summary = {"day": day.isoformat(), "dry_run": args.dry_run, "records_in_window": len(records),
               "prune_before": cutoff.isoformat() if cutoff else None, "warnings": warnings}

    if args.dry_run:
        stdout.write(json.dumps({**summary, "llm_usage_daily": usage_rows, "trip_outcomes": trip_rows},
                                ensure_ascii=False, indent=1, default=_json_default) + "\n")
        return EXIT_OK if has_day else EXIT_EMPTY
    if not has_day and cutoff is None:
        stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
        return EXIT_EMPTY
    try:
        stats = asyncio.run(write(usage_rows, trip_rows, day=day, replace_day=has_day, prune_before=cutoff))
    except Exception as exc:   # БД недоступна, нет миграции 0017_llm_metrics и т.п.
        print(f"llm_rollup: database error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    stdout.write(json.dumps({**summary, "usage_rows": len(usage_rows), "trip_rows": len(trip_rows), **stats},
                            ensure_ascii=False) + "\n")
    return EXIT_OK if has_day else EXIT_EMPTY


if __name__ == "__main__":
    sys.exit(main())
