"""Отчёт по вызовам LLM из JSONL-логов perf: техника, стоимость, сложность, пути маршрута, качество, воронка
(docs/design/llm-metrics-design.md §7).

    python scripts/llm_report.py [--log-dir DIR] [--since 7d|24h|2026-12-01] [--until 2026-12-05]
                                 [--group-by operation|stage|route_source|model|endpoint] [--format md|json]
                                 [--prices PATH] [--strict]

Коды выхода: 0 — отчёт построен; 1 — ошибка аргументов или нечитаемый каталог; 2 — в окне нет записей
(печатается пустой отчёт с warnings=["no records"]); 3 — только с --strict: покрытие стоимости < 0.95
или встречен schema_version > 2.

Только stdlib. Даты без времени: --since D — с начала дня D, --until D — включая весь день D (UTC).
Относительный --since (7d, 24h) отсчитывается от --until, а без него — от текущего момента.
Покрытие стоимости считается по успешным вызовам: ошибки и отмены без usage показываются отдельно (T3).
Качество (Q1–Q8) и воронка (P1–P3) — по событиям Ф2 (agent_postcheck, trip_planned, trip_created,
chat_web_search_result); на логах без них поля этих разделов — null.
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import llm_obs  # noqa: E402  (только stdlib внутри)
from app.eval.renderers.tables import markdown_table as _table  # noqa: E402  (общие таблицы с eval_run)

REPORT_SCHEMA_VERSION = 1
GROUP_BY = ("operation", "stage", "route_source", "model", "endpoint")
STAGES = ("discovery", "ideas", "transport", "lodging", "planned")
WEB_OPERATIONS = ("chat_web_search", "map_web_search")
PLAN_CHECKS = ("V1", "V2", "V3", "V4", "V5", "V6")
STRICT_COVERAGE = 0.95
EXIT_OK, EXIT_ARGS, EXIT_EMPTY, EXIT_STRICT = 0, 1, 2, 3


class ArgumentError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):   # argparse по умолчанию выходит с кодом 2, а 2 у нас — «нет записей»
        raise ArgumentError(message)


def percentile(values, p):
    """Как в scripts/analyze_perf.py:19-21 — одинаковые числа в обоих скриптах."""
    values = sorted(values)
    return round(values[round((len(values)-1)*p)], 1) if values else None


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _ratio(a, b, digits=4):
    return round(a / b, digits) if b else None


def _money(value):
    return round(value, 4) if value is not None else None


# ---------- аргументы и окно ----------

def _parse_moment(text, *, end):
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = datetime.combine(date.fromisoformat(text), datetime.min.time(), UTC)
            return day + timedelta(days=1) if end else day
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ArgumentError(f"bad date: {text}") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def window(since, until, now):
    to = _parse_moment(until, end=True) if until else now
    match = re.fullmatch(r"(\d+)([dh])", since or "")
    if match:
        amount = int(match.group(1))
        start = to - (timedelta(days=amount) if match.group(2) == "d" else timedelta(hours=amount))
    else:
        start = _parse_moment(since, end=False)
    if start >= to:
        raise ArgumentError("--since must be before --until")
    return start, to


def _iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- чтение ----------

def read_records(log_dir: Path, start, to):
    """(records, files, bad_lines). Файлы выбираются по дате в имени, записи — по timestamp."""
    records, files, bad = [], 0, 0
    for path in sorted(log_dir.glob("agent_????-??-??.jsonl")):
        try:
            day = date.fromisoformat(path.stem[6:])
        except ValueError:
            continue
        if not (start.date() <= day <= to.date()):
            continue
        files += 1
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                moment = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
                if not moment.tzinfo:
                    moment = moment.replace(tzinfo=UTC)
            except (ValueError, KeyError, TypeError, AttributeError):
                bad += 1
                continue
            if start <= moment < to:
                row["_ts"] = moment
                records.append(row)
    return records, files, bad


# ---------- стоимость одного вызова ----------

def call_cost(row, prices):
    """(cost_rub|None, cost_source). v1-записи с токенами досчитываются по таблице: table_backfill."""
    cost = _num(row.get("cost_rub"))
    if cost is not None:
        return cost, row.get("cost_source") or "provider"
    if "cost_source" in row:
        return None, "unknown"
    price = prices.get(row.get("model"))
    if price is None or _num(row.get("input_tokens")) is None:
        return None, "unknown"
    usage = llm_obs.Usage(input_tokens=row.get("input_tokens"), output_tokens=_num(row.get("output_tokens")),
                          cached_tokens=_num(row.get("cached_tokens")),
                          web_search_requests=_num(row.get("web_search_requests")))
    return llm_obs.estimate_cost(usage, price), "table_backfill"


# ---------- отчёт ----------

def _empty_report(start, to, group_by, inputs, warnings):
    return {"report_schema_version": REPORT_SCHEMA_VERSION,
            "period": {"from": _iso(start), "to": _iso(to)}, "input": inputs, "group_by": group_by,
            "groups": [], "totals": {"cost_rub": None, "cost_lower_bound": False, "cost_coverage": None,
                                     "cost_drift_p50": None, "monthly_run_rate_rub": None},
            "turns": {}, "complexity": {}, "routes": {}, "quality": _quality_section([]),
            "funnel": _funnel_section([], {}), "warnings": warnings}


def _inputs_section(records, files, bad_lines):
    """report["input"]: файлы, записи, битые строки, v1/новее схемы, git_sha."""
    newer = sum(isinstance(r.get("schema_version"), int) and r["schema_version"] > llm_obs.SCHEMA_VERSION
                for r in records)
    return {"files": files, "records": len(records), "bad_lines": bad_lines,
            "v1_records": sum("schema_version" not in r for r in records),
            "git_shas": sorted({r["git_sha"] for r in records if isinstance(r.get("git_sha"), str)}),
            "newer_schema_records": newer}


def _group_key(group_by, requests):
    """Функция (строка, операция) → ключ группы; route_source и endpoint — через join по request_id."""
    def endpoint(row):
        if row.get("endpoint"):
            return row["endpoint"]
        req = requests.get(row.get("request_id"))
        if req is not None:
            return req.get("endpoint") or "/chat"   # v1: request_completed писался только для POST /chat
        return None

    def key(row, operation=None):
        if group_by == "operation":
            return operation
        if group_by == "stage":
            return row.get("stage")
        if group_by == "model":
            return row.get("model")
        if group_by == "endpoint":
            return endpoint(row)
        return (requests.get(row.get("request_id")) or {}).get("route_source")   # join по request_id
    return key


def _cost_calls(records, prices, warnings):
    """llm_call_completed с вычисленными _op, _cost, _source (+ предупреждения про v1-записи)."""
    calls = [r for r in records if r.get("event") == "llm_call_completed"]
    ambiguous = 0
    for row in calls:
        row["_op"] = row.get("operation") or llm_obs.operation_for(str(row.get("label") or ""))
        ambiguous += row["_op"] == llm_obs.AMBIGUOUS_V1_OPERATION
        row["_cost"], row["_source"] = call_cost(row, prices)
    if ambiguous:
        warnings.append(f"planned: v1 label ambiguous (agent_turn vs force_plan) for {ambiguous} records")
    backfill = sum(r["_source"] == "table_backfill" for r in calls)
    if backfill:
        warnings.append(f"{backfill} v1 calls costed by current price table (table_backfill)")
    return calls


def _usage_row(name, rows, ops, total_cost):
    """Строка группы: вызовы, ошибки, латентность, токены, стоимость и её доля."""
    durations = [r["duration_ms"] for r in rows if _num(r.get("duration_ms")) is not None]
    tokens = {field: sum(_num(r.get(field + "_tokens")) or 0 for r in rows) for field in ("input", "cached", "output")}
    cost = [r["_cost"] for r in rows if r["_cost"] is not None]
    return {
        "key": name if name is not None else "-",
        "calls": len(rows),
        "errors": sum(r.get("status") == "error" for r in rows),
        "cancelled": sum(r.get("status") == "cancelled" for r in rows),
        "truncated": sum(r.get("finish_reason") == "length" for r in rows),
        "retries": sum((_num(o.get("retries")) or 0) + (_num(o.get("json_retries")) or 0) for o in ops)
                   if ops else None,
        "latency_ms": {"p50": percentile(durations, .5), "p95": percentile(durations, .95)},
        "outcomes": dict(sorted(Counter(o.get("outcome") or "ok" for o in ops).items())) if ops else None,
        "tokens": tokens,
        "cache_ratio": _ratio(tokens["cached"], tokens["input"]),
        "cost_rub": _money(sum(cost)) if cost else None,
        "cost_share": _ratio(sum(cost), total_cost) if cost else None,
        "cost_unknown_calls": sum(r.get("status") == "success" and r["_cost"] is None for r in rows),
    }


def _usage_section(records, calls, *, group_by, requests, total_cost):
    """report["groups"]: вызовы и операции по ключу группировки (None — в конце, как «-»)."""
    key = _group_key(group_by, requests)
    groups: defaultdict[Any, dict[str, list[dict]]] = defaultdict(lambda: {"calls": [], "ops": []})
    for row in calls:
        groups[key(row, row["_op"])]["calls"].append(row)
    if group_by != "model":   # у события операции нет модели
        for row in records:
            if row.get("event") == "llm_operation_completed":
                groups[key(row, row.get("operation"))]["ops"].append(row)
    return [_usage_row(name, data["calls"], data["ops"], total_cost)
            for name, data in sorted(groups.items(), key=lambda item: (item[0] is None, str(item[0])))]


def _totals_section(calls, *, total_cost, start, to, warnings):
    """report["totals"]: стоимость, покрытие ценой, дрейф оценки, run rate, доля веб-поиска, ошибки."""
    success = [r for r in calls if r.get("status") == "success"]
    known = [r for r in success if r["_cost"] is not None]
    drift = [abs(r["cost_rub"] - r["cost_est_rub"]) / r["cost_rub"] for r in known
             if r["_source"] == "provider" and _num(r.get("cost_est_rub")) is not None
             and (_num(r.get("cost_rub")) or 0) > 0 and not r.get("cost_partial")
             and not r.get("web_search_requests")]   # таблица не знает цену поиска — не сравниваем
    days = (to - start).total_seconds() / 86400
    coverage = _ratio(len(known), len(success))
    web_cost = sum(r["_cost"] for r in known if r["_op"] in WEB_OPERATIONS)
    totals = {"cost_rub": _money(total_cost) if known or total_cost else None,
              "cost_lower_bound": len(success) > len(known),
              "cost_coverage": coverage,
              "cost_drift_p50": _pct4(drift, .5),
              "monthly_run_rate_rub": _money(total_cost * 30 / days) if known else None,
              "web_search_share": _ratio(web_cost, total_cost),
              "cancelled_calls": sum(r.get("status") == "cancelled" for r in calls),
              "error_calls": sum(r.get("status") == "error" for r in calls)}
    if coverage is not None and coverage < STRICT_COVERAGE:
        warnings.append(f"cost coverage {coverage:.1%} < {STRICT_COVERAGE:.0%}")
    return totals


def _stage_turns(stage, reqs, *, cost_by_request, stage_out, history):
    """(turns[stage], complexity[stage]) для ходов /chat одного этапа."""
    costs = [cost_by_request[r["request_id"]] for r in reqs if r["request_id"] in cost_by_request]
    moved = [r for r in reqs if r["request_id"] in stage_out]
    advanced = sum(stage in STAGES and stage_out[r["request_id"]] in STAGES
                   and STAGES.index(stage_out[r["request_id"]]) > STAGES.index(stage) for r in moved)
    llm = [r["llm_calls"] for r in reqs if _num(r.get("llm_calls")) is not None]
    tools = [r["tool_calls"] for r in reqs if _num(r.get("tool_calls")) is not None]
    tok = [(_num(r.get("input_tokens")) or 0) + (_num(r.get("output_tokens")) or 0) for r in reqs
           if _num(r.get("input_tokens")) is not None]
    turns = {"turns": len(reqs), "cost_p50": _pct4(costs, .5), "cost_p95": _pct4(costs, .95),
             "llm_calls_p50": percentile(llm, .5), "advance_rate": _ratio(advanced, len(moved))}
    buckets = defaultdict(list)
    for r in reqs:
        h = _num(history.get(r["request_id"]))
        if h is not None and _num(r.get("input_tokens")) is not None:
            buckets[_bucket(h)].append(r["input_tokens"])
    complexity = {"llm_calls_p50": percentile(llm, .5), "llm_calls_p95": percentile(llm, .95),
                  "tool_calls_p50": percentile(tools, .5), "tool_calls_p95": percentile(tools, .95),
                  "tokens_p95": percentile(tok, .95),
                  "input_tokens_by_history": {b: percentile(v, .5) for b, v in sorted(buckets.items())}}
    return turns, complexity


def _turns_section(records, requests, known):
    """C3 / X1–X4 / X6: (turns, complexity) — ходы /chat по этапам."""
    cost_by_request: defaultdict[str, float] = defaultdict(float)
    for r in known:
        if r.get("request_id"):
            cost_by_request[r["request_id"]] += r["_cost"]
    stage_out = {r["request_id"]: r.get("stage_out") for r in records
                 if r.get("event") == "postprocess_completed" and r.get("request_id")}
    history = {r["request_id"]: r.get("history_messages") for r in records
               if r.get("event") == "prompt_build_completed" and r.get("request_id")}
    by_stage = defaultdict(list)
    for req in requests.values():
        if (req.get("endpoint") or "/chat") == "/chat":
            by_stage[req.get("stage") or "-"].append(req)
    turns, complexity = {}, {}
    for stage, reqs in sorted(by_stage.items(), key=lambda item: STAGES.index(item[0]) if item[0] in STAGES else 99):
        turns[stage], complexity[stage] = _stage_turns(stage, reqs, cost_by_request=cost_by_request,
                                                       stage_out=stage_out, history=history)
    return turns, complexity


def _routes_section(records, known, totals):
    """C4 / X5 / P3: первые маршруты и пересборки по route_source; доля детерминированных — в totals."""
    routes: dict[str, dict[str, Any]] = {}
    planned = sorted((r for r in records if r.get("event") == "trip_planned" and r.get("first")),
                     key=lambda r: r["_ts"])
    for event in planned:
        spent = [r["_cost"] for r in known if r.get("trip_id") == event.get("trip_id") and r["_ts"] <= event["_ts"]]
        slot = routes.setdefault(event.get("route_source") or "-", {"first_plans": 0, "_cost": 0.0})
        slot["first_plans"] += 1
        slot["_cost"] += sum(spent)
    for event in records:   # P3 по путям: пересборки (trip_planned first=false)
        if event.get("event") == "trip_planned" and event.get("first") is False:
            slot = routes.setdefault(event.get("route_source") or "-", {"first_plans": 0, "_cost": 0.0})
            slot["rebuilds"] = slot.get("rebuilds", 0) + 1
    for slot in routes.values():
        cost = slot.pop("_cost")
        slot["cost_per_plan_rub"] = _money(cost / slot["first_plans"]) if slot["first_plans"] else None
        slot.setdefault("rebuilds", 0)
    if planned:
        deterministic = sum(slot["first_plans"] for name, slot in routes.items() if name != "llm")
        for slot in routes.values():
            slot["share"] = _ratio(slot["first_plans"], len(planned))
        totals["deterministic_route_share"] = _ratio(deterministic, len(planned))
    return routes


def build_report(records, *, start, to, group_by, prices, files, bad_lines):
    """JSON-отчёт (report_schema_version 1) по записям perf-логов окна [start, to).

    Собирается из секций: input (_inputs_section), groups (_usage_section), totals (_totals_section; доля
    детерминированных маршрутов добавляется в _routes_section), turns/complexity (_turns_section), routes,
    quality (_quality_section), funnel (_funnel_section). warnings копятся по ходу сборки.
    """
    inputs = _inputs_section(records, files, bad_lines)
    if not records:
        return _empty_report(start, to, group_by, inputs, ["no records"])
    warnings = []
    if inputs["newer_schema_records"]:
        warnings.append(f"{inputs['newer_schema_records']} records with schema_version > {llm_obs.SCHEMA_VERSION}")
    requests = {r["request_id"]: r for r in records
                if r.get("event") == "request_completed" and r.get("request_id")}
    calls = _cost_calls(records, prices, warnings)
    total_cost = sum(r["_cost"] for r in calls if r["_cost"] is not None)
    known = [r for r in calls if r.get("status") == "success" and r["_cost"] is not None]
    groups = _usage_section(records, calls, group_by=group_by, requests=requests, total_cost=total_cost)
    totals = _totals_section(calls, total_cost=total_cost, start=start, to=to, warnings=warnings)
    turns, complexity = _turns_section(records, requests, known)
    routes = _routes_section(records, known, totals)
    return {"report_schema_version": REPORT_SCHEMA_VERSION,
            "period": {"from": _iso(start), "to": _iso(to)}, "input": inputs, "group_by": group_by,
            "groups": groups, "totals": totals, "turns": turns, "complexity": complexity,
            "routes": routes, "quality": _quality_section(records), "funnel": _funnel_section(records, requests),
            "warnings": warnings}


def _events(records, name):
    return [r for r in records if r.get("event") == name]


def _quality_section(records):
    """Q1–Q4 (agent_postcheck), Q5/Q6 (trip_planned: checks, geo_coverage), Q8 (веб-места). Нет данных — null."""
    post = _events(records, "agent_postcheck")

    def share(predicate):
        return _ratio(sum(1 for r in post if predicate(r)), len(post))

    plans = [r for r in _events(records, "trip_planned") if isinstance(r.get("checks"), dict)]
    plan_checks = {}
    for check in PLAN_CHECKS:
        values = [r["checks"][check] for r in plans if isinstance(r["checks"].get(check), bool)]
        if values:
            plan_checks[check] = _ratio(sum(values), len(values))
    geo = [r["geo_coverage"] for r in plans if _num(r.get("geo_coverage")) is not None]
    web = _events(records, "chat_web_search_result")
    proposed = sum(_num(r.get("cards_proposed")) or 0 for r in web)
    verified = sum(_num(r.get("cards_verified")) or 0 for r in web)
    places = _events(records, "map_web_place_result")
    return {
        "postchecks": len(post),
        "stage_override": share(lambda r: r.get("stage_model") != r.get("stage_out")),
        "reply_trimmed": share(lambda r: r.get("reply_trimmed") is True),
        "buttons_dropped": share(lambda r: (_num(r.get("quick_replies_out")) or 0)
                                 < (_num(r.get("quick_replies_in")) or 0)),
        "unknown_ids": share(lambda r: (_num(r.get("unknown_ids")) or 0) > 0),
        "forced_plan": share(lambda r: r.get("forced_plan") is True),
        "plans_checked": len(plans),
        "plan_checks": plan_checks or None,
        "geo_coverage_p50": _pct4(geo, .5),
        "web_searches": len(web),
        "web_errors": sum(r.get("status") == "error" for r in web) if web else None,
        "web_verified": _ratio(verified, proposed),
        "web_verified_map": _ratio(sum(r.get("status") == "verified" for r in places), len(places)),
    }


# Статическое предупреждение: ручной перевод в planned (добавление места в черновик) события не пишет
FUNNEL_NOTE = ("поездки, переведённые в planned вручную (без сгенерированного маршрута), "
               "в воронке не учтены")


def _turns_to_plan(created, first_plan, requests):
    """P2: ходы /chat по поездке до первого маршрута включительно (ход, где маршрут собран, тоже считается:
    trip_planned пишется раньше request_completed того же запроса)."""
    chat_turns = defaultdict(list)
    for req in requests.values():
        if (req.get("endpoint") or "/chat") == "/chat" and req.get("trip_id") is not None:
            chat_turns[req["trip_id"]].append(req)
    turns = []
    for trip_id in created:
        plan = first_plan.get(trip_id)
        if plan is not None:
            turns.append(sum(1 for req in chat_turns.get(trip_id, [])
                             if req["_ts"] <= plan["_ts"] or req.get("request_id") == plan.get("request_id")))
    return turns


def _funnel_by_entry(created, first_plan):
    """P1 по точке входа: создано, дошло до маршрута, доля."""
    by_entry: dict[str, dict[str, Any]] = {}
    for trip_id, r in created.items():
        slot = by_entry.setdefault(r.get("entry") or "unknown", {"created": 0, "reached_plan": 0})
        slot["created"] += 1
        slot["reached_plan"] += trip_id in first_plan
    for slot in by_entry.values():
        slot["reach_rate"] = _ratio(slot["reached_plan"], slot["created"])
    return dict(sorted(by_entry.items()))


def _funnel_section(records, requests):
    """P1–P3. Когорта P1/P2 — поездки с trip_created в окне; P3 — по всем trip_planned окна."""
    created: dict[Any, dict] = {}
    for r in sorted(_events(records, "trip_created"), key=lambda r: r["_ts"]):
        if r.get("trip_id") is not None:
            created.setdefault(r["trip_id"], r)
    planned = sorted(_events(records, "trip_planned"), key=lambda r: r["_ts"])
    first_plan: dict[Any, dict] = {}
    for r in planned:
        if r.get("first") is True and r.get("trip_id") is not None:
            first_plan.setdefault(r["trip_id"], r)
    firsts = sum(r.get("first") is True for r in planned)
    rebuilds = sum(r.get("first") is False for r in planned)
    reached = sum(trip_id in first_plan for trip_id in created)
    return {
        "trips_created": len(created) if created else None,
        "reached_plan": reached if created else None,
        "reach_rate": _ratio(reached, len(created)),
        "by_entry": _funnel_by_entry(created, first_plan),
        "turns_to_plan_p50": percentile(_turns_to_plan(created, first_plan, requests), .5),
        "first_plans": firsts if planned else None,
        "rebuilds": rebuilds if planned else None,
        "rebuild_rate": _ratio(rebuilds, firsts),
        "note": FUNNEL_NOTE,
    }


def _pct4(values, p):
    """Процентиль стоимости: тот же выбор элемента, что percentile(), но с точностью до копейки."""
    values = sorted(values)
    return round(values[round((len(values)-1)*p)], 4) if values else None


def _bucket(history_messages):
    for limit, name in ((4, "0-4"), (10, "5-10"), (20, "11-20")):
        if history_messages <= limit:
            return name
    return "21+"


# ---------- Markdown ----------

def _fmt(value, suffix=""):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".") + suffix
    return f"{value}{suffix}"


def _pct(value):
    return "—" if value is None else f"{value * 100:.1f}%"


GROUP_TITLES = {"operation": "операциям", "stage": "этапам", "route_source": "путям маршрута",
                "model": "моделям", "endpoint": "эндпоинтам"}


def _warnings_line(warnings):
    """Предупреждения — одной строкой сразу под заголовком; пустой список — ничего (так же в eval_run)."""
    return [f"> **Предупреждения:** {'; '.join(warnings)}", ""] if warnings else []


def render_markdown(report):
    """Markdown-отчёт: шапка, сводка, стоимость, техника, сложность, качество, воронка, пути, легенда."""
    funnel = report.get("funnel") or {}
    by = GROUP_TITLES.get(report["group_by"], f"`{report['group_by']}`")
    out = ["# Отчёт LLM", "", *_warnings_line(report["warnings"])]
    out += _render_input(report)
    out += _render_summary(report["totals"], funnel)
    out += _render_cost(report, by)
    out += _render_technique(report["groups"], by)
    out += _render_complexity(report["complexity"])
    out += _render_quality(report.get("quality") or {})
    out += _render_funnel(funnel)
    out += _render_routes(report["routes"])
    out += _render_legend()
    return "\n".join(out) + "\n"


def _render_input(report):
    inp = report["input"]
    models = sorted({g["key"] for g in report["groups"]}) if report["group_by"] == "model" else None
    return _table(["параметр", "значение"], [
        ["период", f"{report['period']['from']} — {report['period']['to']}"],
        ["файлов / записей", f"{inp['files']} / {inp['records']} (битых строк: {inp['bad_lines']}, "
                             f"v1: {_pct(_ratio(inp['v1_records'], inp['records']))})"],
        ["git_sha", ", ".join(inp["git_shas"]) or "—"],
        *([["модели", ", ".join(models)]] if models else []),
        ["группировка", f"`{report['group_by']}`"]])


def _render_summary(totals, funnel):
    lower = "≥ " if totals.get("cost_lower_bound") else ""
    reached = funnel.get("reached_plan")
    out = ["", "## Сводка", ""]
    return out + _table(["показатель", "значение"], [
        ["итого, ₽", f"{lower}{_fmt(totals['cost_rub'])}"],
        ["месячный темп, ₽", f"{lower}{_fmt(totals['monthly_run_rate_rub'])}"],
        ["доля веб-поиска (C5)", _pct(totals.get("web_search_share"))],
        ["покрытие ценой (C6)", _pct(totals["cost_coverage"])],
        ["drift провайдер/таблица, p50", _pct(totals["cost_drift_p50"])],
        ["ошибки вызовов", totals.get("error_calls", 0)],
        ["отменённые вызовы (без оценки)", totals.get("cancelled_calls", 0)],
        ["детерминированные маршруты (X5)", _pct(totals.get("deterministic_route_share"))],
        ["дошли до маршрута (P1)", "—" if reached is None else
         f"{reached} из {funnel.get('trips_created')} ({_pct(funnel.get('reach_rate'))})"]])


def _render_cost(report, by):
    out = ["", f"## Стоимость по {by}", ""]
    if report["groups"]:
        out += _table(["группа", "₽", "доля", "токены вх/кэш/вых", "без цены"],
                      [[g["key"], _fmt(g["cost_rub"]), _pct(g["cost_share"]),
                        f"{g['tokens']['input']}/{g['tokens']['cached']}/{g['tokens']['output']}",
                        g["cost_unknown_calls"]] for g in report["groups"]])
    else:
        out.append("Нет вызовов LLM в окне.")
    if report["turns"]:
        out += ["", "### Стоимость хода `/chat` по этапам (C3)", ""]
        out += _table(["этап", "ходы", "₽ p50", "₽ p95", "вызовов p50", "продвижение"],
                      [[s, t["turns"], _fmt(t["cost_p50"]), _fmt(t["cost_p95"]), _fmt(t["llm_calls_p50"]),
                        _pct(t["advance_rate"])] for s, t in report["turns"].items()])
    return out


def _render_technique(groups, by):
    out = ["", f"## Техника по {by}", ""]
    if not groups:
        return out + ["Нет вызовов LLM в окне."]
    return out + _table(["группа", "вызовы", "ошибки", "отмены", "обрезка", "повторы", "p50, мс", "p95, мс",
                         "итоги операций", "кэш"],
                        [[g["key"], g["calls"], g["errors"], g["cancelled"], g["truncated"], _fmt(g["retries"]),
                          _fmt(g["latency_ms"]["p50"]), _fmt(g["latency_ms"]["p95"]),
                          ", ".join(f"{k}={v}" for k, v in (g["outcomes"] or {}).items()) or "—",
                          _pct(g["cache_ratio"])] for g in groups])


def _render_complexity(complexity):
    out = ["", "## Сложность по этапам", ""]
    if not complexity:
        return out + ["Нет ходов `/chat` в окне."]
    return out + _table(
        ["этап", "вызовов p50/p95", "инструментов p50/p95", "токенов p95", "вход по истории (медиана)"],
        [[s, f"{_fmt(c['llm_calls_p50'])}/{_fmt(c['llm_calls_p95'])}",
          f"{_fmt(c['tool_calls_p50'])}/{_fmt(c['tool_calls_p95'])}", _fmt(c["tokens_p95"]),
          ", ".join(f"{b}: {_fmt(v)}" for b, v in c["input_tokens_by_history"].items()) or "—"]
         for s, c in complexity.items()])


def _render_routes(routes):
    out = ["", "## Пути маршрута", ""]
    if not routes:
        return out + ["Нет событий `trip_planned` в окне."]
    return out + _table(["route_source", "первых маршрутов", "доля", "₽ за маршрут", "пересборок"],
                        [[s, r["first_plans"], _pct(r.get("share")), _fmt(r["cost_per_plan_rub"]),
                          r.get("rebuilds", 0)] for s, r in sorted(routes.items())])


# Легенда отчёта: префиксы метрик и служебные термины.
LEGEND = (
    ("T", "техника и скорость: p50/p95 латентность вызова, ошибки, отмены, обрезка ответа, повторы"),
    ("C", "деньги: стоимость по операциям и доля в расходах, покрытие ценой (C6), drift цены, месячный темп"),
    ("X", "сложность: вызовов модели и инструментов на ход, токены, доля детерминированных маршрутов (X5)"),
    ("Q", "качество: перехват этапа (Q1), лишние вопросы (Q2), кнопки (Q3), выдуманные id (Q4), "
          "структура плана (Q5), геопокрытие (Q6), подтверждённые веб-места (Q8)"),
    ("P", "воронка: создано поездок, доля дошедших до маршрута (P1), ходов до плана (P2), пересборки (P3)"),
    ("C3", "стоимость одного хода `/chat`: p50/p95 по операциям и этапам воронки"),
    ("C4", "стоимость первого маршрута в разрезе `route_source` (шаблон, OSM, LLM, правки)"),
    ("p50 / p95", "медиана и 95-й перцентиль: типичное и «худшее» значение, устойчиво к выбросам"),
    ("coverage", "доля вызовов, у которых известна цена; ниже 100% — суммы помечены «≥»"),
    ("drift", "расхождение фактической цены провайдера и оценки по таблице цен"),
)


def _render_legend():
    out = ["", "## Как читать метрики", ""]
    out += _table(["поле", "что значит"], [[code, meaning] for code, meaning in LEGEND])
    return out


QUALITY_HEADER = ["метрика", "значение", "что значит"]


def _render_quality(q):
    out = ["", "## Качество", ""]
    has_events = q.get("postchecks") or q.get("plans_checked") or q.get("web_searches")
    if not has_events and q.get("web_verified_map") is None:
        return out + _table(QUALITY_HEADER, [["—", "нет событий качества в окне",
                                              "`agent_postcheck`, `trip_planned` с проверками, веб-поиск"]])
    out += _table(QUALITY_HEADER, [
        ["ходов с постпроверкой", q.get("postchecks", 0), "ходов агента с `agent_postcheck` — база Q1–Q4"],
        ["Q1 перехват этапа", _pct(q.get("stage_override")), "сервер заменил этап, выбранный моделью"],
        ["Q2 лишние вопросы", _pct(q.get("reply_trimmed")), "ответ урезан сервером до одного вопроса"],
        ["Q3 отброшенные кнопки", _pct(q.get("buttons_dropped")), "сервер убрал часть кнопок быстрых ответов"],
        ["Q4 выдуманные id", _pct(q.get("unknown_ids")), "доля ходов с id отелей/билетов не из выдачи поиска"],
        ["принудительная досборка", _pct(q.get("forced_plan")), "план дособран отдельным вызовом `force_plan`"],
        ["Q5 планов с проверками", q.get("plans_checked", 0), "первых маршрутов и пересборок с флагами V1–V6 (ниже)"],
        ["Q6 геопокрытие, p50", _pct(q.get("geo_coverage_p50")), "медиана доли мест плана с координатами"],
        ["Q8 веб-места, чат", f"{_pct(q.get('web_verified'))} (поисков: {q.get('web_searches', 0)}, "
                              f"ошибок: {_fmt(q.get('web_errors'))})",
         "доля предложенных карточек мест, прошедших проверку"],
        ["Q8 веб-места, карта", _pct(q.get("web_verified_map")), "доля мест карты со статусом verified"]])
    checks = q.get("plan_checks") or {}
    out += ["", "### Структура плана (Q5): V1–V6", ""]
    out += _table(["валидатор", "pass", "что проверяет"],
                  [[v, _pct(checks.get(v)), llm_obs.VALIDATOR_DOCS[v]] for v in PLAN_CHECKS])
    return out


def _render_funnel(f):
    out = ["", "## Воронка", ""]
    if f.get("trips_created") is None and f.get("first_plans") is None:
        return out + ["Нет событий `trip_created`/`trip_planned` в окне."]
    out += _table(["создано", "дошли до маршрута (P1)", "доля", "ходов до плана p50 (P2)", "первых маршрутов",
                   "пересборок", "доля пересборок (P3)"],
                  [[_fmt(f.get("trips_created")), _fmt(f.get("reached_plan")), _pct(f.get("reach_rate")),
                    _fmt(f.get("turns_to_plan_p50")), _fmt(f.get("first_plans")), _fmt(f.get("rebuilds")),
                    _pct(f.get("rebuild_rate"))]])
    if f.get("by_entry"):
        out += ["", "### По точке входа", "",
                *_table(["вход", "создано", "дошли до маршрута", "доля"],
                        [[k, v["created"], v["reached_plan"], _pct(v["reach_rate"])]
                         for k, v in f["by_entry"].items()])]
    if f.get("note"):
        out += ["", f"_Внимание: {f['note']}._"]
    return out


# ---------- CLI ----------

def default_log_dir() -> str:
    """PERF_LOG_DIR, иначе ./logs от текущего каталога (в контейнере WORKDIR /app → /app/logs, как app/perf.py)."""
    return os.environ.get("PERF_LOG_DIR") or str(Path.cwd() / "logs")


def main(argv=None, *, now=None, stdout=None):
    stdout = stdout or sys.stdout
    parser = _Parser(description="Отчёт по вызовам LLM из JSONL perf-логов")
    parser.add_argument("--log-dir", default=default_log_dir())
    parser.add_argument("--since", default="7d")
    parser.add_argument("--until")
    parser.add_argument("--group-by", default="operation", choices=GROUP_BY)
    parser.add_argument("--format", default="md", choices=("md", "json"))
    parser.add_argument("--prices")
    parser.add_argument("--strict", action="store_true")
    try:
        args = parser.parse_args(argv)
        start, to = window(args.since, args.until, now or datetime.now(UTC))
        log_dir = Path(args.log_dir)
        if not log_dir.is_dir():
            raise ArgumentError(f"log dir not readable: {log_dir}")
        records, files, bad = read_records(log_dir, start, to)
    except (ArgumentError, OSError) as exc:
        print(f"llm_report: {exc}", file=sys.stderr)
        return EXIT_ARGS
    prices = llm_obs.load_prices(Path(args.prices) if args.prices else log_dir / "llm_prices.json")
    report = build_report(records, start=start, to=to, group_by=args.group_by, prices=prices,
                          files=files, bad_lines=bad)
    if args.format == "json":
        stdout.write(json.dumps(report, ensure_ascii=False, indent=1, default=str) + "\n")
    else:
        stdout.write(render_markdown(report))
    if not records:
        return EXIT_EMPTY
    coverage = report["totals"]["cost_coverage"]
    low_coverage = coverage is not None and coverage < STRICT_COVERAGE
    if args.strict and (report["input"]["newer_schema_records"] or low_coverage):
        return EXIT_STRICT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
