"""Гейт качества по политике `eval/policy.json`: отчёт прогона + baseline → «можно/нельзя» с причинами.

Чистый модуль без IO (кроме `load_policy`). Политика — список гейтов; у каждого ровно одно правило:

- `max_drop_pp`  — падение метрики-доли относительно baseline, п.п.: (base − cur)·100 ≤ порога;
- `max_drop`     — падение метрики относительно baseline (балл судьи): base − cur ≤ порога;
- `max_up_pct`   — рост относительно baseline, %: (cur − base)/base·100 ≤ порога;
- `min_pass_rate` (с `"suite": "regressions"`) — pass rate раздела «Регрессии из инцидентов» ≥ порога;
- `max` / `max_rub` — абсолютный потолок значения метрики (baseline не нужен);
- `min` — абсолютный пол (значение ≥ порога, baseline не нужен), например `route_judge_mean ≥ 3.5`.

Ровно на пороге — pass. Относительные гейты по G1_pass_rate, G2_judge_mean и cost_rub_per_scenario считаются
по **общим** сценариям отчёта и baseline (без известных падений known_failure): прогон `--suite regressions`
честно сравнивается с baseline полного набора. Остальные метрики — по значению отчёта (metric_values или
старые ключи metrics).

Статусы: pass | fail | skip (нет данных: метрики нет в отчёте, baseline не задан, нет общих сценариев).
`blocking: false` — провал виден, но на код выхода не влияет. `strict=True` — skip блокирующего гейта
считается провалом (нечем подтвердить — нельзя), регрессии, которые не запускались, — тоже провал.

`applies_to` (необязательно) — схемы отчётов, к которым гейт применим: "eval_run/2" (точно) или "eval_run"
(любая версия). Гейт, не применимый к схеме отчёта, — skip с причиной и не блокирует даже при `strict`
(golden-метрики G1/G2/G3 в интеграционном отчёте не ищутся). Без `applies_to` — применим ко всем.
`if_present: true` (необязательно, только с metric) — гейт применим, только если значение метрики есть
в отчёте (не None); отчёты без поля (например, course без `--judge` и без route_judge_mean) не блокируются
даже при `strict` (skip: «нет поля»).

Пример::

    policy = load_policy(Path("eval/policy.json"))
    result = evaluate(report, baseline, policy)
    result["exit_code"]   # 0 — можно, 1 — блокирующий гейт провален
"""
from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from app.eval import metrics as M

SCHEMA = "eval_gate/1"
POLICY_VERSION = 1
RELATIVE_RULES = ("max_drop_pp", "max_drop", "max_up_pct")
ABSOLUTE_RULES = ("max", "max_rub", "min")
SUITE_RULES = ("min_pass_rate",)
RULES = RELATIVE_RULES + ABSOLUTE_RULES + SUITE_RULES
GATE_KEYS = frozenset({"id", "metric", "suite", "blocking", "description", "applies_to", "if_present", *RULES})
EXIT_OK, EXIT_BLOCKED, EXIT_CONFIG = 0, 1, 2
PASS, FAIL, SKIP = "pass", "fail", "skip"
# Метрики, которые относительные гейты считают по общим сценариям (поле report["scenarios"][id])
SCENARIO_FIELDS = {"G1_pass_rate": "pass_rate", "G2_judge_mean": "judge", "cost_rub_per_scenario": "cost_rub"}
RULE_TEXT = {"max_drop_pp": "падение ≤ {} п.п.", "max_drop": "падение ≤ {}", "max_up_pct": "рост ≤ {}%",
             "max": "≤ {}", "max_rub": "≤ {} ₽", "min": "≥ {}", "min_pass_rate": "≥ {}"}


class PolicyError(ValueError):
    """Битая политика или неизвестный гейт: код выхода 2."""


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def rule_of(gate: Mapping[str, Any]) -> str:
    """Правило гейта (ровно одно из RULES)."""
    rules = [r for r in RULES if r in gate]
    return rules[0]


def validate_policy(policy: Any) -> list[str]:
    """Ошибки политики ([] — валидна): версия, список гейтов, у каждого id, blocking, ровно одно правило с
    неотрицательным числом и цель (metric; для min_pass_rate — suite="regressions")."""
    if not isinstance(policy, Mapping):
        return ["политика — не объект"]
    errors = []
    if policy.get("version") != POLICY_VERSION:
        errors.append(f"version: ожидается {POLICY_VERSION}, есть {policy.get('version')!r}")
    gates = policy.get("gates")
    if not isinstance(gates, list) or not gates:
        return [*errors, "gates: нужен непустой список"]
    seen: set[str] = set()
    for n, gate in enumerate(gates):
        where = f"gates[{n}]"
        if not isinstance(gate, Mapping):
            errors.append(f"{where}: не объект")
            continue
        gid = gate.get("id")
        if not isinstance(gid, str) or not gid:
            errors.append(f"{where}: нет id")
        elif gid in seen:
            errors.append(f"{where}: повтор id {gid!r}")
        else:
            seen.add(gid)
            where = f"gate {gid}"
        if unknown := sorted(set(gate) - GATE_KEYS):
            errors.append(f"{where}: неизвестные поля {unknown}")
        if not isinstance(gate.get("blocking"), bool):
            errors.append(f"{where}: blocking должен быть true/false")
        applies_to = gate.get("applies_to")
        if applies_to is not None and (not isinstance(applies_to, list) or not applies_to
                                       or not all(isinstance(a, str) and a for a in applies_to)):
            errors.append(f"{where}: applies_to — непустой список схем отчётов, есть {applies_to!r}")
        rules = [r for r in RULES if r in gate]
        if len(rules) != 1:
            errors.append(f"{where}: нужно ровно одно правило из {list(RULES)}, есть {rules}")
            continue
        threshold = gate[rules[0]]
        if not _is_num(threshold) or threshold < 0:
            errors.append(f"{where}: {rules[0]} должен быть числом ≥ 0, есть {threshold!r}")
        if "if_present" in gate and not isinstance(gate["if_present"], bool):
            errors.append(f"{where}: if_present должен быть true/false")
        elif gate.get("if_present") and rules[0] in SUITE_RULES:
            errors.append(f"{where}: if_present — только для гейта с metric")
        if rules[0] in SUITE_RULES:
            if gate.get("suite") != "regressions":
                errors.append(f"{where}: {rules[0]} — только с \"suite\": \"regressions\"")
        elif not isinstance(gate.get("metric"), str) or not gate.get("metric"):
            errors.append(f"{where}: нет metric")
    return errors


def load_policy(path: Path) -> dict:
    """Политика из JSON-файла; нечитаемая или невалидная — PolicyError."""
    try:
        policy = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PolicyError(f"политика не прочитана: {path}: {exc}") from exc
    errors = validate_policy(policy)
    if errors:
        raise PolicyError(f"политика {path} невалидна: " + "; ".join(errors))
    return policy


# ---------- значения ----------

def _kind(report: Mapping[str, Any]) -> str:
    return "integration" if str(report.get("schema") or "").startswith("eval_integration/") else "golden"


def metric_value(report: Mapping[str, Any] | None, name: str) -> Any:
    """Значение метрики отчёта по id реестра или ключу report["metrics"]; нет — None."""
    if not report:
        return None
    for mid, entry in M.values_of(report, M.registry(group=_kind(report))).items():
        if mid == name or entry.get("key") == name:
            return entry.get("value")
    return (report.get("metrics") or {}).get(name)


def _xfail_ids(report: Mapping[str, Any]) -> set[str]:
    reg = report.get("regressions") or {}
    return {str(k.get("scenario")) for k in reg.get("known_failures") or []}


def paired_values(report: Mapping[str, Any], baseline: Mapping[str, Any], name: str
                  ) -> tuple[float | None, float | None, int | None]:
    """(текущее, baseline, общих сценариев) для относительного гейта.

    Метрики SCENARIO_FIELDS — средние по общим сценариям (без known_failure и без сценариев, где у одной из
    сторон нет значения); остальные — значения отчётов целиком (общих сценариев — None).
    """
    field = SCENARIO_FIELDS.get(name)
    cur_sc, base_sc = report.get("scenarios") or {}, baseline.get("scenarios") or {}
    if field is None or not cur_sc or not base_sc:
        return _num(metric_value(report, name)), _num(metric_value(baseline, name)), None
    skip = _xfail_ids(report) | _xfail_ids(baseline)
    pairs = [(cur_sc[s][field], base_sc[s][field]) for s in sorted(set(cur_sc) & set(base_sc) - skip)
             if _is_num(cur_sc[s].get(field)) and _is_num(base_sc[s].get(field))]
    if not pairs:
        return None, None, 0
    return M.mean(c for c, _ in pairs), M.mean(b for _, b in pairs), len(pairs)


def _num(value: Any) -> float | None:
    return float(value) if _is_num(value) else None


# ---------- проверка ----------

def _row(gate: Mapping[str, Any], *, value: float | None = None, base: float | None = None,
         change: float | None = None, status: str, detail: str = "") -> dict[str, Any]:
    rule = rule_of(gate)
    return {"id": gate["id"], "target": gate.get("metric") or f"suite:{gate.get('suite')}", "rule": rule,
            "threshold": gate[rule], "threshold_text": RULE_TEXT[rule].format(gate[rule]),
            "value": value, "baseline": base, "change": change, "status": status,
            "blocking": bool(gate["blocking"]), "detail": detail}


def _relative(gate: Mapping[str, Any], report: Mapping[str, Any], baseline: Mapping[str, Any] | None
              ) -> dict[str, Any]:
    rule, name, threshold = rule_of(gate), gate["metric"], float(gate[rule_of(gate)])
    if baseline is None:
        return _row(gate, value=_num(metric_value(report, name)), status=SKIP, detail="baseline не задан")
    cur, base, common = paired_values(report, baseline, name)
    scope = f"по {common} общим сценариям" if common is not None else "по отчётам целиком"
    if cur is None or base is None:
        why = "нет общих сценариев" if common == 0 else f"нет значения {name} в отчёте или baseline"
        return _row(gate, value=cur, base=base, status=SKIP, detail=why)
    if rule == "max_drop_pp":
        change = round((cur - base) * 100, 6)
        ok, unit = -change <= threshold, " п.п."
    elif rule == "max_drop":
        change = round(cur - base, 6)
        ok, unit = -change <= threshold, ""
    elif base == 0:   # max_up_pct от нуля: 0 → 0 — без изменений, 0 → >0 — рост «бесконечный»
        return _row(gate, value=cur, base=base, change=0.0 if cur <= 0 else None,
                    status=PASS if cur <= 0 else FAIL, detail=f"baseline = 0 {scope}")
    else:   # max_up_pct
        change = round((cur - base) / base * 100, 6)
        ok, unit = change <= threshold, "%"
    return _row(gate, value=cur, base=base, change=change, status=PASS if ok else FAIL,
                detail=f"Δ {change:+.2f}{unit} {scope}")


def _absolute(gate: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    rule = rule_of(gate)
    value = _num(metric_value(report, gate["metric"]))
    if value is None:
        return _row(gate, status=SKIP, detail=f"нет значения {gate['metric']} в отчёте")
    threshold = float(gate[rule])
    ok = round(value, 6) >= threshold if rule == "min" else round(value, 6) <= threshold
    return _row(gate, value=value, status=PASS if ok else FAIL)


def _suite(gate: Mapping[str, Any], report: Mapping[str, Any], *, strict: bool) -> dict[str, Any]:
    reg = report.get("regressions") or {}
    value = _num(reg.get("pass_rate"))
    if not reg or value is None:
        return _row(gate, status=SKIP, detail="в отчёте нет раздела регрессий (нужен --suite regressions)")
    ok = round(value, 6) >= float(gate["min_pass_rate"])
    details = []
    if reg.get("failed"):
        details.append("упали: " + ", ".join(reg["failed"]))
    if reg.get("not_run"):
        details.append("не запускались: " + ", ".join(reg["not_run"]))
        ok = ok and not strict
    return _row(gate, value=value, status=PASS if ok else FAIL, detail="; ".join(details))


def _applies_to(gate: Mapping[str, Any], report: Mapping[str, Any]) -> bool:
    """Совпадает ли схема отчёта с applies_to (без учёта if_present)."""
    targets = gate.get("applies_to")
    if targets is None:
        return True
    schema = str(report.get("schema") or "")
    return bool(schema) and any(schema == t or schema.startswith(t + "/") for t in targets)


def applies(gate: Mapping[str, Any], report: Mapping[str, Any]) -> bool:
    """Применим ли гейт к схеме отчёта: без applies_to — да; иначе схема совпадает с элементом точно
    ("eval_run/2") или по семейству ("eval_run" → любая eval_run/N). Отчёт без схемы — не применим.
    `if_present: true` — дополнительно нужен непустой metric в отчёте."""
    if not _applies_to(gate, report):
        return False
    return not (gate.get("if_present") and metric_value(report, gate["metric"]) is None)


def check_gate(gate: Mapping[str, Any], report: Mapping[str, Any], baseline: Mapping[str, Any] | None, *,
               strict: bool = False) -> dict[str, Any]:
    """Строка результата одного гейта: значение, baseline, изменение, порог, статус, блокирует ли."""
    rule = rule_of(gate)
    if not _applies_to(gate, report):
        row = _row(gate, status=SKIP, detail=f"не применим к отчёту {report.get('schema') or '(без схемы)'} "
                                             f"(applies_to: {', '.join(gate['applies_to'])})")
        row["blocks"] = False
        return row
    if gate.get("if_present") and metric_value(report, gate["metric"]) is None:
        row = _row(gate, status=SKIP,
                   detail=f"нет поля {gate['metric']} в отчёте (гейт — только если поле есть)")
        row["blocks"] = False
        return row
    if rule in RELATIVE_RULES:
        row = _relative(gate, report, baseline)
    elif rule in ABSOLUTE_RULES:
        row = _absolute(gate, report)
    else:
        row = _suite(gate, report, strict=strict)
    if strict and row["status"] == SKIP and row["blocking"]:
        row["status"] = FAIL
        row["detail"] = (row["detail"] + "; " if row["detail"] else "") + "--strict: нет данных — блокирует"
    row["blocks"] = row["blocking"] and row["status"] == FAIL
    return row


def select_gates(policy: Mapping[str, Any], only: Iterable[str] | None) -> list[Mapping[str, Any]]:
    """Гейты политики (все или перечисленные в only, в порядке политики); неизвестный id — PolicyError."""
    gates = list(policy["gates"])
    if only is None:
        return gates
    wanted = [g for g in only if g]
    unknown = sorted(set(wanted) - {g["id"] for g in gates})
    if unknown or not wanted:
        raise PolicyError(f"--only: неизвестные гейты {unknown}; есть {[g['id'] for g in gates]}")
    return [g for g in gates if g["id"] in wanted]


def evaluate(report: Mapping[str, Any], baseline: Mapping[str, Any] | None, policy: Mapping[str, Any], *,
             strict: bool = False, only: Iterable[str] | None = None, report_path: str | None = None,
             baseline_path: str | None = None, policy_path: str | None = None) -> dict[str, Any]:
    """Отчёт eval_gate/1: строки гейтов, итог (passed), код выхода 0/1, провалы блокирующих и предупреждения."""
    errors = validate_policy(policy)
    if errors:
        raise PolicyError("; ".join(errors))
    gates = select_gates(policy, only)
    rows = [check_gate(g, report, baseline, strict=strict) for g in gates]
    blocked = [r["id"] for r in rows if r["blocks"]]
    warnings = [f"{r['id']}: провал неблокирующего гейта ({r['detail'] or r['threshold_text']})"
                for r in rows if r["status"] == FAIL and not r["blocking"]]
    if baseline is None and any(rule_of(g) in RELATIVE_RULES and applies(g, report) for g in gates):
        warnings.append("baseline не задан: относительные гейты пропущены")
    return {"schema": SCHEMA, "report": report_path, "report_run_id": report.get("run_id"),
            "report_schema": report.get("schema"), "suite": report.get("suite"), "model": report.get("model"),
            "baseline": baseline_path, "baseline_run_id": (baseline or {}).get("run_id"),
            "baseline_model": (baseline or {}).get("model"), "policy": policy_path,
            "policy_description": policy.get("description"), "strict": strict, "gates": rows,
            "passed": not blocked, "blocking_failed": blocked, "exit_code": EXIT_BLOCKED if blocked else EXIT_OK,
            "warnings": warnings}
