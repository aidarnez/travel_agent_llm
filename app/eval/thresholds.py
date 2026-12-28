"""Пороги алертов LLM (спека `docs/llm-metrics-spec.md` §5, «Пороговые алерты»).

Значения читаются из JSON-отчёта `scripts/llm_report.py --format json` (Q18 — из отчёта `eval_run.py`).
Уровни: `critical` — порог из таблицы алертов спеки; `warn` — более мягкий порог «решения» из таблицы
метрик спеки (где он есть), иначе промежуточное значение. Всё переопределяется без правки кода:
файл JSON (`llm_alerts.py --thresholds`, `LLM_THRESHOLDS_PATH`) и env `LLM_THRESHOLDS` (важнее файла):

    {"T6": {"warn": 0.01, "critical": 0.03, "min_samples": 50}, "Q2": {"enabled": false}}

Пути метрик: точки по ключам, `*` — перебор групп (элементы списка `groups` по их `key`, ключи словаря).
`dims` ограничивает перебор этими метками (пусто — все). `samples_path` — где взять размер выборки:
пока он меньше `min_samples`, порог не проверяется (шум малых выборок). `baseline=True` — значение
делится на то же значение базового отчёта (`--baseline`), порог задан кратностью.

Чистый модуль без IO и сети: вычисления тестируются на словарях.
"""
from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields, replace
from typing import Any, Literal

# Диалоговые операции для T1: ответ ждёт человек в чате
DIALOG_OPERATIONS = ("agent_turn", "chat_intent", "chat_answer", "chat_web_search")
LEVELS = ("ok", "warn", "critical")


@dataclass(frozen=True, slots=True)
class Threshold:
    name: str                                # ID метрики из спеки: T6, T1, …
    metric_path: str                         # "groups.*.error_rate"
    dims: tuple[str, ...] = ()               # метки групп для «*» (пусто — все)
    warn: float | None = None
    critical: float | None = None
    direction: Literal["above", "below"] = "above"   # above: плохо, когда больше порога
    title: str = ""
    samples_path: str | None = None          # путь к размеру выборки той же группы
    min_samples: int = 0
    baseline: bool = False                   # порог — кратность к базовому отчёту
    source: Literal["report", "eval"] = "report"
    unit: Literal["ratio", "ms", "x", "score"] = "ratio"
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class Alert:
    name: str
    level: Literal["warn", "critical"]
    label: str | None        # группа (operation, этап) или None для итогов
    value: float
    threshold: float
    direction: str
    title: str
    unit: str
    samples: int | None = None
    baseline_value: float | None = None

    def as_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}


DEFAULT_THRESHOLDS: tuple[Threshold, ...] = (
    Threshold("T6", "groups.*.error_rate", warn=0.01, critical=0.02, title="ошибки LLM (error+cancelled)",
              samples_path="groups.*.calls", min_samples=20),
    Threshold("T1", "groups.*.latency_ms.p95", dims=DIALOG_OPERATIONS, warn=30_000, critical=45_000,
              title="p95 латентности диалоговой операции", samples_path="groups.*.calls", min_samples=20,
              unit="ms"),
    Threshold("T8", "groups.*.schema_pass", warn=0.995, critical=0.99, direction="below",
              title="доля ответов с валидной схемой", samples_path="groups.*.operations", min_samples=20),
    Threshold("C4", "turns.*.cost_p95", warn=2.0, critical=3.0, baseline=True,
              title="p95 стоимости реплики /chat к базе", samples_path="turns.*.turns", min_samples=20, unit="x"),
    Threshold("C12", "totals.budget_ratio", warn=1.0, critical=1.2,
              title="месячный прогноз расходов к лимиту (DAILY_COST_LIMIT_RUB × 30)"),
    Threshold("Q18", "comparison.G2_judge.delta", warn=-0.15, critical=-0.3, direction="below", source="eval",
              title="Δ среднего балла судьи golden к baseline", unit="score"),
    Threshold("P1", "funnel.reach_rate", warn=0.6, critical=0.5, direction="below",
              title="доля поездок, дошедших до маршрута", samples_path="funnel.trips_created", min_samples=10),
    Threshold("Q2", "quality.stage_override", warn=0.05, critical=0.10,
              title="перехват этапа (stage_override)", samples_path="quality.postchecks", min_samples=20),
)

_OVERRIDABLE = {"warn", "critical", "min_samples", "enabled", "dims", "direction"}


def apply_overrides(thresholds, overrides: Mapping[str, Mapping[str, Any]] | None) -> list[Threshold]:
    """Переопределения по имени порога; неизвестные имена и поля — ValueError (опечатка не должна
    молча выключать алерт)."""
    out = list(thresholds)
    by_name = {t.name: i for i, t in enumerate(out)}
    for name, values in (overrides or {}).items():
        if name not in by_name:
            raise ValueError(f"unknown threshold {name!r}")
        if not isinstance(values, Mapping) or set(values) - _OVERRIDABLE:
            raise ValueError(f"threshold {name}: allowed fields {sorted(_OVERRIDABLE)}")
        values = dict(values)
        if "dims" in values:
            values["dims"] = tuple(values["dims"] or ())
        out[by_name[name]] = replace(out[by_name[name]], **values)
    return out


def load_thresholds(*, file_text: str | None = None, env_json: str | Mapping | None = None) -> list[Threshold]:
    """Пороги по умолчанию + файл + env (env важнее файла)."""
    thresholds = list(DEFAULT_THRESHOLDS)
    for raw in (file_text, env_json):
        if raw:
            thresholds = apply_overrides(thresholds, json.loads(raw) if isinstance(raw, str) else raw)
    return thresholds


# ---------- производные метрики ----------

def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def augment(report: Mapping, *, daily_cost_limit_rub: float | None = None) -> dict:
    """Копия отчёта с производными полями: groups[].error_rate, schema_pass, operations; totals.budget_ratio."""
    out = json.loads(json.dumps(report, default=str))
    for g in out.get("groups") or []:
        calls = _num(g.get("calls")) or 0
        bad = (_num(g.get("errors")) or 0) + (_num(g.get("cancelled")) or 0)
        g["error_rate"] = round(bad / calls, 4) if calls else None
        outcomes = g.get("outcomes") or {}
        ops = sum(_num(v) or 0 for v in outcomes.values())
        invalid = sum(_num(outcomes.get(k)) or 0 for k in ("invalid_json", "schema_error"))
        g["operations"] = ops or None
        g["schema_pass"] = round(1 - invalid / ops, 4) if ops else None
    totals = out.setdefault("totals", {})
    run_rate = _num(totals.get("monthly_run_rate_rub"))
    limit = _num(daily_cost_limit_rub)
    totals["budget_ratio"] = round(run_rate / (limit * 30), 4) if run_rate is not None and limit else None
    return out


def resolve(data, path: str) -> Iterator[tuple[str | None, Any]]:
    """(метка группы, значение) по пути; «*» перебирает группы, метка — их key/ключ словаря."""
    items: list[tuple[str | None, Any]] = [(None, data)]
    for part in path.split("."):
        nxt: list[tuple[str | None, Any]] = []
        for label, node in items:
            if part == "*":
                if isinstance(node, list):
                    nxt += [(str(x.get("key")), x) for x in node if isinstance(x, Mapping)]
                elif isinstance(node, Mapping):
                    nxt += [(str(k), v) for k, v in node.items()]
            elif isinstance(node, Mapping) and part in node:
                nxt.append((label, node[part]))
        items = nxt
    return iter(items)


def _lookup(data, path: str, label: str | None):
    for lab, value in resolve(data, path):
        if lab == label:
            return value
    return None


def _breached(value: float, limit: float | None, direction: str) -> bool:
    if limit is None:
        return False
    return value > limit if direction == "above" else value < limit


def evaluate(thresholds, report: Mapping | None, *, baseline: Mapping | None = None,
             eval_report: Mapping | None = None) -> tuple[list[Alert], list[str]]:
    """(сработавшие алерты, пропущенные проверки с причиной). `report` — уже после augment()."""
    alerts, skipped = [], []
    for t in thresholds:
        if not t.enabled:
            continue
        data = eval_report if t.source == "eval" else report
        if data is None:
            skipped.append(f"{t.name}: нет {'отчёта eval_run (--eval-report)' if t.source == 'eval' else 'отчёта'}")
            continue
        if t.baseline and baseline is None:
            skipped.append(f"{t.name}: нет базового отчёта (--baseline)")
            continue
        seen = 0
        for label, raw in resolve(data, t.metric_path):
            if t.dims and label not in t.dims:
                continue
            value = _num(raw)
            if value is None:
                continue
            samples = None
            if t.samples_path:
                samples = _num(_lookup(data, t.samples_path, label)) or 0
                if samples < t.min_samples:
                    continue
            base_value = None
            if t.baseline:
                base_value = _num(_lookup(baseline, t.metric_path, label))
                if not base_value:
                    continue
                value = round(value / base_value, 4)
            seen += 1
            level: Literal["warn", "critical"] | None = ("critical" if _breached(value, t.critical, t.direction)
                     else "warn" if _breached(value, t.warn, t.direction) else None)
            if level:
                alerts.append(Alert(t.name, level, label, value,
                                    t.critical if level == "critical" else t.warn, t.direction, t.title, t.unit,
                                    int(samples) if samples is not None else None, base_value))
        if not seen:
            skipped.append(f"{t.name}: нет данных" + (f" (или выборка < {t.min_samples})" if t.min_samples else ""))
    alerts.sort(key=lambda a: (a.level != "critical", a.name, a.label or ""))
    return alerts, skipped


def status(alerts) -> str:
    return max((a.level for a in alerts), key=LEVELS.index, default="ok")


def format_value(value: float, unit: str) -> str:
    if unit == "ratio":
        return f"{value * 100:.1f}%"
    if unit == "ms":
        return f"{value / 1000:.1f} с"
    if unit == "x":
        return f"{value:.2f}×"
    return f"{value:+.2f}" if unit == "score" else f"{value}"


def format_alert(a: Alert) -> str:
    sign = ">" if a.direction == "above" else "<"
    where = f" [{a.label}]" if a.label else ""
    extra = f", n={a.samples}" if a.samples is not None else ""
    return (f"{a.level.upper()} {a.name} {a.title}{where}: {format_value(a.value, a.unit)} "
            f"{sign} {format_value(a.threshold, a.unit)}{extra}")


__all__ = ["Threshold", "Alert", "DEFAULT_THRESHOLDS", "DIALOG_OPERATIONS", "apply_overrides", "load_thresholds",
           "augment", "resolve", "evaluate", "status", "format_alert", "format_value"]
