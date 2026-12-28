"""Реестр метрик golden-прогона (docs/design/llm-metrics-design.md §6.3).

Добавить метрику = одна запись в `METRICS`: значение попадает в `report["metrics"]` (под `key`),
в `report["metric_values"]` (под `id`), в `report["metric_docs"]`, в таблицы md/html и — при
`compare_as` — в сравнение с baseline. Рендереры и раннер не правятся.

Чистый модуль без IO: события и результаты сценариев передаются в `build_context()`.
"""
from __future__ import annotations

import random
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.eval import checks

BOOTSTRAP_SAMPLES = 2000
SECTIONS = {"summary": "Сводка", "quality": "Судья и кэш", "cost": "Стоимость и вызовы",
            "funnel": "Объём прогона", "integration": "БД, события и заглушки LLM",
            "product": "Воронка и геопокрытие", "routes": "Метрики путей маршрута", "web": "Метрики веб-поиска",
            "bookings": "Метрики бронирования", "regressions": "Регрессии из инцидентов",
            "course": "Курс: план поездки", "comparison": "Сравнение A/B"}
# Группы реестра: golden — eval_run (report eval_run/2), integration — eval_integration (eval_integration/1),
# all — в обоих отчётах (регрессии из инцидентов), comparison — eval_compare (eval_compare/1): считаются по
# паре отчётов A/B (ctx.extra["comparison"]), в report["metrics"] прогонов не попадают
GROUPS = ("golden", "integration", "all", "comparison")
# События продукта (Ф2), которые считает интеграционный прогон
PRODUCT_EVENTS = ("trip_created", "trip_planned", "agent_postcheck", "chat_web_search_result")
UNITS = ("ratio", "rub", "ms", "count", "score", "share", "pct")
DIRECTIONS = ("higher", "lower", "neutral")


# ---------- статистика ----------

def bootstrap_ci(values: Iterable[float], *, samples: int = BOOTSTRAP_SAMPLES, seed: int = 0) -> list[float] | None:
    """95% перцентильный бутстреп-интервал среднего: [низ, верх], округлено до 4 знаков.

    Пустой набор — None, одно значение — [v, v]. Детерминирован при одном `seed`.

    >>> bootstrap_ci([4.2])
    [4.2, 4.2]
    """
    data = [float(v) for v in values]
    if not data:
        return None
    if len(data) == 1:
        return [round(data[0], 4)] * 2
    rnd = random.Random(seed)
    n = len(data)
    means = sorted(sum(rnd.choice(data) for _ in range(n)) / n for _ in range(samples))
    return [round(means[int(0.025 * samples)], 4), round(means[int(0.975 * samples) - 1], 4)]


def mean(values: Iterable[float]) -> float | None:
    """Среднее, округлённое до 4 знаков; пустой набор — None."""
    data = list(values)
    return round(sum(data) / len(data), 4) if data else None


def ci_verdict(cur_ci: Sequence[float] | None, base_ci: Sequence[float] | None, *,
               higher_is_better: bool = True) -> str:
    """Сравнение по интервалам: значимо, только если 95% CI не пересекаются.

    Возвращает "better" | "worse" | "no significant change" | "n/a" (нет одного из интервалов).
    """
    if not cur_ci or not base_ci:
        return "n/a"
    if cur_ci[0] > base_ci[1]:
        return "better" if higher_is_better else "worse"
    if cur_ci[1] < base_ci[0]:
        return "worse" if higher_is_better else "better"
    return "no significant change"


def delta(cur: Any, base: Any) -> float | None:
    """cur − base (4 знака), если оба числа; иначе None."""
    return round(cur - base, 4) if isinstance(cur, (int, float)) and isinstance(base, (int, float)) else None


# ---------- события ----------

def llm_calls(events: Iterable[dict], request_id: str | None = None) -> list[dict]:
    """События llm_call_completed (все или одного request_id)."""
    return [e for e in events if e.get("event") == "llm_call_completed"
            and (request_id is None or e.get("request_id") == request_id)]


def cost_of(calls: Iterable[Mapping]) -> tuple[float, int]:
    """(сумма cost_rub, число вызовов без стоимости) — неизвестная стоимость не считается нулём."""
    calls = list(calls)
    known = [e["cost_rub"] for e in calls if isinstance(e.get("cost_rub"), (int, float))]
    return round(sum(known), 6), len(calls) - len(known)


# ---------- контекст ----------

@dataclass(frozen=True, slots=True)
class Context:
    """Всё, из чего считаются метрики: уже собранные данные прогона, без IO."""
    results: list[dict]                      # результаты run_one (по запуску сценария)
    by_id: dict[str, list[dict]]             # id сценария → его запуски (повторы)
    scenarios: dict[str, dict]               # id → сводка сценария (pass_rate, judge, cost_rub, …)
    requested: list[dict]                    # запуски, которые судья должен был оценить
    calls: list[dict]                        # все llm_call_completed прогона
    judge_calls: list[dict]                  # из них — вызовы судьи
    total_cost: float
    judge_cost: float
    candidate_cost: float                    # в replay — перенесена из исходного прогона
    unknown_cost_calls: int
    replay: bool = False
    extra: dict = field(default_factory=dict)   # для метрик, которым нужно что-то сверх этого


def scenario_summaries(by_id: Mapping[str, list[dict]]) -> dict[str, dict]:
    """report["scenarios"]: id → pass_rate, judge, cost_rub, calls, errors, failed — средние по повторам."""
    out = {}
    for sid, rs in by_id.items():
        totals = [r["judge"]["total"] for r in rs if r["judge"]]
        out[sid] = {"operation": rs[0]["operation"], "pass_rate": round(sum(r["pass"] for r in rs) / len(rs), 4),
                    "judge": mean(totals), "cost_rub": mean(r["cost_rub"] for r in rs),
                    "calls": mean(r["calls"] for r in rs), "errors": sum(r["outcome"] == "error" for r in rs),
                    "failed": sorted({f for r in rs for f in r["failed"]})}
    return out


def build_context(results: list[dict], events: list[dict], *, replay: bool = False) -> Context:
    """Context для метрик из результатов `Runner.run_one` и событий прогона (agent_*.jsonl).

    replay=True — кандидат не вызывался, его стоимость берётся из сохранённых сценариев.
    """
    by_id: dict[str, list[dict]] = {}
    for r in results:
        by_id.setdefault(r["id"], []).append(r)
    scenarios = scenario_summaries(by_id)
    calls = llm_calls(events)
    total_cost, unknown = cost_of(calls)
    judge_calls = [e for e in calls if str(e.get("request_id") or "").endswith(":judge")]
    judge_cost, _ = cost_of(judge_calls)
    if replay:
        # кандидат не вызывался: стоимость сценариев — из исходного прогона, иначе G3 противоречил бы
        # «стоимости сценария»
        candidate = round(sum(float(sc["cost_rub"] or 0) for sc in scenarios.values()), 6)
    else:
        candidate = round(total_cost - judge_cost, 6)
    return Context(results=list(results), by_id=by_id, scenarios=scenarios,
                   requested=[r for r in results if r["judge_requested"]], calls=calls, judge_calls=judge_calls,
                   total_cost=total_cost, judge_cost=judge_cost, candidate_cost=candidate,
                   unknown_cost_calls=unknown, replay=replay)


def by_operation(ctx: Context) -> dict[str, dict]:
    """report["by_operation"]: операция → scenarios, pass_rate, judge_mean (по сводкам сценариев)."""
    ops: dict[str, dict] = {}
    for sc in ctx.scenarios.values():
        slot = ops.setdefault(sc["operation"], {"scenarios": 0, "pass": 0.0, "judge": []})
        slot["scenarios"] += 1
        slot["pass"] += sc["pass_rate"]
        if sc["judge"] is not None:
            slot["judge"].append(sc["judge"])
    return {op: {"scenarios": v["scenarios"], "pass_rate": round(v["pass"] / v["scenarios"], 4),
                 "judge_mean": mean(v["judge"])} for op, v in sorted(ops.items())}


# ---------- реестр ----------

@dataclass(frozen=True, slots=True, kw_only=True)
class Metric:
    """Метрика реестра: как считается, как называется в отчёте и как сравнивается с baseline.

    Значение — `compute(ctx)` или среднее `samples(ctx)`; `ci=True` добавляет бутстреп-CI по samples.

    Пример (новая метрика — одна запись в `METRICS`)::

        Metric(id="latency_mean", title="латентность сценария, мс", section="cost", unit="ms",
               direction="lower", compute=lambda c: mean(r["latency_ms"] for r in c.results),
               short="среднее время ответа кандидата")
    """
    id: str                  # ключ в metric_values: "G1", "cost_per_scenario", …
    title: str               # подпись в таблицах: "G1 pass rate"
    short: str               # одна фраза «что значит» для таблицы
    section: str             # summary | quality | cost | funnel
    unit: str = "ratio"      # ratio | rub | ms | count | score — определяет формат в md/html
    direction: str = "higher"   # higher | lower | neutral — что лучше (для вердикта сравнения)
    ci: bool = False         # бутстреп-CI по samples (нужен samples)
    compute: Callable[[Context], float | int | dict[str, float] | None] | None = None   # по умолчанию — mean(samples);
    # словарь {значение: доля} — только для unit="share"
    samples: Callable[[Context], list[float]] | None = None          # по значению на сценарий
    key: str | None = None   # имя в report["metrics"] (совместимость eval_run/1); по умолчанию id
    ci_key: str | None = None   # имя CI в report["metrics"]
    compare_as: str | None = None   # имя в report["comparison"] (сравнение с baseline)
    definition: str = ""     # длинное определение: если задано — строка в легенде «Как читать метрики»
    group: str = "golden"    # golden (eval_run) | integration (eval_integration) | all: в чей отчёт попадает
    legacy: bool = True      # попадает в report["metrics"] (старые ключи eval_run/1: baseline, llm_alerts)

    @property
    def metrics_key(self) -> str:
        """Имя в report["metrics"] (старый ключ eval_run/1, если задан `key`)."""
        return self.key or self.id

    def value(self, ctx: Context) -> Any:
        """Значение метрики по контексту прогона (None — нет данных)."""
        if self.compute is not None:
            return self.compute(ctx)
        return mean(self.samples(ctx)) if self.samples is not None else None


def _xfail(r: Mapping) -> bool:
    """Известное падение: сценарий помечен known_failure и не прошёл (app/eval/regressions.py)."""
    return bool(r.get("known_failure")) and not r.get("pass")


def _scenario_pass(ctx: Context) -> list[float]:
    """pass rate по сценариям; известные падения (known_failure) не считаются — они в regressions_*."""
    out = []
    for rs in ctx.by_id.values():
        counted = [r for r in rs if not _xfail(r)]
        if counted:
            out.append(sum(r["pass"] for r in counted) / len(counted))
    return out


def _scenario_judge(ctx: Context) -> list[float]:
    out: list[float] = []
    for rs in ctx.by_id.values():
        totals = [r["judge"]["total"] for r in rs if r["judge"]]
        if totals:
            out.append(sum(totals) / len(totals))
    return out


def median(values: Iterable[float]) -> float | None:
    """Медиана (p50), 4 знака; пустой набор — None.

    >>> median([0.2, 1.0, 0.5])
    0.5
    """
    data = sorted(float(v) for v in values)
    if not data:
        return None
    mid = len(data) // 2
    return round(data[mid] if len(data) % 2 else (data[mid - 1] + data[mid]) / 2, 4)


def _events(ctx: Context) -> list[dict]:
    return list(ctx.extra.get("events") or [])


def _geo_coverages(ctx: Context) -> list[float]:
    """geo_coverage из trip_planned (только числа: план без мест на карте — None — не учитывается)."""
    return [float(e["geo_coverage"]) for e in _events(ctx) if e.get("event") == "trip_planned"
            and isinstance(e.get("geo_coverage"), (int, float)) and not isinstance(e.get("geo_coverage"), bool)]


def funnel_reach_rate(events: Iterable[Mapping]) -> float | None:
    """P1 по правилам scripts/llm_report.py: поездки с trip_created, у которых есть trip_planned first=true,
    делённые на число созданных. Нет trip_created — None."""
    events = list(events)
    created = {e["trip_id"] for e in events if e.get("event") == "trip_created" and e.get("trip_id") is not None}
    first = {e["trip_id"] for e in events if e.get("event") == "trip_planned" and e.get("first") is True
             and e.get("trip_id") is not None}
    return round(len(created & first) / len(created), 4) if created else None


def _sum_result(key: str) -> Callable[[Context], int]:
    return lambda c: sum(int(r.get(key) or 0) for r in c.results)


# ---------- пути маршрута (интеграционный набор routes) ----------

def _routed(ctx: Context) -> list[dict]:
    """Результаты сценариев, в которых шаг собрал или поправил маршрут (есть route_source)."""
    return [r for r in ctx.results if r.get("route_source")]


def route_source_share(ctx: Context) -> dict[str, float] | None:
    """Доля сценариев по итоговому route_source: {"osm": 0.25, "template": 0.5, …}; нет маршрутов — None."""
    routed = _routed(ctx)
    if not routed:
        return None
    counts: dict[str, int] = {}
    for r in routed:
        counts[r["route_source"]] = counts.get(r["route_source"], 0) + 1
    return {src: round(n / len(routed), 4) for src, n in sorted(counts.items())}


def _route_pass_rate(ctx: Context) -> float | None:
    checks = sum(int(r.get("route_checks") or 0) for r in ctx.results)
    return round(sum(int(r.get("route_ok") or 0) for r in ctx.results) / checks, 4) if checks else None


def _deterministic_share(ctx: Context) -> float | None:
    routed = _routed(ctx)
    return round(sum(1 for r in routed if r.get("deterministic")) / len(routed), 4) if routed else None


def _planned(ctx: Context) -> list[dict]:
    return [e for e in _events(ctx) if e.get("event") == "trip_planned"]


def _items_per_day(ctx: Context) -> list[float]:
    return [e["items"] / e["days"] for e in _planned(ctx)
            if isinstance(e.get("items"), int) and isinstance(e.get("days"), int) and e["days"] > 0]


def _v5_pass_rate(ctx: Context) -> float | None:
    flags = [f for e in _planned(ctx) if isinstance(f := (e.get("checks") or {}).get("V5"), bool)]
    return round(sum(flags) / len(flags), 4) if flags else None


# ---------- веб-поиск (интеграционный набор web) ----------

def _web(ctx: Context) -> list[dict]:
    """Результаты сценариев набора web (у них есть web_requests: polza отвечала фикстурами)."""
    return [r for r in ctx.results if "web_requests" in r]


def _web_sum(key: str, *, money: bool = False) -> Callable[[Context], float | int | None]:
    def compute(ctx: Context) -> float | int | None:
        web = _web(ctx)
        if not web:
            return None
        return round(sum(float(r.get(key) or 0) for r in web), 6) if money else sum(int(r.get(key) or 0) for r in web)
    return compute


def _web_ratio(key: str) -> Callable[[Context], float | None]:
    def compute(ctx: Context) -> float | None:
        web = _web(ctx)
        total = sum(int(r["web_requests"]) for r in web)
        return round(sum(int(r.get(key) or 0) for r in web) / total, 4) if total else None
    return compute


def _web_status(status: str) -> Callable[[Context], int | None]:
    def compute(ctx: Context) -> int | None:
        web = _web(ctx)
        return sum(int((r.get("web_statuses") or {}).get(status) or 0) for r in web) if web else None
    return compute


# ---------- бронирование (интеграционный набор bookings) ----------

def _bookings(ctx: Context) -> list[dict]:
    """Результаты сценариев набора bookings (у них есть mcp_requests: MCP Туту отвечал фикстурами)."""
    return [r for r in ctx.results if "mcp_requests" in r]


def _booking_sum(key: str) -> Callable[[Context], int | None]:
    def compute(ctx: Context) -> int | None:
        rows = _bookings(ctx)
        return sum(int(r.get(key) or 0) for r in rows) if rows else None
    return compute


def _regressions(ctx: Context) -> Mapping[str, Any]:
    """report["regressions"] прогона (app.eval.regressions.block), переданный в ctx.extra; нет — {}."""
    return ctx.extra.get("regressions") or {}


def _booking_ready_rate(ctx: Context) -> float | None:
    from app.eval.bookings import ready_rate
    sections: dict[str, int] = {}
    for r in _bookings(ctx):
        for status, n in (r.get("booking_sections") or {}).items():
            sections[status] = sections.get(status, 0) + int(n)
    return ready_rate(sections)


# ---------- курс: план поездки (набор course; V10 must_include, V11 arrival_departure) ----------

def _course(ctx: Context) -> list[dict]:
    """Результаты сценариев курса (в результате есть свод course: метка, must_include, arrival_departure)."""
    return [r for r in ctx.results if isinstance(r.get("course"), Mapping)]


def _course_must_rows(ctx: Context) -> list[Mapping[str, Any]]:
    """must_include-своды сценариев курса (required/included/excused/missing)."""
    return [m for r in _course(ctx) if isinstance(m := r["course"].get("must_include"), Mapping)]


def _course_must_rate(ctx: Context) -> float | None:
    """Доля удовлетворённых обязательных мест: (included + excused) / required.

    Included — в плане; excused — явный отказ V10 («уберите часть мест / добавьте дни»).
    Явный отказ — правильное поведение, а не потеря, поэтому входит в числитель; missing — нет.
    """
    rows = _course_must_rows(ctx)
    required = sum(int(m.get("required") or 0) for m in rows)
    included = sum(int(m.get("included") or 0) for m in rows)
    excused = sum(int(m.get("excused") or 0) for m in rows)
    return round((included + excused) / required, 4) if required else None


def _course_must_count(key: str) -> Callable[[Context], int | None]:
    """Счётчик must_include по ключу (included/excused/missing); нет данных курса — None."""
    def compute(ctx: Context) -> int | None:
        rows = _course_must_rows(ctx)
        return sum(int(m.get(key) or 0) for m in rows) if rows else None
    return compute


_course_must_included = _course_must_count("included")
_course_must_excused = _course_must_count("excused")
_course_must_missing = _course_must_count("missing")


def _course_arrival_violations(ctx: Context) -> int | None:
    """Суммарное число нарушений окон V11 по сценариям курса (нет оценок — None)."""
    rows = [r["course"].get("arrival_departure") for r in _course(ctx)]
    rows = [a for a in rows if isinstance(a, Mapping)]
    return sum(int(a.get("violations") or 0) for a in rows) if rows else None


def _course_scenarios(ctx: Context) -> int:
    """Число сценариев с меткой course: true."""
    return sum(1 for r in _course(ctx) if r["course"].get("label") is True)


def _route_judge_totals(ctx: Context) -> list[float]:
    """Баллы судьи маршрута по сценариям курса (route_judge.total); нет вердиктов — пусто."""
    totals: list[float] = []
    for result in ctx.results:
        row = result.get("route_judge")
        total = row.get("total") if isinstance(row, Mapping) else None
        if isinstance(total, int | float) and not isinstance(total, bool):
            totals.append(float(total))
    return totals


def _route_judge_mean(ctx: Context) -> float | None:
    """Среднее G2_route по оценённым сценариям курса (None — судья маршрута не запускался)."""
    return mean(_route_judge_totals(ctx))


# ---------- сравнение A/B (scripts/eval_compare.py, app/eval/compare.py) ----------

def _ab(ctx: Context) -> Mapping[str, Any]:
    """Данные сравнения, переданные в ctx.extra["comparison"]: rows (общие сценарии), a, b (отчёты)."""
    return ctx.extra.get("comparison") or {}


def _ab_rows(ctx: Context) -> list[dict]:
    return list(_ab(ctx).get("rows") or [])


def _ab_share(pred: Callable[[Mapping[str, Any]], bool]) -> Callable[[Context], float | None]:
    def compute(ctx: Context) -> float | None:
        rows = [r for r in _ab_rows(ctx) if r.get("a_pass") is not None and r.get("b_pass") is not None]
        return round(sum(1 for r in rows if pred(r)) / len(rows), 4) if rows else None
    return compute


def _pass_diffs(ctx: Context) -> list[float]:
    return [float(r["b_pass"]) - float(r["a_pass"]) for r in _ab_rows(ctx)
            if r.get("a_pass") is not None and r.get("b_pass") is not None]


def _judge_diffs(ctx: Context) -> list[float]:
    return [float(r["b_judge"]) - float(r["a_judge"]) for r in _ab_rows(ctx)
            if r.get("a_judge") is not None and r.get("b_judge") is not None]


def _cost_delta_pct(ctx: Context) -> float | None:
    rows = [r for r in _ab_rows(ctx) if r.get("a_cost") is not None and r.get("b_cost") is not None]
    a = sum(float(r["a_cost"]) for r in rows)
    b = sum(float(r["b_cost"]) for r in rows)
    return round((b - a) / a * 100, 1) if rows and a else None


def _side_regressions(ctx: Context, side: str) -> Mapping[str, Any]:
    return (_ab(ctx).get(side) or {}).get("regressions") or {}


def _regressions_delta(ctx: Context) -> float | None:
    return delta(_side_regressions(ctx, "b").get("pass_rate"), _side_regressions(ctx, "a").get("pass_rate"))


def _known_failures_delta(ctx: Context) -> int | None:
    a, b = _side_regressions(ctx, "a"), _side_regressions(ctx, "b")
    if not a or not b:
        return None
    return len(b.get("known_failures") or []) - len(a.get("known_failures") or [])


def stability(report: Mapping[str, Any]) -> float | None:
    """Доля сценариев с одинаковым pass во всех повторах (pass_rate 0 или 1); repeats ≤ 1 — None."""
    scenarios = report.get("scenarios") or {}
    if int(report.get("repeats") or 1) <= 1 or not scenarios:
        return None
    stable = sum(1 for sc in scenarios.values() if sc.get("pass_rate") in (0, 0.0, 1, 1.0))
    return round(stable / len(scenarios), 4)


def _stability(side: str) -> Callable[[Context], float | None]:
    return lambda c: stability(_ab(c).get(side) or {})


METRICS: tuple[Metric, ...] = (
    Metric(id="G1", title="G1 pass rate", section="summary", ci=True, samples=_scenario_pass,
           key="G1_pass_rate", ci_key="G1_pass_ci95", compare_as="G1_pass_rate",
           short="доля сценариев, прошедших все expect",
           definition="Доля сценариев, в которых выполнены все поля expect: структура плана и ответа, этап, "
                      "интент, лимиты вызовов и стоимости. 1.0 — весь набор прошёл."),
    Metric(id="G2", title="G2 балл судьи (1–5)", section="summary", unit="score", ci=True, samples=_scenario_judge,
           key="G2_judge_mean", ci_key="G2_judge_ci95", compare_as="G2_judge",
           short="средняя оценка LLM-судьи",
           definition="Средневзвешенная оценка LLM-судьи по рубрике j1: relevance 0.3, grounded 0.4, rules 0.2, "
                      "language 0.1; шкала 1–5. Не оценённый вердикт — не ноль, а пропуск."),
    Metric(id="G2_judged", title="судья оценил", section="quality", unit="count", direction="neutral",
           compute=lambda c: sum(1 for r in c.requested if r["judge"]),
           short="сценарии с артефактом (ответ или план), получившие вердикт"),
    Metric(id="G2_judge_failed", title="судья не оценил", section="quality", unit="count", direction="lower",
           compute=lambda c: sum(1 for r in c.requested if not r["judge"]),
           short="вердикт не получен (сеть, парсинг); G2 не понижает, baseline не пишется"),
    Metric(id="G3", title="G3 стоимость прогона, ₽", section="summary", unit="rub", direction="lower",
           compute=lambda c: round(c.candidate_cost + c.judge_cost, 4), key="G3_cost_rub_total",
           short="кандидат + судья, по usage.cost_rub",
           definition="Полная цена прогона в рублях по usage.cost_rub провайдера: вызовы кандидата + вердикты "
                      "судьи. В replay стоимость кандидата перенесена из исходного прогона."),
    Metric(id="cost_candidate", title="стоимость кандидата, ₽", section="cost", unit="rub", direction="lower",
           compute=lambda c: round(c.candidate_cost, 4), key="cost_rub_candidate",
           short="вызовы проверяемой модели (в replay — из исходного прогона)"),
    Metric(id="cost_judge", title="стоимость судьи, ₽", section="cost", unit="rub", direction="lower",
           compute=lambda c: round(c.judge_cost, 4), key="cost_rub_judge",
           short="новые (не из кэша) вердикты судьи"),
    Metric(id="cost_per_scenario", title="стоимость сценария, ₽", section="summary", unit="rub", direction="lower",
           compute=lambda c: mean(sc["cost_rub"] for sc in c.scenarios.values()), key="cost_rub_per_scenario",
           short="средняя по сценариям, без судьи"),
    Metric(id="calls", title="вызовов LLM", section="cost", unit="count", direction="lower",
           compute=lambda c: len(c.calls), key="llm_calls",
           short="все вызовы прогона, включая судью; больше max_calls в сценарии — провал (calls=N)",
           definition="Число вызовов модели. В expect сценария задан max_calls; превышение — провал (обычно "
                      "лишние повторные поиски), в report.json это видно как «calls=N»."),
    Metric(id="calls_judge", title="из них судья", section="cost", unit="count", direction="lower",
           compute=lambda c: len(c.judge_calls), key="llm_calls_judge",
           short="платные вызовы судьи (промахи кэша)"),
    Metric(id="judge_cache_hits", title="судья: из кэша", section="quality", unit="count", direction="neutral",
           compute=lambda c: sum(1 for r in c.requested if r["judge"] and r["judge"]["cached"]),
           short="вердикты из sqlite-кэша — бесплатно",
           definition="Вердикты кэшируются в sqlite по ключу (рубрика, модель судьи, артефакт, контекст). "
                      "Из кэша — повторно не платили; новые — платные вызовы судьи."),
    Metric(id="judge_cache_misses", title="судья: новых", section="quality", unit="count", direction="neutral",
           compute=lambda c: sum(1 for r in c.requested if r["judge"] and not r["judge"]["cached"]),
           short="новые платные вердикты"),
    Metric(id="errors", title="ошибки кандидата", section="summary", unit="count", direction="lower",
           compute=lambda c: sum(r["outcome"] == "error" for r in c.results), compare_as="errors",
           short="запуски, где вызов кандидата упал исключением"),
    Metric(id="scenarios", title="сценариев", section="funnel", unit="count", direction="neutral",
           compute=lambda c: len(c.by_id), short="уникальных сценариев в прогоне"),
    Metric(id="runs", title="запусков", section="funnel", unit="count", direction="neutral",
           compute=lambda c: len(c.results), short="сценарии × повторы"),
    # ---- интеграционный прогон /chat на Postgres (scripts/eval_integration.py, app/eval/integration.py) ----
    Metric(id="integration_pass_rate", title="pass rate интеграции", section="summary", ci=True,
           samples=_scenario_pass, group="integration", short="доля HTTP-сценариев, прошедших все expect",
           definition="Доля интеграционных сценариев, в которых все шаги вернули ожидаемый HTTP-статус и тело, "
                      "состояние БД совпало с expect.db, ожидаемые события записаны, флаги V1–V6 в trip_planned "
                      "истинны, а все канонические ответы LLM израсходованы ровно по меткам."),
    Metric(id="integration_scenarios", title="сценариев", section="summary", unit="count", direction="neutral",
           group="integration", compute=lambda c: len(c.by_id), short="уникальных сценариев в прогоне"),
    Metric(id="integration_cost_rub", title="стоимость прогона, ₽", section="summary", unit="rub",
           direction="lower", group="integration", compute=lambda c: round(c.total_cost, 4),
           short="по cost_rub событий llm_call_completed; заглушки LLM их не пишут, веб-поиск на фикстурах polza "
                 "учтён отдельно (web_cost_rub) — ожидается 0"),
    Metric(id="llm_calls_real", title="реальных вызовов LLM", section="summary", unit="count", direction="lower",
           group="integration", compute=lambda c: len(c.calls),
           short="события llm_call_completed (транспорт к провайдеру), кроме веб-поиска, обслуженного фикстурой "
                 "polza; ожидается 0"),
    Metric(id="llm_canned_used", title="канонических ответов LLM", section="integration", unit="count",
           direction="neutral", group="integration", compute=_sum_result("llm_canned"),
           short="ответов заглушки, выданных по label/operation",
           definition="Заглушка LLM подменяет app.llm.complete_json и app.llm_transport.post_chat во всех "
                      "модулях app.*: ответ берётся из steps[].llm сценария по label (или operation). Вызов без "
                      "ответа и неизрасходованный ответ — провал сценария."),
    Metric(id="network_blocked", title="заблокированных запросов в сеть", section="integration", unit="count",
           direction="lower", group="integration", compute=_sum_result("network_blocked"),
           short="попытки httpx выйти в сеть (Туту, OSM, геокодинг); ожидается 0"),
    Metric(id="network_fixture_served", title="ответов фикстур вместо сети", section="integration", unit="count",
           direction="neutral", group="integration",
           compute=lambda c: sum(sum((r.get("network_served") or {}).values()) for r in c.results),
           short="запросы к Nominatim, Overpass, Википедии (routes, web) и polza с плагином web (web), "
                 "на которые ответили фикстуры"),
    Metric(id="db_items_persisted", title="пунктов маршрута в БД", section="integration", unit="count",
           direction="neutral", group="integration", compute=_sum_result("db_items"),
           short="trip_items пользователя сценария в конце сценария, сумма по сценариям",
           definition="Сколько строк trip_items сохранено в Postgres к концу сценария (сумма по сценариям): "
                      "проверяет путь /chat → apply_plan → commit, а не ответ модели."),
    Metric(id="events_emitted_total", title="событий продукта", section="integration", unit="count",
           direction="neutral", group="integration",
           compute=lambda c: sum(1 for e in _events(c) if e.get("event") in PRODUCT_EVENTS),
           short="trip_created, trip_planned, agent_postcheck, chat_web_search_result в JSONL прогона"),
    Metric(id="geo_coverage_p50", title="геопокрытие плана, p50", section="product", group="integration",
           compute=lambda c: median(_geo_coverages(c)),
           short="медиана geo_coverage (V6) по trip_planned, где есть места",
           definition="geo_coverage — доля мест плана (place/activity) с location_name и координатами, из "
                      "события trip_planned (V6). Планы без мест не учитываются."),
    Metric(id="funnel_reach_rate", title="доход до маршрута (P1)", section="product", group="integration",
           compute=lambda c: funnel_reach_rate(_events(c)),
           short="созданные поездки с первым trip_planned / все trip_created (правило P1 llm_report)"),
    # ---- пути маршрута (набор routes): template, osm, wikipedia, hybrid, regional, route_edit, … ----
    Metric(id="route_source_share", title="доля путей маршрута", section="routes", unit="share", direction="neutral",
           group="integration", compute=route_source_share,
           short="сценарии по итоговому route_source (последний шаг, собравший или поправивший маршрут)",
           definition="route_source шага — из события trip_planned (сборка плана) или request_completed (правка "
                      "route_edit плана не пишет). Доля — по сценариям, у которых такой шаг был; таблица «Пути "
                      "маршрута» показывает и пути промежуточных шагов."),
    Metric(id="route_source_pass_rate", title="route_source как ожидали", section="routes", group="integration",
           compute=_route_pass_rate, short="шаги с expect.route_source, где путь совпал / все такие шаги"),
    Metric(id="deterministic_route_share", title="маршрут без LLM", section="routes", group="integration",
           compute=_deterministic_share,
           short="доля сценариев с детерминированным путём и без LLM-операций, строящих план",
           definition="Сценарий детерминированный, если итоговый route_source — template, osm, wikipedia, hybrid, "
                      "regional, route_edit или template_manual и за весь сценарий не было LLM-операций вне "
                      "обвязки (chat_intent, route_description, regional_hubs, route_edit_intent, "
                      "multicity_intent): они "
                      "классифицируют запрос, называют хабы, разбирают правку или пересказывают готовый план, "
                      "но места и дни не выбирают. Fallback на агента (route_source=llm) — не детерминированный."),
    Metric(id="route_cost_rub", title="стоимость детерминированных путей, ₽", section="routes", unit="rub",
           direction="lower", group="integration",
           compute=lambda c: round(sum(float(r.get("cost_rub") or 0) for r in _routed(c) if r.get("deterministic")), 4),
           short="cost_rub llm_call_completed в детерминированных сценариях; ожидается 0"),
    Metric(id="items_per_day_p50", title="мест в дне, p50", section="routes", unit="score", direction="neutral",
           group="integration", compute=lambda c: median(_items_per_day(c)),
           short="медиана items/days по событиям trip_planned"),
    Metric(id="v5_pass_rate", title="V5 без повторов", section="routes", group="integration",
           compute=_v5_pass_rate, short="доля trip_planned, где места не повторяются между днями (V5)"),
    # ---- платный веб-поиск (набор web): polza отвечает записанными payload'ами, код валидации — настоящий ----
    Metric(id="web_requests_total", title="платных запросов веб-поиска", section="web", unit="count",
           direction="neutral", group="integration", compute=_web_sum("web_requests"),
           short="запросы к polza с плагином web, на которые ответила фикстура (чат + координаты)",
           definition="Каждый запрос POST {llm_base_url}/chat/completions с плагином web в наборе web получает "
                      "записанный ответ из eval/integration/fixtures/websearch/ (успех, 400, timeout, пустые "
                      "цитаты…). expect.web_requests шага сверяет точное число таких запросов; в проде это "
                      "платные вызовы, здесь — 0 ₽ и 0 сетевых запросов."),
    Metric(id="web_verified_ratio", title="веб-поиск: подтверждено", section="web", group="integration",
           compute=_web_ratio("web_verified"),
           short="запросы, давшие подтверждённую точку (map_web_place_result=verified) или карточки чата / все",
           definition="Подтверждение — только по метаданным поиска и геокодеру: координата из сниппета "
                      "результата (или из геокодера для карточек чата) внутри bbox города и без конфликта "
                      "источников. Утверждение модели в content подтверждением не считается."),
    Metric(id="web_error_rate", title="веб-поиск: ошибки", section="web", direction="lower", group="integration",
           compute=_web_ratio("web_errors"),
           short="map_web_search_error + chat_web_search_result status=error / запросы (400, timeout…)"),
    Metric(id="web_negative_cache_hits", title="негативный кэш", section="web", unit="count", direction="neutral",
           group="integration", compute=_web_status("negative_cache_hit"),
           short="map_web_place_result status=negative_cache_hit: повтор без нового платного запроса"),
    Metric(id="web_cost_rub", title="учтённая стоимость веб-поиска, ₽", section="web", unit="rub",
           direction="neutral", group="integration", compute=_web_sum("web_cost_rub", money=True),
           short="cost_rub llm_call_completed веб-поиска (из usage.cost_rub фикстур) — проверка учёта, не траты",
           definition="Настоящий post_chat записывает llm_call с cost_rub из usage.cost_rub ответа. Ответ — "
                      "фикстура, поэтому деньги не тратятся (стоимость прогона и реальные вызовы — 0), а метрика "
                      "проверяет, что учёт стоимости веб-поиска работает: сумма должна совпасть с фикстурами."),
    Metric(id="coords_persisted", title="координат записано", section="web", unit="count", direction="neutral",
           group="integration", compute=_web_sum("coords_persisted"),
           short="saved_count событий map_locations_completed (координаты пунктов, записанные в БД)"),
    # ---- бронирование (набор bookings): MCP Туту отвечает фикстурами, кэш prefetch и выбор — настоящие ----
    Metric(id="booking_ready_rate", title="секции ready", section="bookings", group="integration",
           compute=_booking_ready_rate,
           short="ready / завершённые секции ответов booking-search (ready, empty, partial, error)",
           definition="Каждый ответ POST /trips/{id}/booking-search даёт статус трёх секций (отель, билеты туда и "
                      "обратно). Доля ready среди завершённых поисков; loading (поиск ещё идёт), disabled (Туту "
                      "выключен) и unavailable (не хватает параметров) не считаются. Набор нарочно содержит пустые "
                      "выдачи, 500 и таймауты, поэтому значение < 1 — норма; важно, что оно не меняется "
                      "между прогонами."),
    Metric(id="mcp_calls_total", title="вызовов MCP Туту", section="bookings", unit="count", direction="neutral",
           group="integration", compute=_booking_sum("mcp_requests"),
           short="tools/call к MCP Туту, на которые ответила фикстура (поиск, checkout); сеть — 0",
           definition="Каждый tools/call (search_avia, search_rail, search_hotels, create_checkout_link) получает "
                      "записанный ответ из eval/integration/fixtures/tutu/. expect.mcp_requests шага сверяет точное "
                      "число по инструментам: так проверяются кэш, refresh и single-flight. Реальный MCP не "
                      "вызывается."),
    Metric(id="mcp_errors", title="ошибок MCP", section="bookings", unit="count", direction="neutral",
           group="integration", compute=_booking_sum("mcp_errors"),
           short="ответы фикстур с ошибкой: HTTP 500, timeout, isError, ошибка JSON-RPC (запланированы сценариями)"),
    Metric(id="cache_hits", title="кэш prefetch: попадания", section="bookings", unit="count", direction="neutral",
           group="integration", compute=_booking_sum("cache_hits"),
           short="опросы кэша (booking-search, поиск агента, prefetch), вернувшие уже идущую или готовую задачу",
           definition="Кэш поиска Туту — в памяти процесса (app.prefetch), 30 минут для результатов и 60 секунд для "
                      "ошибок; ключ — нормализованные параметры поиска. Попадание — повтор без вызова MCP; промах — "
                      "новая задача поиска (refresh, истёк TTL, другие параметры)."),
    Metric(id="cache_misses", title="кэш prefetch: промахи", section="bookings", unit="count", direction="neutral",
           group="integration", compute=_booking_sum("cache_misses"),
           short="новые задачи поиска (каждая — вызовы MCP)"),
    Metric(id="checkout_links", title="ссылок checkout", section="bookings", unit="count", direction="neutral",
           group="integration", compute=_booking_sum("checkout_links"),
           short="успешные create_checkout_link (карточки выдачи агента и выбор пользователя)"),
    Metric(id="choice_persisted", title="выборов сохранено", section="bookings", unit="count", direction="neutral",
           group="integration", compute=_booking_sum("choice_persisted"),
           short="выборы билета/отеля, найденные в trips.meta проверкой expect.choice_in_meta"),
    Metric(id="unknown_ids_dropped", title="выдуманных id отброшено", section="bookings", unit="count",
           direction="neutral", group="integration", compute=_booking_sum("unknown_ids_dropped"),
           short="сумма unknown_ids событий agent_postcheck (V8): id модели, которых не было в выдаче"),
    # ---- курс: план поездки (набор course): обязательные места и окна приезда/отъезда ----
    Metric(id="must_include_rate", title="обязательные места учтены", section="course", group="integration",
           compute=_course_must_rate,
           short="доля удовлетворённых обязательных мест: (в плане + явный отказ) / обязательных",
           definition="По сценариям курса: (included + excused) / required для expect.must_include.place_ids. "
                      "Included — uid есть в плане (TripItem.data.attraction_id или data.hybrid_uid); excused — "
                      "явный отказ V10 «уберите часть мест / добавьте дни» (правильное поведение, не потеря); "
                      "missing в числитель не входит. 1.0 — все обязательные места учтены. Разбивка — "
                      "must_include_included / must_include_excused / must_include_missing и таблица раздела "
                      "«Курс: план поездки»."),
    Metric(id="must_include_included", title="обязательных: в плане", section="course", unit="count",
           direction="higher", group="integration", compute=_course_must_included,
           short="сумма included по сценариям курса: uid обязательных мест в TripItem.data"),
    Metric(id="must_include_excused", title="обязательных: явный отказ", section="course", unit="count",
           direction="neutral", group="integration", compute=_course_must_excused,
           short="сумма excused: обязательное место явно отклонено (V10) с причиной про места/дни"),
    Metric(id="must_include_missing", title="обязательных: пропущено", section="course", unit="count",
           direction="lower", group="integration", compute=_course_must_missing,
           short="сумма missing: обязательного uid нет ни в плане, ни в явном отказе (V10 fail); ожидается 0"),
    Metric(id="arrival_departure_violations", title="нарушений окон В11", section="course", unit="count",
           direction="lower", group="integration", compute=_course_arrival_violations,
           short="суммарно пунктов вне окна дня (start_time/start+duration_min) или дней без окна по V11",
           definition="Сумма нарушений V11 arrival_departure по сценариям курса: пункт начинается раньше окна "
                      "дня (приезд + буфер билета) или заканчивается позже (отъезд − буфер) — по "
                      "start_time и data.duration_min. Ожидается 0."),
    Metric(id="course_scenarios", title="сценариев курса", section="course", unit="count", direction="neutral",
           group="integration", compute=_course_scenarios, short="число сценариев с меткой course: true"),
    Metric(id="route_judge_mean", title="G2_route: балл судьи маршрута (1–5)", section="course", unit="score",
           direction="higher", group="integration", compute=_route_judge_mean,
           short="среднее по сценариям курса с финальным планом (только при eval_integration --judge; иначе —)",
           definition="LLM-судья итогового маршрута (app.eval.judge, kind=plan, рубрика j2): среднее взвешенного "
                      "балла 1–5 по сценариям курса, для которых есть финальный план (артефакт artifacts.jsonl). "
                      "Критерии j2: relevance .2, grounded .3, rules .15, wishes .15, timing .1, language .1. "
                      "Контекст — brief (destination, days, interests, pace, children), required (uid/названия "
                      "обязательных мест), windows (окна дней V11: bounds, приезд/отъезд). Судья дополняет "
                      "детерминированные V10/V11, а не заменяет их. Нет вердиктов (прогон без --judge) — None; "
                      "в отчёт поле route_judge_mean попадает только при --judge. Гейт route_judge_min — только "
                      "если поле есть."),
    # ---- регрессии из инцидентов (оба прогона): сценарии с regression=R<n>, реестр app/eval/regressions.py ----
    Metric(id="regressions_pass_rate", title="регрессии: pass rate", section="regressions", group="all",
           legacy=False, compute=lambda c: _regressions(c).get("pass_rate"),
           short="прошедшие сценарии-регрессии / запущенные, без известных падений (known_failure)",
           definition="Сценарий-регрессия закрепляет инцидент (regression: R1…R10) и падал бы на старом "
                      "поведении. Известное падение (known_failure: баг ещё не исправлен) в pass rate не входит и "
                      "набор не валит, но перечислено в отчёте; known_failure, который прошёл, — предупреждение."),
    Metric(id="regressions_count", title="регрессий запущено", section="regressions", unit="count",
           direction="neutral", group="all", legacy=False, compute=lambda c: _regressions(c).get("count"),
           short="сценарии с regression, запущенные в этом прогоне"),
    Metric(id="regressions_known_failures", title="известных падений", section="regressions", unit="count",
           direction="lower", group="all", legacy=False,
           compute=lambda c: len(_regressions(c)["known_failures"]) if _regressions(c) else None,
           short="регрессии с known_failure, которые упали (баг ещё жив; исправляется отдельно)"),
    Metric(id="regressions_known", title="инцидентов с покрытием", section="regressions", group="all",
           legacy=False, compute=lambda c: (_regressions(c).get("coverage") or {}).get("known"),
           short="доля инцидентов реестра R1–R10 со сценарием (golden или integration); ожидается 1.0"),
    # ---- сравнение A/B двух отчётов (eval_compare/1): только по общим сценариям, в report["metrics"] не идут ----
    Metric(id="win_rate", title="win rate B", section="comparison", group="comparison", legacy=False,
           compute=_ab_share(lambda r: r["b_pass"] > r["a_pass"]),
           short="доля общих сценариев, где B прошёл лучше A (pass rate сценария выше)",
           definition="Сценарий — выигрыш B, если его pass rate у B выше, чем у A (при repeats > 1 — доля "
                      "прошедших повторов). Считается по общим сценариям; судья в win rate не участвует."),
    Metric(id="loss_rate", title="loss rate B", section="comparison", group="comparison", legacy=False,
           direction="lower", compute=_ab_share(lambda r: r["b_pass"] < r["a_pass"]),
           short="доля общих сценариев, где B прошёл хуже A"),
    Metric(id="pass_delta", title="Δ pass rate (B − A)", section="comparison", group="comparison", legacy=False,
           ci=True, samples=_pass_diffs,
           short="средняя по сценариям разница pass rate; CI — парный бутстреп",
           definition="Парная разница pass rate по общим сценариям: B − A для каждого сценария, среднее и 95% "
                      "бутстреп-CI. CI не накрывает 0 — разница значима; накрывает — шум."),
    Metric(id="judge_delta", title="Δ балл судьи (B − A)", section="comparison", group="comparison", legacy=False,
           unit="score", ci=True, samples=_judge_diffs,
           short="парная разница балла судьи по сценариям, оценённым у обоих"),
    Metric(id="cost_delta_pct", title="Δ стоимости сценария, %", section="comparison", group="comparison",
           legacy=False, unit="pct", direction="lower", compute=_cost_delta_pct,
           short="(ΣB − ΣA) / ΣA по cost_rub общих сценариев, без судьи"),
    Metric(id="regressions_delta", title="Δ pass rate регрессий", section="comparison", group="comparison",
           legacy=False, compute=_regressions_delta,
           short="regressions.pass_rate B − A (оба отчёта с разделом регрессий)"),
    Metric(id="known_failures_delta", title="Δ известных падений", section="comparison", group="comparison",
           legacy=False, unit="count", direction="lower", compute=_known_failures_delta,
           short="число known_failure, упавших у B, минус у A"),
    Metric(id="stability_a", title="стабильность A", section="comparison", group="comparison", legacy=False,
           compute=_stability("a"), short="доля сценариев с одинаковым pass во всех повторах (нужно --repeats > 1)"),
    Metric(id="stability_b", title="стабильность B", section="comparison", group="comparison", legacy=False,
           compute=_stability("b"), short="то же для B"),
)

# Термины легенды, которые не являются метриками
GLOSSARY: tuple[tuple[str, str, str], ...] = (
    ("CI 95%", "доверительный интервал",
     "Бутстреп-интервал метрики: истинное значение лежит в нём с вероятностью 95%. Сравнение с baseline "
     "значимо, только когда интервалы не пересекаются."),
    ("comparison", "сравнение с baseline",
     "«no significant change» — интервалы пересекаются; «better»/«worse» — не пересекаются в нужную сторону. "
     "Точечная разница без учёта CI значимой не считается."),
)


def registry(metrics: Iterable[Metric] | None = None, *, group: str = "golden") -> tuple[Metric, ...]:
    """Метрики группы `group` из METRICS (читается в момент вызова — тест может подменить METRICS).

    Явно переданный `metrics` возвращается как есть. По умолчанию — golden: отчёт eval_run/2 не меняется
    от того, что в реестре есть метрики интеграционного прогона.
    """
    if metrics is not None:
        return tuple(metrics)
    if group == "comparison":   # метрики пары отчётов: «all» (метрики одного прогона) сюда не входят
        return tuple(m for m in METRICS if m.group == group)
    return tuple(m for m in METRICS if m.group in (group, "all"))


def metric_values(ctx: Context, metrics: Iterable[Metric] | None = None) -> dict[str, dict]:
    """report["metric_values"]: id → {value, ci95, unit, direction, title, short, section, key}."""
    out = {}
    for m in registry(metrics):
        ci95 = bootstrap_ci(m.samples(ctx)) if m.ci and m.samples is not None else None
        out[m.id] = {"value": m.value(ctx), "ci95": ci95, "unit": m.unit, "direction": m.direction,
                     "title": m.title, "short": m.short, "section": m.section, "key": m.metrics_key}
    return out


def legacy_metrics(values: Mapping[str, dict], metrics: Iterable[Metric] | None = None) -> dict:
    """report["metrics"] в формате eval_run/1 (baseline, llm_alerts): старые ключи, тот же порядок."""
    out = {}
    for m in registry(metrics):
        if not m.legacy:
            continue
        entry = values.get(m.id) or {}
        out[m.metrics_key] = entry.get("value")
        if m.ci_key:
            out[m.ci_key] = entry.get("ci95")
    return out


def compute_metrics(ctx: Context, metrics: Iterable[Metric] | None = None) -> dict:
    """Сразу report["metrics"] (старые ключи) по контексту."""
    return legacy_metrics(metric_values(ctx, metrics), metrics)


def values_of(report: Mapping, metrics: Iterable[Metric] | None = None) -> dict[str, dict]:
    """metric_values отчёта; для eval_run/1 (без metric_values) — из старых ключей report["metrics"]."""
    if report.get("metric_values"):
        return dict(report["metric_values"])
    legacy = report.get("metrics") or {}
    out = {}
    for m in registry(metrics):
        if m.metrics_key in legacy:
            out[m.id] = {"value": legacy[m.metrics_key], "ci95": legacy.get(m.ci_key) if m.ci_key else None,
                         "unit": m.unit, "direction": m.direction, "title": m.title, "short": m.short,
                         "section": m.section, "key": m.metrics_key}
    return out


def compare_values(cur: Mapping[str, dict], base: Mapping[str, dict],
                   metrics: Iterable[Metric] | None = None) -> dict[str, dict]:
    """Блоки report["comparison"] для метрик с compare_as. С CI — вердикт по пересечению интервалов."""
    out = {}
    for m in registry(metrics):
        if not m.compare_as:
            continue
        c, b = cur.get(m.id) or {}, base.get(m.id) or {}
        entry = {"current": c.get("value")}
        if m.ci:
            entry["current_ci95"] = c.get("ci95")
        entry["baseline"] = b.get("value")
        if m.ci:
            entry["baseline_ci95"] = b.get("ci95")
        entry["delta"] = delta(c.get("value"), b.get("value"))
        if m.ci:
            entry["verdict"] = ci_verdict(c.get("ci95"), b.get("ci95"), higher_is_better=m.direction != "lower")
        entry["metric"] = m.id
        out[m.compare_as] = entry
    return out


def metric_docs(metrics: Iterable[Metric] | None = None) -> list[dict]:
    """Легенда для report.json и рендереров: метрики реестра + термины + expect и V1–V8 из checks."""
    docs = [{"key": m.id, "title": m.title, "short": m.short, "definition": m.definition or m.short,
             "section": m.section, "unit": m.unit, "direction": m.direction, "legend": bool(m.definition),
             "kind": "metric"} for m in registry(metrics)]
    docs += [{"key": key, "title": title, "short": text, "definition": text, "legend": True, "kind": "term"}
             for key, title, text in GLOSSARY]
    expect = "; ".join(f"{k} — {t}" for k, t in checks.expect_docs().items())
    docs.append({"key": "expect", "title": "что именно проверяется", "short": expect, "definition": expect,
                 "legend": True, "kind": "term"})
    ids = list(checks.CHECKS)
    v_key = f"{ids[0]}–{ids[-1]}" if ids else "V"
    docs.append({"key": v_key, "title": "детерминированные валидаторы",
                 "short": "детерминированные проверки плана и ответа — по строке на валидатор ниже",
                 "definition": "детерминированные проверки плана и ответа без LLM — по строке на проверку ниже",
                 "legend": True, "kind": "checks", "checks": checks.check_docs()})
    return docs
