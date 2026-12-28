"""Регрессии из инцидентов: реестр R1–R10, выбор сценариев `--suite regressions` и блок отчёта.

Сценарий golden (`eval/golden/**`) или интеграционный (`eval/integration/<набор>/*.json`) закрепляет инцидент
полем `regression: "R<n>"` — id из `INCIDENTS`. Интеграционный сценарий может нести `known_failure: "<причина>"`:
баг ещё не исправлен, сценарий запускается, его падение — «известное» (xfail): не валит набор, но видно в
отчёте; неожиданный успех (xpass) — предупреждение «снять known_failure».

Чистый модуль: файлы сценариев читает только `corpus()`; остальное работает со словарями.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# Статусы сценария-регрессии в отчёте
PASS, FAIL, XFAIL, XPASS, NOT_RUN = "pass", "fail", "xfail", "xpass", "not_run"


@dataclass(frozen=True, slots=True)
class Incident:
    """Инцидент проекта: что сломалось, где закреплён (golden/integration) и что проверяет сценарий."""
    title: str
    where: tuple[str, ...]   # golden | integration — какие прогоны обязаны его покрывать
    checks: str              # что проверяет сценарий (колонка «что проверяет» отчёта)


INCIDENTS: dict[str, Incident] = {
    "R1": Incident("Дубли мест между днями (V5)", ("golden", "integration"),
                   "V5=True: место не повторяется в разных днях маршрута"),
    "R2": Incident("Веб-поиск 400 из-за reasoning.effort=none у gpt-6.1-sol", ("integration",),
                   "400 от polza → fallback без падения, карточек с выдуманными координатами нет"),
    "R3": Incident("ReadTimeout веб-поиска (14 с)", ("integration",),
                   "таймаут → fallback, понятное сообщение, повтор делает новый запрос"),
    "R4": Incident("«Мы будем с ребёнком» классифицируется как answer, а не plan", ("golden",),
                   "chat_intent: intent=plan (живой LLM)"),
    "R5": Incident("Выдуманные id билетов/отелей (V8)", ("golden", "integration"),
                   "чужие id отбрасываются, V8 их фиксирует, маршрут цел"),
    "R6": Incident("Пустой trip от модели удалял маршрут", ("golden", "integration"),
                   "пустой план → отказ, старый маршрут в БД цел"),
    "R7": Incident("assemble_data: изолированное место делает день из одного пункта", ("integration",),
                   "V3 pass: в каждом дне ≥ 2 пунктов"),
    "R8": Incident("apply_plan стирает даты поездки, если план без дат", ("integration",),
                   "trips.start_date/end_date из брифа сохраняются"),
    "R9": Incident("meta.brief с устаревшими датами после PATCH /trips", ("integration",),
                   "PATCH /trips обновляет meta.brief.start_date/end_date"),
    "R10": Incident("Single-flight/кэш: параллельные запросы дублируют MCP", ("integration",),
                    "N параллельных booking-search → один вызов MCP на ключ"),
    "R11": Incident("Предложения после сборки маршрута", ("integration",),
                    "показ билетов, ссылки на оформление, влияние выбранной дороги и отеля на расписание"),
    "R13": Incident("Повторное сохранение места", ("integration",),
                    "повтор без нового времени в тот же день отклонён, маршрут сохранён"),
}


def is_incident(value: Any) -> bool:
    """`regression` сценария — id из реестра (R1…R10)."""
    return isinstance(value, str) and value in INCIDENTS


def validate(scenario: Mapping[str, Any], *, known_failure: bool = False) -> list[str]:
    """Ошибки полей `regression` (null или id инцидента) и `known_failure` (null или непустая причина;
    только у сценария-регрессии). known_failure=False — поле недопустимо (golden)."""
    errors = []
    reg = scenario.get("regression")
    if reg is not None and not is_incident(reg):
        errors.append(f"regression: null или id инцидента из {list(INCIDENTS)}")
    if "known_failure" in scenario:
        kf = scenario["known_failure"]
        if not known_failure:
            errors.append("known_failure: не поддерживается в этом наборе")
        elif kf is not None and not (isinstance(kf, str) and kf.strip()):
            errors.append("known_failure: null или причина (непустая строка)")
        elif kf and reg is None:
            errors.append("known_failure: только у сценария с regression")
    return errors


def select(scenarios: Iterable[Mapping[str, Any]]) -> list[Any]:
    """Сценарии с непустым `regression` (селектор `--suite regressions`), порядок сохраняется."""
    return [s for s in scenarios if s.get("regression")]


def corpus() -> list[dict]:
    """Все сценарии-регрессии репозитория: [{kind, suite, id, regression, known_failure}] (golden + integration)."""
    from app.eval import golden, integration
    out = [{"kind": "golden", "suite": s.get("operation"), "id": s.get("id"), "regression": s["regression"],
            "known_failure": None} for s in select(golden.load_scenarios())]
    for suite in integration.suites():
        out += [{"kind": "integration", "suite": suite, "id": s.get("id"), "regression": s["regression"],
                 "known_failure": s.get("known_failure")} for s in select(integration.load_scenarios(suite))]
    return out


def coverage(entries: Iterable[Mapping[str, Any]]) -> dict:
    """Покрытие реестра: covered/missing — инциденты со сценарием и без; known — доля покрытых;
    gaps — инциденты, у которых нет сценария в обязательном прогоне (Incident.where)."""
    entries = list(entries)
    covered = {e["regression"] for e in entries if is_incident(e.get("regression"))}
    kinds = {(e["regression"], e.get("kind")) for e in entries}
    gaps = [f"{rid}:{kind}" for rid, inc in INCIDENTS.items() for kind in inc.where if (rid, kind) not in kinds]
    return {"incidents": len(INCIDENTS), "covered": [r for r in INCIDENTS if r in covered],
            "missing": [r for r in INCIDENTS if r not in covered], "gaps": gaps,
            "known": round(len(covered) / len(INCIDENTS), 4) if INCIDENTS else None}


def status(result: Mapping[str, Any] | None, known_failure: Any = None) -> str:
    """pass | fail | xfail (известное падение) | xpass (known_failure, но прошёл) | not_run."""
    if result is None:
        return NOT_RUN
    if known_failure:
        return XPASS if result.get("pass") else XFAIL
    return PASS if result.get("pass") else FAIL


def is_xfail(result: Mapping[str, Any]) -> bool:
    """Запуск — известное падение: сценарий помечен known_failure и не прошёл."""
    return bool(result.get("known_failure")) and not result.get("pass")


def block(results: Iterable[Mapping[str, Any]], expected: Iterable[Mapping[str, Any]], *,
          kind: str, entries: Iterable[Mapping[str, Any]] | None = None) -> dict | None:
    """report["regressions"]: строки «R-id | сценарий | статус | что проверяет» по сценариям этого прогона.

    results — результаты прогона (первый повтор сценария решает статус, xfail/xpass — по known_failure);
    expected — сценарии-регрессии, которые прогон должен был запустить (выбранный набор): не запущенные —
    not_run и предупреждение; entries — весь корпус (corpus()) для покрытия реестра. Нет ни одной регрессии
    в выбранном наборе — None.
    """
    by_id: dict[str, Mapping[str, Any]] = {}
    for r in results:
        by_id.setdefault(str(r.get("id")), r)
    expected = [e for e in expected if e.get("regression")]
    if not expected:
        return None
    rows: list[dict[str, Any]] = []
    for e in expected:
        rid, sid = str(e["regression"]), str(e["id"])
        inc = INCIDENTS.get(rid)
        rows.append({"regression": rid, "scenario": sid, "kind": kind, "suite": e.get("suite") or e.get("operation"),
                     "status": status(by_id.get(sid), e.get("known_failure")),
                     "checks": inc.checks if inc else "—", "title": inc.title if inc else "—",
                     "known_failure": e.get("known_failure") or None})
    rows.sort(key=lambda row: (int(row["regression"][1:]) if row["regression"][1:].isdigit() else 0, row["scenario"]))
    cov = coverage(entries if entries is not None else expected)
    ran = [row for row in rows if row["status"] != NOT_RUN]
    counted = [row for row in ran if row["status"] != XFAIL]
    return {"rows": rows, "count": len(ran),
            "pass_rate": round(sum(row["status"] in (PASS, XPASS) for row in counted) / len(counted), 4)
            if counted else None,
            "not_run": [row["scenario"] for row in rows if row["status"] == NOT_RUN],
            "known_failures": [{"regression": row["regression"], "scenario": row["scenario"],
                                "reason": row["known_failure"]} for row in rows if row["status"] == XFAIL],
            "xpass": [row["scenario"] for row in rows if row["status"] == XPASS],
            "failed": [row["scenario"] for row in rows if row["status"] == FAIL],
            "coverage": cov}


def warnings(reg: Mapping[str, Any] | None) -> list[str]:
    """Предупреждения отчёта по блоку регрессий: не запускались, известные падения, неожиданный успех."""
    if not reg:
        return []
    out = []
    if reg.get("not_run"):
        out.append(f"регрессии не запускались: {', '.join(reg['not_run'])}")
    if reg.get("known_failures"):
        out.append("известные падения (known_failure): " + ", ".join(
            f"{k['regression']} {k['scenario']}" for k in reg["known_failures"]))
    if reg.get("xpass"):
        out.append(f"known_failure прошёл — снять пометку: {', '.join(reg['xpass'])}")
    missing = (reg.get("coverage") or {}).get("missing")
    if missing:
        out.append(f"инциденты без сценария: {', '.join(missing)}")
    return out
