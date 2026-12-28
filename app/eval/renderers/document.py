"""Содержимое отчёта eval_run как список блоков — общий для всех текстовых рендереров (md, html, …).

Рендерер формата получает блоки и отвечает только за вёрстку, поэтому числа в md и html совпадают
по построению. Таблицы метрик строятся из реестра `app.eval.metrics` (через `metric_values` отчёта),
легенда — из `metric_docs`: новая метрика появляется в отчёте без правок рендереров.

Ячейки — строки с мини-разметкой: `код` и **жирный**.

Пример (свой формат поверх блоков)::

    for block in build(report):
        if isinstance(block, Heading): ...
        elif isinstance(block, Table): ...
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.eval import metrics as M

DIGITS = {"ratio": 3, "score": 3, "rub": 4, "pct": 1}
METRIC_HEADER = ("метрика", "значение", "95% CI", "что значит")


@dataclass(frozen=True, slots=True)
class Heading:
    """Заголовок уровня `level` (1 — название отчёта, 2 — раздел, 3 — подраздел)."""
    level: int
    text: str


@dataclass(frozen=True, slots=True)
class Callout:
    """Выделенный блок: `warning` — предупреждения прогона, `note` — примечание (курсивом)."""
    text: str
    kind: str = "warning"   # warning | note


@dataclass(frozen=True, slots=True)
class Table:
    """Таблица: `header` — подписи столбцов, `rows` — кортежи ячеек, `name` — css-класс в HTML."""
    header: tuple
    rows: tuple
    name: str = ""          # для вёрстки (css-класс)


@dataclass(frozen=True, slots=True)
class Paragraph:
    """Абзац текста с мини-разметкой."""
    text: str


Block = Heading | Callout | Table | Paragraph
"""Любой блок документа; рендерер обязан уметь все четыре."""


def fmt(value: Any, unit: str = "ratio") -> str:
    """Значение метрики по её единице: ratio/score — 3 знака, rub — 4, count/ms — как есть, share (словарь
    долей) — «ключ доля; …»; None — «—».

    >>> fmt(0.5), fmt(0.12345, "rub"), fmt(3.0, "count"), fmt(None), fmt({"osm": 0.25}, "share")
    ('0.500', '0.1235', '3', '—', 'osm 0.250')
    """
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, Mapping):   # unit="share": {значение: доля}
        return "; ".join(f"{k} {fmt(v)}" for k, v in value.items()) or "—"
    digits = DIGITS.get(unit)
    if digits is not None and isinstance(value, (int, float)):
        return f"{value:.{digits}f}"
    if isinstance(value, float) and value.is_integer() and unit in ("count", "ms"):
        return str(int(value))
    return str(value)


def fmt_ci(ci: Sequence[float] | None, unit: str = "ratio") -> str:
    """95% CI как «[низ; верх]» в формате `fmt`; нет интервала — «—»."""
    return f"[{fmt(ci[0], unit)}; {fmt(ci[1], unit)}]" if ci else "—"


def _verdict(cmp_: Mapping[str, Any] | None) -> str:
    if not cmp_:
        return "— (baseline не задан)"
    parts = [f"{m.id}: {cmp_[m.compare_as]['verdict']}" for m in M.registry()
             if m.compare_as and m.ci and "verdict" in (cmp_.get(m.compare_as) or {})]
    return "; ".join(parts) or "—"


def _params(report: Mapping[str, Any], legacy: Mapping[str, Any]) -> Table:
    status = "завершён" if report.get("completed", True) else "ОСТАНОВЛЕН — " + str(report.get("stopped_reason"))
    rows: list[tuple] = [("прогон", f"`{report['run_id']}`")]
    if report.get("replay_of"):
        rows.append(("replay", f"прогона `{report['replay_of']}`: ответы кандидата из artifacts.jsonl; заново — "
                               f"expect, V5 (по сохранённому плану) и судья; стоимость сценариев — из исходного"))
    rows += [("набор", f"`{report.get('suite')}`"), ("модель", f"`{report.get('model')}`"),
             ("судья", f"`{report.get('judge_model')}`"), ("рубрика", report.get("rubric")),
             ("температура", report.get("temperature")), ("статус", status), ("повторов", report.get("repeats")),
             ("сценариев / запусков / ошибок",
              f"{fmt(legacy.get('scenarios'), 'count')} / {fmt(legacy.get('runs'), 'count')} / "
              f"{fmt(legacy.get('errors'), 'count')}"),
             ("git_sha", report.get("git_sha") or "—")]
    return Table(("параметр", "значение"), tuple(rows), "params")


def _metric_rows(values: Mapping[str, Mapping[str, Any]], section: str) -> list[tuple]:
    return [(v.get("title") or mid, fmt(v.get("value"), v.get("unit", "ratio")),
             fmt_ci(v.get("ci95"), v.get("unit", "ratio")), v.get("short") or "")
            for mid, v in values.items() if (v.get("section") or "summary") == section]


def _legend(report: Mapping[str, Any]) -> Table:
    rows: list[tuple] = []
    for doc in report.get("metric_docs") or M.metric_docs():
        if not doc.get("legend", True):
            continue
        rows.append((f"**{doc['key']}**", f"{doc['title']}: {doc.get('definition') or doc.get('short')}"))
        if doc.get("kind") == "checks" or doc["key"] == "V1–V8":
            from app.eval.checks import check_docs
            rows += list((doc.get("checks") or check_docs()).items())
    return Table(("поле", "что значит"), tuple(rows), "legend")


def _comparison_rows(cmp_: Mapping[str, Any]) -> list[tuple]:
    rows: list[tuple] = []
    for m in M.registry():
        entry = cmp_.get(m.compare_as) if m.compare_as else None
        if not entry:
            continue
        if m.ci:
            rows.append((m.title, f"{fmt(entry.get('baseline'), m.unit)} {fmt_ci(entry.get('baseline_ci95'), m.unit)}",
                         f"{fmt(entry.get('current'), m.unit)} {fmt_ci(entry.get('current_ci95'), m.unit)}",
                         fmt(entry.get("delta"), m.unit), entry.get("verdict", "—")))
        else:
            rows.append((m.title, fmt(entry.get("baseline"), m.unit), fmt(entry.get("current"), m.unit),
                         fmt(entry.get("delta"), m.unit), "—"))
    g3 = cmp_.get("G3_cost")
    if g3:
        pct = "—" if g3.get("delta_pct") is None else g3["delta_pct"]
        rows.append(("G3 ₽/сценарий", fmt(g3.get("baseline_per_scenario"), "rub"),
                     fmt(g3.get("current_per_scenario"), "rub"), f"{fmt(g3.get('delta_rub'), 'rub')} ({pct}%)", "—"))
    return rows


def _comparison(cmp_: Mapping[str, Any]) -> list[Block]:
    out: list[Block] = [Heading(2, f"Сравнение с baseline `{cmp_['baseline']}` ({cmp_.get('baseline_model')}, "
                                   f"общих сценариев {cmp_.get('common_scenarios')})"),
                        Table(("метрика", "baseline", "текущий", "Δ", "вывод по CI"), tuple(_comparison_rows(cmp_)),
                              "comparison")]
    text = f"**Вердикт:** {_verdict(cmp_)}."
    if cmp_.get("newly_failing"):
        text += f" Стали падать: {', '.join(cmp_['newly_failing'])}."
    if cmp_.get("newly_passing"):
        text += f" Стали проходить: {', '.join(cmp_['newly_passing'])}."
    out.append(Paragraph(text))
    if cmp_.get("warning"):
        out.append(Callout(cmp_["warning"], "note"))
    return out


def _summary(report: Mapping[str, Any], values: Mapping[str, Mapping[str, Any]],
             legacy: Mapping[str, Any]) -> list[Block]:
    """Сводка (раздел summary) + строка про непройденные сценарии."""
    summary = _metric_rows(values, "summary")
    summary.append(("вердикт сравнения", _verdict(report.get("comparison")), "—",
                    "значимость разницы с baseline по CI"))
    failed = sum(1 for sc in (report.get("scenarios") or {}).values() if sc.get("pass_rate", 1) < 1)
    return [Heading(2, "Сводка"), Table(METRIC_HEADER, tuple(summary), "metrics"),
            Paragraph(f"Не прошли {failed} из {fmt(legacy.get('scenarios'), 'count')}; "
                      f"детали — в report.json (`scenarios.*.failed`).")]


def _sections(values: Mapping[str, Mapping[str, Any]]) -> list[Block]:
    """Остальные разделы реестра (quality, cost, funnel, затем неизвестные — по алфавиту)."""
    extra = {str(v["section"]) for v in values.values() if v.get("section")} - set(M.SECTIONS)
    out: list[Block] = []
    for section in [*M.SECTIONS, *sorted(extra)]:
        rows = _metric_rows(values, section) if section != "summary" else []
        if rows:
            out += [Heading(3, M.SECTIONS.get(section, section)), Table(METRIC_HEADER, tuple(rows), "metrics")]
    return out


def _operations(report: Mapping[str, Any]) -> list[Block]:
    ops = report.get("by_operation") or {}
    return [Heading(2, "По операциям"),
            Table(("операция", "сценариев", "pass rate", "судья"),
                  tuple((op, v["scenarios"], fmt(v["pass_rate"]), fmt(v["judge_mean"], "score"))
                        for op, v in ops.items()), "operations")]


INTEGRATION_SCHEMA_PREFIX = "eval_integration/"
COMPARE_SCHEMA_PREFIX = "eval_compare/"
GATE_SCHEMA_PREFIX = "eval_gate/"


def is_integration(report: Mapping[str, Any]) -> bool:
    """Отчёт интеграционного прогона (scripts/eval_integration.py), а не golden."""
    return str(report.get("schema") or "").startswith(INTEGRATION_SCHEMA_PREFIX)


def is_comparison(report: Mapping[str, Any]) -> bool:
    """Отчёт сравнения A/B (scripts/eval_compare.py, eval_compare/1)."""
    return str(report.get("schema") or "").startswith(COMPARE_SCHEMA_PREFIX)


def is_gate(report: Mapping[str, Any]) -> bool:
    """Результат гейта (scripts/eval_gate.py, eval_gate/1)."""
    return str(report.get("schema") or "").startswith(GATE_SCHEMA_PREFIX)


def tool(report: Mapping[str, Any]) -> str:
    """Скрипт, который сделал отчёт (подвал html)."""
    if is_comparison(report):
        return "eval_compare"
    if is_gate(report):
        return "eval_gate"
    return "eval_integration" if is_integration(report) else "eval_run"


def title(report: Mapping[str, Any]) -> str:
    """Заголовок отчёта: «Golden-прогон <id>», «Интеграционный прогон <id>», «Сравнение A/B <id>», «Гейт …»."""
    if is_comparison(report):
        a, b = report.get("a") or {}, report.get("b") or {}
        return f"Сравнение A/B: {a.get('model') or a.get('run_id')} vs {b.get('model') or b.get('run_id') or '—'}"
    if is_gate(report):
        return f"Гейт качества: {'можно' if report.get('passed') else 'нельзя'} ({report.get('report_run_id')})"
    kind = "Интеграционный прогон" if is_integration(report) else "Golden-прогон"
    return f"{kind} {report.get('run_id', '')}"


def _integration_params(report: Mapping[str, Any]) -> Table:
    status = "завершён" if report.get("completed", True) else "ОСТАНОВЛЕН — " + str(report.get("stopped_reason"))
    rows = [("прогон", f"`{report['run_id']}`"), ("набор", f"`{report.get('suite')}`"),
            ("БД", f"`{report.get('db')}`"), ("миграции", f"`{report.get('alembic_head')}`"),
            ("LLM", "канонические ответы из сценариев (без сети)"
             + ("; веб-поиск polza — записанные ответы fixtures/websearch" if report.get("web") else "")
             + ("; MCP Туту — записанные ответы fixtures/tutu" if report.get("bookings") else "")),
            ("статус", status),
            ("git_sha", report.get("git_sha") or "—")]
    return Table(("параметр", "значение"), tuple(rows), "params")


def _scenario_status(sc: Mapping[str, Any]) -> str:
    """pass | **FAIL** | xfail (известное падение, known_failure) | **xpass** (known_failure, но прошёл)."""
    ok = sc.get("pass_rate", 0) >= 1
    if sc.get("known_failure"):
        return "**xpass**" if ok else "xfail (известное)"
    return "pass" if ok else "**FAIL**"


def _integration_scenarios(report: Mapping[str, Any]) -> list[Block]:
    rows = []
    for sid, sc in (report.get("scenarios") or {}).items():
        reason = "; ".join(sc.get("failed") or []) or "—"
        rows.append((f"`{sid}`", _scenario_status(sc), fmt(sc.get("steps"), "count"),
                     fmt(sc.get("db_items"), "count"), reason))
    scenarios = (report.get("scenarios") or {}).values()
    failed = sum(1 for sc in scenarios if sc.get("pass_rate", 1) < 1 and not sc.get("known_failure"))
    xfail = sum(1 for sc in scenarios if sc.get("pass_rate", 1) < 1 and sc.get("known_failure"))
    return [Heading(2, "Сценарии"), Table(("сценарий", "результат", "шагов", "пунктов в БД", "причина"),
                                          tuple(rows), "scenarios"),
            Paragraph(f"Не прошли {failed} из {len(report.get('scenarios') or {})}"
                      + (f"; известных падений (known_failure) — {xfail}" if xfail else "") + ".")]


REGRESSION_STATUS = {"pass": "pass", "fail": "**FAIL**", "xfail": "xfail (известное)",
                     "xpass": "**xpass** — снять known_failure", "not_run": "**не запускался**"}


def _regressions(report: Mapping[str, Any]) -> list[Block]:
    """«Регрессии из инцидентов»: R-id | сценарий | статус | что проверяет; известные падения с причиной;
    предупреждение о регрессиях, которые не запускались, и об инцидентах без сценария."""
    reg = report.get("regressions")
    if not reg:
        return []
    rows = tuple((f"**{r['regression']}**", f"`{r['scenario']}`", REGRESSION_STATUS.get(r["status"], r["status"]),
                  f"{r['title']}: {r['checks']}") for r in reg.get("rows") or [])
    cov = reg.get("coverage") or {}
    blocks: list[Block] = [
        Heading(2, "Регрессии из инцидентов"),
        Table(("R-id", "сценарий", "статус", "что проверяет"), rows, "regressions"),
        Paragraph(f"Запущено {fmt(reg.get('count'), 'count')}, pass rate {fmt(reg.get('pass_rate'))} (без известных "
                  f"падений); известных падений — {len(reg.get('known_failures') or [])}; "
                  f"инцидентов с покрытием {len(cov.get('covered') or [])}/{cov.get('incidents', '—')} "
                  f"(golden + integration)."),
    ]
    if reg.get("known_failures"):
        blocks.append(Callout("**Известные падения (known_failure, баг не исправлен):** " + "; ".join(
            f"{k['regression']} `{k['scenario']}` — {k.get('reason')}" for k in reg["known_failures"]), "note"))
    problems = []
    if reg.get("not_run"):
        problems.append("не запускались: " + ", ".join(f"`{s}`" for s in reg["not_run"]))
    if cov.get("missing"):
        problems.append("инциденты без сценария: " + ", ".join(cov["missing"]))
    if reg.get("xpass"):
        problems.append("known_failure прошёл (снять пометку): " + ", ".join(f"`{s}`" for s in reg["xpass"]))
    if problems:
        blocks.append(Callout("**Регрессии:** " + "; ".join(problems)))
    return blocks


def _integration_events(report: Mapping[str, Any]) -> list[Block]:
    counts = report.get("events") or {}
    product = set(M.PRODUCT_EVENTS)
    rows = [(f"`{name}`", fmt(n, "count"), "продукт" if name in product else "perf")
            for name, n in sorted(counts.items(), key=lambda kv: (kv[0] not in product, kv[0]))]
    return [Heading(2, "События прогона"), Table(("событие", "число", "вид"), tuple(rows), "events")]


def _integration_routes(report: Mapping[str, Any]) -> list[Block]:
    """«Пути маршрута» (набор routes): сценарий → ожидаемый и полученный route_source, доля путей,
    предупреждение о стратегиях, которые не встретились."""
    routes = report.get("routes")
    if not routes:
        return []
    rows = []
    for sid, sc in (report.get("scenarios") or {}).items():
        if not sc.get("route_sources") and not sc.get("route_expected"):
            continue
        det = sc.get("deterministic")
        rows.append((f"`{sid}`", ", ".join(sc.get("route_expected") or []) or "—",
                     " → ".join(sc.get("route_sources") or []) or "—",
                     ", ".join(sc.get("route_intents") or []) or "—",
                     "да" if det else "нет" if det is False else "—",
                     ", ".join(sc.get("llm_operations") or []) or "—",
                     _scenario_status(sc)))
    share = routes.get("share") or {}
    blocks: list[Block] = [
        Heading(2, "Пути маршрута"),
        Table(("сценарий", "ожидали", "route_source по шагам", "route_intent", "без LLM", "LLM-операции", "результат"),
              tuple(rows), "routes"),
        Heading(3, "Доля путей"),
        Table(("route_source", "сценариев", "доля"),
              tuple((f"`{src}`", fmt(v["scenarios"], "count"), fmt(v["share"])) for src, v in share.items()),
              "route-share"),
        Paragraph("Доля — по итоговому пути сценария. Встретились на любом шаге: "
                  + (", ".join(f"`{s}`" for s in routes.get("seen") or []) or "—")
                  + "; route_intent: " + (", ".join(f"`{k}`×{v}" for k, v in (routes.get("intents") or {}).items())
                                          or "—") + "."),
    ]
    if routes.get("missing"):
        blocks.append(Callout("**Не встретились пути маршрута:** " + ", ".join(f"`{m}`" for m in routes["missing"])))
    return blocks


def _web_statuses(sc: Mapping[str, Any]) -> str:
    parts = [f"{k}×{v}" for k, v in (sc.get("web_statuses") or {}).items()]
    parts += [f"skipped:{s}" for s in sc.get("web_skipped") or []]
    return ", ".join(parts) or "—"


def _integration_web(report: Mapping[str, Any]) -> list[Block]:
    """«Веб-поиск» (набор web): сценарий → платные запросы (фикстуры polza), ошибки, подтверждённые точки,
    исходы map_web_place_result, записанные координаты, учтённая стоимость; итог и предупреждение, если ни один
    сценарий не проверил негативный кэш или конфликт координат."""
    web = report.get("web")
    if not web:
        return []
    rows = []
    for sid, sc in (report.get("scenarios") or {}).items():
        if sc.get("web_requests") is None:
            continue
        rows.append((f"`{sid}`", fmt(sc.get("web_requests"), "count"), fmt(sc.get("web_errors"), "count"),
                     fmt(sc.get("web_verified"), "count"), fmt(sc.get("web_cards"), "count"),
                     fmt(sc.get("coords_persisted"), "count"), _web_statuses(sc),
                     fmt(sc.get("web_cost_rub"), "rub"), _scenario_status(sc)))
    blocks: list[Block] = [
        Heading(2, "Веб-поиск"),
        Table(("сценарий", "запросов", "ошибок", "подтверждено", "карточек", "координат в БД",
               "исходы поиска", "₽ (учёт)", "результат"), tuple(rows), "web"),
        Paragraph(f"Запросов к polza (фикстуры): **{fmt(web.get('requests'), 'count')}**, ошибок "
                  f"{fmt(web.get('errors'), 'count')}, подтверждено {fmt(web.get('verified'), 'count')}, "
                  f"координат записано {fmt(web.get('coords_persisted'), 'count')}, учтено "
                  f"{fmt(web.get('cost_rub'), 'rub')} ₽ по usage.cost_rub фикстур (реально потрачено 0 ₽: "
                  f"сеть закрыта, polza отвечает записанными payload'ами)."),
    ]
    if web.get("missing"):
        blocks.append(Callout("**Веб-поиск не проверен полностью:** ни один сценарий не проверил "
                              + ", ".join(web["missing"])))
    return blocks


def _counter(values: Mapping[str, Any] | None) -> str:
    return ", ".join(f"{k}×{v}" for k, v in (values or {}).items()) or "—"


def _integration_bookings(report: Mapping[str, Any]) -> list[Block]:
    """«Бронирование» (набор bookings): сценарий → вызовы MCP Туту по инструментам, ошибки, статусы секций
    booking-search, кэш prefetch (попадания/промахи), ссылки checkout, выбор, выдуманные id; итог и
    предупреждение, если ни один сценарий не проверил кэш, refresh, выбор или деградацию."""
    booked = report.get("bookings")
    if not booked:
        return []
    rows = []
    for sid, sc in (report.get("scenarios") or {}).items():
        if sc.get("mcp_requests") is None:
            continue
        rows.append((f"`{sid}`", fmt(sc.get("mcp_requests"), "count"), _counter(sc.get("mcp_by_tool")),
                     fmt(sc.get("mcp_errors"), "count"), _counter(sc.get("booking_sections")),
                     f"{fmt(sc.get('cache_hits'), 'count')} / {fmt(sc.get('cache_misses'), 'count')}",
                     f"{fmt(sc.get('checkout_links'), 'count')} / {fmt(sc.get('checkout_errors'), 'count')}",
                     fmt(sc.get("choice_persisted"), "count"), fmt(sc.get("unknown_ids_dropped"), "count"),
                     _scenario_status(sc)))
    checked = booked.get("checked") or {}
    blocks: list[Block] = [
        Heading(2, "Бронирование"),
        Table(("сценарий", "MCP", "по инструментам", "ошибок MCP", "секции booking-search", "кэш hit / miss",
               "checkout ok / ошибка", "выбор", "чужих id", "результат"), tuple(rows), "bookings"),
        Heading(3, "Секции и кэш"),
        Table(("показатель", "значение"), (
            ("статусы секций (все ответы booking-search)", _counter(booked.get("sections"))),
            ("вызовы MCP по инструментам", _counter(booked.get("by_tool"))),
            ("сессий MCP (initialize)", fmt(booked.get("sessions"), "count")),
            ("кэш prefetch: попаданий / промахов",
             f"{fmt(booked.get('cache_hits'), 'count')} / {fmt(booked.get('cache_misses'), 'count')}"),
            ("проверено: кэш, refresh, выбор, деградация",
             ", ".join(f"{k} {'да' if ok else '**нет**'}" for k, ok in checked.items()) or "—"),
        ), "bookings-summary"),
        Paragraph(f"Вызовов MCP Туту (фикстуры): **{fmt(booked.get('mcp_calls'), 'count')}**, из них ошибок "
                  f"{fmt(booked.get('mcp_errors'), 'count')} (запланированы сценариями: 500, timeout, isError); "
                  f"ссылок checkout {fmt(booked.get('checkout_links'), 'count')}, выборов сохранено "
                  f"{fmt(booked.get('choice_persisted'), 'count')}, выдуманных id отброшено "
                  f"{fmt(booked.get('unknown_ids_dropped'), 'count')}. Реальный MCP Туту не вызывается: сеть "
                  f"закрыта, ответы — eval/integration/fixtures/tutu."),
    ]
    if booked.get("missing"):
        blocks.append(Callout("**Бронирование проверено не полностью:** ни один сценарий не проверил "
                              + ", ".join(booked["missing"])))
    return blocks


def _course_count(mapping: Mapping[str, Any], key: str) -> str:
    return fmt(mapping.get(key), "count") if mapping else "—"


def _integration_course(report: Mapping[str, Any], values: Mapping[str, Mapping[str, Any]]) -> list[Block]:
    """«Курс: план поездки» (набор course): сценарий → обязательные места (V10 must_include: сколько
    required / в плане / явный отказ / пропущено), нарушения окон (V11 arrival_departure), флаги V10/V11
    и результат; ниже — сводка метрик раздела course из реестра (must_include_rate,
    arrival_departure_violations, course_scenarios). Нет сценариев курса — раздела нет."""
    block = report.get("course") if isinstance(report.get("course"), Mapping) else None
    scenarios = list((report.get("scenarios") or {}).items())
    judged = any(isinstance(sc.get("route_judge"), Mapping) for _sid, sc in scenarios
                 if isinstance(sc.get("course"), Mapping))
    rows = []
    for sid, sc in scenarios:
        course = sc.get("course")
        if not isinstance(course, Mapping):
            continue
        must = course.get("must_include") or {}
        arrival = course.get("arrival_departure") or {}
        checks = course.get("checks") or {}
        route_judge = sc.get("route_judge") if isinstance(sc.get("route_judge"), Mapping) else None

        flags = ", ".join(f"{cid} {'да' if ok else '**нет**'}" for cid, ok in checks.items()) or "—"
        row: tuple[Any, ...] = (f"`{sid}`", "да" if course.get("label") else "—",
                                _course_count(must, "required"), _course_count(must, "included"),
                                _course_count(must, "excused"), _course_count(must, "missing"),
                                _course_count(arrival, "violations"),
                                _course_count(arrival, "checked"), flags, _scenario_status(sc))
        if judged:   # строка судьи маршрута — только в отчёте с --judge
            score = fmt(route_judge.get("total"), "score") if route_judge else "—"
            row += (score + (" (кэш)" if route_judge and route_judge.get("cached") else ""),)
        rows.append(row)
    metrics = _metric_rows(values, "course")
    blocks: list[Block] = [Heading(2, "Курс: план поездки")]
    if rows:
        header: tuple[str, ...] = ("сценарий", "метка course", "обязательных", "в плане", "явный отказ", "пропущено",
                                   "нарушений окна", "пунктов проверено V11", "V10/V11", "результат")
        blocks.append(Table((*header, "судья маршрута") if judged else header, tuple(rows), "course"))
    if metrics:
        blocks += [Heading(3, "Сводка курса"), Table(METRIC_HEADER, tuple(metrics), "metrics")]
    if not block:
        blocks.append(Paragraph("Сценариев с меткой `course: true` в этом прогоне нет — метрики курса пусты."))
        return blocks
    mi = block.get("must_include") or {}
    ad = block.get("arrival_departure") or {}
    blocks.append(Paragraph(
        f"Сценариев курса {fmt(block.get('labeled'), 'count')} (метка `course: true`): обязательных мест "
        f"{fmt(mi.get('required'), 'count')}, в плане {fmt(mi.get('included'), 'count')}, явный отказ "
        f"{fmt(mi.get('excused'), 'count')}, пропущено {fmt(mi.get('missing'), 'count')}; нарушений окон V11 "
        f"{fmt(ad.get('violations'), 'count')} (проверено пунктов {fmt(ad.get('checked'), 'count')}, дней "
        f"{fmt(ad.get('days'), 'count')}). V10/V11 — детерминированные проверки курса: флаги считаются по "
        f"expect.must_include/arrival_departure шага и попадают в trip_planned.checks."))
    route_judge = report.get("route_judge") if isinstance(report.get("route_judge"), Mapping) else None
    if route_judge:
        blocks.append(Paragraph(
            f"Судья маршрута (kind=plan, рубрика `{route_judge.get('rubric')}`, модель "
            f"`{route_judge.get('model')}`): среднее **G2_route (route_judge_mean) = "
            f"{fmt(route_judge.get('mean'), 'score')}** по {fmt(route_judge.get('judged'), 'count')} сценариям; "
            f"стоимость {fmt(route_judge.get('cost_rub'), 'rub')} ₽, попаданий в кэш "
            f"{fmt(route_judge.get('cache_hits'), 'count')}. Судья дополняет V10/V11, а не заменяет их; "
            "per-scenario баллы — в колонке «судья маршрута»."))
    return blocks


def build_integration(report: Mapping[str, Any]) -> list[Block]:
    """Блоки отчёта eval_integration/1: заголовок → предупреждения → параметры → сводка → сценарии →
    пути маршрута (если в отчёте есть `routes`) → веб-поиск (если есть `web`) → брони (если есть
    `bookings`) → курс (если есть `course`) → регрессии → события → разделы реестра (группа integration)
    → «Как читать метрики»."""
    values = M.values_of(report, M.registry(group="integration"))
    blocks: list[Block] = [Heading(1, title(report))]
    if report.get("warnings"):
        blocks.append(Callout("**Предупреждения:** " + "; ".join(report["warnings"])))
    blocks.append(_integration_params(report))
    blocks += [Heading(2, "Сводка"), Table(METRIC_HEADER, tuple(_metric_rows(values, "summary")), "metrics")]
    blocks += _integration_scenarios(report)
    blocks += _integration_routes(report)
    blocks += _integration_web(report)
    blocks += _integration_bookings(report)
    blocks += _integration_course(report, values)
    blocks += _regressions(report)
    blocks += _integration_events(report)
    blocks += _sections({key: value for key, value in values.items() if value.get("section") != "course"})
    blocks += [Heading(2, "Как читать метрики"), _legend(report)]
    return blocks


AB_VERDICT = {"better": "**B лучше**", "worse": "**B хуже**", "noise": "шум"}
GATE_STATUS = {"pass": "pass", "fail": "**FAIL**", "skip": "skip"}


def _side_rows(report: Mapping[str, Any]) -> tuple:
    a, b = report.get("a") or {}, report.get("b") or {}

    def pair(key: str, unit: str | None = None) -> tuple[str, str]:
        def one(s: Mapping[str, Any]) -> str:
            v = s.get(key)
            return fmt(v, unit) if unit else (f"`{v}`" if v not in (None, "") else "—")
        return one(a), one(b)

    status = ("завершён" if a.get("completed", True) else "остановлен",
              ("завершён" if b.get("completed", True) else "остановлен") if b.get("run_id") else "не запускался")
    return (("модель", *pair("model")), ("судья / рубрика", f"{pair('judge_model')[0]} / {a.get('rubric') or '—'}",
                                         f"{pair('judge_model')[1]} / {b.get('rubric') or '—'}"),
            ("набор", *pair("suite")), ("прогон", *pair("run_id")), ("файл", *pair("path")),
            ("повторов", *pair("repeats", "count")), ("сценариев", *pair("scenarios", "count")),
            ("стоимость прогона, ₽", *pair("cost_rub_total", "rub")), ("статус", *status))


def _ab_scenarios(report: Mapping[str, Any]) -> Table:
    rows = []
    for r in report.get("scenarios") or []:
        rows.append((f"`{r['id']}`" + (" (known_failure)" if r.get("known_failure") else ""),
                     fmt(r.get("a_pass")), fmt(r.get("b_pass")), fmt(r.get("a_judge"), "score"),
                     fmt(r.get("b_judge"), "score"), fmt(r.get("delta_cost"), "rub"),
                     AB_VERDICT.get(r.get("verdict", ""), r.get("verdict", "—"))))
    return Table(("сценарий", "A pass", "B pass", "A judge", "B judge", "Δcost, ₽", "вывод"), tuple(rows), "ab")


def _gate_rows(gate: Mapping[str, Any]) -> tuple:
    rows = []
    for r in gate.get("gates") or []:
        unit = "rub" if r.get("rule") == "max_rub" else "count" if r.get("rule") == "max" else "score"
        value = fmt(r.get("value"), unit)
        if r.get("baseline") is not None:
            value += f" (baseline {fmt(r['baseline'], unit)})"
        status = GATE_STATUS.get(r["status"], r["status"])
        if r["status"] == "fail" and not r.get("blocking"):
            status = "fail (не блокирует)"
        rows.append((f"`{r['id']}`", f"`{r['target']}`", value, r.get("threshold_text") or "—",
                     status, "да" if r.get("blocking") else "нет", r.get("detail") or "—"))
    return tuple(rows)


def gate_blocks(gate: Mapping[str, Any], *, level: int = 2) -> list[Block]:
    """Таблица «гейт | метрика | значение | порог | статус | блокирует | детали» и итог «можно/нельзя»."""
    verdict = ("**можно**: блокирующие гейты пройдены" if gate.get("passed") else
               "**нельзя**: провалены блокирующие гейты " + ", ".join(f"`{g}`" for g in gate.get("blocking_failed")
                                                                       or []))
    blocks: list[Block] = [
        Heading(level, "Гейт качества" + (" (--strict)" if gate.get("strict") else "")),
        Table(("гейт", "метрика", "значение", "порог", "статус", "блокирует", "детали"), _gate_rows(gate), "gate"),
        Paragraph(f"Итог: {verdict} (код выхода {gate.get('exit_code')})."),
    ]
    if gate.get("warnings"):
        blocks.append(Callout("**Гейт:** " + "; ".join(gate["warnings"]), "note"))
    return blocks


def build_comparison(report: Mapping[str, Any]) -> list[Block]:
    """Блоки отчёта eval_compare/1: заголовок → предупреждения → паспорт A/B → итог → метрики сравнения
    (реестр, группа comparison) → сценарии (A/B pass, judge, Δcost, вывод) → гейт (если был --policy) →
    «Как читать метрики»."""
    values = report.get("metric_values") or {}
    blocks: list[Block] = [Heading(1, title(report))]
    if report.get("stopped_reason"):
        blocks.append(Callout(f"**Сравнение остановлено:** {report['stopped_reason']} — отчёт частичный"))
    if report.get("warnings"):
        blocks.append(Callout("**Предупреждения:** " + "; ".join(report["warnings"])))
    blocks.append(Table(("параметр", "A", "B"), _side_rows(report), "params"))
    verdict = report.get("verdict") or {}
    counts = report.get("verdict_counts") or {}
    win = values.get("win_rate") or {}
    blocks += [
        Heading(2, "Итог"),
        Paragraph(f"**Вывод:** {AB_VERDICT.get(verdict.get('verdict', ''), '—')} — {verdict.get('reason', '—')}. "
                  f"Общих сценариев {report.get('common_scenarios')}: B лучше {counts.get('better', 0)}, хуже "
                  f"{counts.get('worse', 0)}, шум {counts.get('noise', 0)}; win rate B {fmt(win.get('value'))}."),
        Heading(2, "Метрики сравнения"),
        Table(METRIC_HEADER, tuple(_metric_rows(values, "comparison")), "metrics"),
        Heading(2, "Сценарии"),
        _ab_scenarios(report),
        Paragraph("Вывод по сценарию: pass важнее судьи; судья решает только при равном pass и |Δ| ≥ 0.5 балла, "
                  "иначе — шум."),
    ]
    if report.get("gate"):
        blocks += gate_blocks(report["gate"])
    blocks += [Heading(2, "Как читать метрики"), _legend(report)]
    return blocks


def build_gate(report: Mapping[str, Any]) -> list[Block]:
    """Блоки отчёта eval_gate/1: заголовок → что с чем сравнивали → таблица гейтов и итог."""
    rows = (("отчёт", f"`{report.get('report')}` ({report.get('report_schema')}, набор `{report.get('suite')}`)"),
            ("модель", f"`{report.get('model')}`" if report.get("model") else "—"),
            ("baseline", f"`{report.get('baseline')}` ({report.get('baseline_model')})"
             if report.get("baseline") else "— (не задан)"),
            ("политика", f"`{report.get('policy')}` — {report.get('policy_description') or '—'}"))
    return [Heading(1, title(report)), Table(("параметр", "значение"), rows, "params"),
            *gate_blocks(report)]


def build(report: Mapping[str, Any]) -> list[Block]:
    """Блоки отчёта по словарю `report.json` (eval_run/1 или /2; eval_integration/1 — `build_integration`;
    eval_compare/1 — `build_comparison`; eval_gate/1 — `build_gate`).

    Порядок: заголовок → предупреждения → параметры → сводка → разделы реестра → «Как читать метрики» →
    по операциям → сравнение с baseline (если есть `comparison`). Непройденные сценарии — одной строкой
    (детали в report.json).
    """
    if is_integration(report):
        return build_integration(report)
    if is_comparison(report):
        return build_comparison(report)
    if is_gate(report):
        return build_gate(report)
    values = M.values_of(report)
    legacy = report.get("metrics") or M.legacy_metrics(values)
    blocks: list[Block] = [Heading(1, f"Golden-прогон {report['run_id']}")]
    if report.get("warnings"):
        blocks.append(Callout("**Предупреждения:** " + "; ".join(report["warnings"])))
    blocks.append(_params(report, legacy))
    blocks += _summary(report, values, legacy)
    blocks += _regressions(report)
    blocks += _sections(values)
    blocks += [Heading(2, "Как читать метрики"), _legend(report)]
    blocks += _operations(report)
    if report.get("comparison"):
        blocks += _comparison(report["comparison"])
    return blocks
