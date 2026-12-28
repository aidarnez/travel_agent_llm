"""Сравнение двух отчётов eval (A/B моделей или конфигураций) — отчёт eval_compare/1.

Чистый модуль без IO: на вход — два словаря report.json (eval_run/1, eval_run/2; eval_integration/1 тоже
читается — по сценариям), на выход — словарь отчёта сравнения. Метрики сравнения — реестр
`app.eval.metrics`, группа `comparison` (win_rate, pass_delta с CI, judge_delta с CI, cost_delta_pct, …);
таблицы md/html — `app.eval.renderers.document.build_comparison`.

Вывод по сценарию (правило «pass важнее судьи»):

- pass rate B ≠ A → «B лучше» / «B хуже»;
- pass равен, у обоих есть балл судьи и |Δ| ≥ JUDGE_NOISE → «B лучше» / «B хуже»;
- иначе — «шум».

Общий вывод: CI pass_delta не накрывает 0 → по знаку; иначе CI judge_delta не накрывает 0 → по знаку;
иначе «шум (значимой разницы нет)».

Пример::

    from app.eval.compare import compare
    report = compare(json.load(open("a.json")), json.load(open("b.json")), a_path="a.json", b_path="b.json")
    report["metric_values"]["win_rate"]["value"]   # 0.2
"""
from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.eval import metrics as M

SCHEMA = "eval_compare/1"
JUDGE_NOISE = 0.5          # разница балла судьи (1–5) меньше этой — шум (один вердикт на сценарий)
BETTER, WORSE, NOISE = "better", "worse", "noise"
VERDICT_TEXT = {BETTER: "B лучше", WORSE: "B хуже", NOISE: "шум"}


def side(report: Mapping[str, Any], path: str | None) -> dict[str, Any]:
    """Паспорт стороны сравнения: откуда отчёт, модель, судья, набор, статус прогона, стоимость."""
    legacy = report.get("metrics") or {}
    return {"path": path, "run_id": report.get("run_id"), "schema": report.get("schema"),
            "model": report.get("model"), "judge_model": report.get("judge_model"), "rubric": report.get("rubric"),
            "suite": report.get("suite"), "repeats": report.get("repeats"),
            "completed": report.get("completed", True), "scenarios": len(report.get("scenarios") or {}),
            "cost_rub_total": legacy.get("G3_cost_rub_total", legacy.get("integration_cost_rub"))}


def known_failure_ids(report: Mapping[str, Any]) -> set[str]:
    """Сценарии, упавшие как известное падение (known_failure) — из раздела регрессий отчёта."""
    reg = report.get("regressions") or {}
    return {str(k.get("scenario")) for k in reg.get("known_failures") or []}


def scenario_verdict(a_pass: float | None, b_pass: float | None, a_judge: float | None,
                     b_judge: float | None, *, noise: float = JUDGE_NOISE) -> str:
    """better | worse | noise для одного сценария: pass важнее судьи, судья — только при равном pass.

    >>> scenario_verdict(0.0, 1.0, 5.0, 2.0), scenario_verdict(1.0, 1.0, 4.0, 4.6), scenario_verdict(1, 1, 4.0, 4.2)
    ('better', 'better', 'noise')
    """
    if a_pass is not None and b_pass is not None and a_pass != b_pass:
        return BETTER if b_pass > a_pass else WORSE
    if a_judge is not None and b_judge is not None and abs(b_judge - a_judge) >= noise:
        return BETTER if b_judge > a_judge else WORSE
    return NOISE


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def scenario_rows(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Строки по общим сценариям: A/B pass, judge, cost, Δcost, вывод (better|worse|noise)."""
    a_sc, b_sc = a.get("scenarios") or {}, b.get("scenarios") or {}
    a_xfail, b_xfail = known_failure_ids(a), known_failure_ids(b)
    rows = []
    for sid in sorted(set(a_sc) & set(b_sc)):
        sa, sb = a_sc[sid], b_sc[sid]
        row = {"id": sid, "operation": sb.get("operation") or sa.get("operation"),
               "a_pass": _num(sa.get("pass_rate")), "b_pass": _num(sb.get("pass_rate")),
               "a_judge": _num(sa.get("judge")), "b_judge": _num(sb.get("judge")),
               "a_cost": _num(sa.get("cost_rub")), "b_cost": _num(sb.get("cost_rub")),
               "known_failure": sid in a_xfail or sid in b_xfail}
        row["delta_cost"] = M.delta(row["b_cost"], row["a_cost"])
        row["verdict"] = scenario_verdict(row["a_pass"], row["b_pass"], row["a_judge"], row["b_judge"])
        rows.append(row)
    return rows


def overall_verdict(values: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Общий вывод по CI: сначала pass_delta, при шуме — judge_delta. {"verdict", "reason"}."""
    for mid, label in (("pass_delta", "pass rate"), ("judge_delta", "балл судьи")):
        ci = (values.get(mid) or {}).get("ci95")
        if ci and ci[0] > 0:
            return {"verdict": BETTER, "reason": f"{label}: 95% CI Δ = [{ci[0]}; {ci[1]}] выше 0"}
        if ci and ci[1] < 0:
            return {"verdict": WORSE, "reason": f"{label}: 95% CI Δ = [{ci[0]}; {ci[1]}] ниже 0"}
    return {"verdict": NOISE, "reason": "95% CI разницы pass rate и балла судьи накрывают 0 (или нет данных)"}


def _warnings(a: Mapping[str, Any], b: Mapping[str, Any], only_a: list[str], only_b: list[str]) -> list[str]:
    out = []
    if a.get("judge_model") != b.get("judge_model") or a.get("rubric") != b.get("rubric"):
        out.append(f"судья или рубрика отличаются ({a.get('judge_model')}/{a.get('rubric')} vs "
                   f"{b.get('judge_model')}/{b.get('rubric')}): Δ балла судьи несравнима")
    if a.get("suite") != b.get("suite"):
        out.append(f"наборы отличаются ({a.get('suite')} vs {b.get('suite')}): сравниваются только общие сценарии")
    for name, report in (("A", a), ("B", b)):
        if report.get("completed") is False:
            out.append(f"прогон {name} остановлен: {report.get('stopped_reason')}")
    if only_a or only_b:
        out.append(f"сценарии только в A: {len(only_a)}, только в B: {len(only_b)} — в сравнение не вошли")
    if (a.get("model") and a.get("model") == b.get("model") and a.get("judge_model") == b.get("judge_model")
            and a.get("run_id") == b.get("run_id")):
        out.append("A и B — один и тот же прогон")
    return out


def compare(a: Mapping[str, Any], b: Mapping[str, Any], *, a_path: str | None = None, b_path: str | None = None,
            run_id: str | None = None) -> dict[str, Any]:
    """Отчёт eval_compare/1 по двум отчётам: паспорта A/B, метрики группы comparison, строки сценариев,
    общий вывод и предупреждения. b может быть пустым ({}) — частичный отчёт (прогон B не состоялся)."""
    rows = scenario_rows(a, b)
    a_ids, b_ids = set(a.get("scenarios") or {}), set(b.get("scenarios") or {})
    only_a, only_b = sorted(a_ids - b_ids), sorted(b_ids - a_ids)
    ctx = dataclasses.replace(M.build_context([], []), extra={"comparison": {"rows": rows, "a": a, "b": b}})
    registry = M.registry(group="comparison")
    values = M.metric_values(ctx, registry)
    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in (BETTER, WORSE, NOISE)}
    return {
        "schema": SCHEMA,
        "run_id": run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-cmp",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "a": side(a, a_path), "b": side(b, b_path),
        "completed": bool(b) and a.get("completed", True) is not False and b.get("completed", True) is not False,
        "stopped_reason": None,
        "common_scenarios": len(rows), "only_a": only_a, "only_b": only_b,
        "metric_values": values,
        "metric_docs": [d for d in M.metric_docs(registry) if d["kind"] == "metric" or d["key"] == "CI 95%"],
        "scenarios": rows, "verdict_counts": counts, "verdict": overall_verdict(values),
        "warnings": _warnings(a, b, only_a, only_b),
    }
