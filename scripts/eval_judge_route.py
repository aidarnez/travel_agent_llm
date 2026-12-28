#!/usr/bin/env python
"""LLM-судья итогового маршрута курса (kind=plan, рубрика j2) по course-прогону eval_integration.

    python scripts/eval_judge_route.py --run-dir eval/runs/<run_id> \
        --judge-cache eval/.cache/judge.sqlite3 --max-cost-rub 3
    python scripts/eval_judge_route.py --report eval/runs/<run_id>/report.json [...]

Вход — каталог интеграционного course-прогона (report.json + artifacts.jsonl) или report.json;
artifacts.jsonl ищется рядом с отчётом (или в --artifacts). Для каждого сценария курса с финальным
планом (artifact не пуст) вызывается `app.eval.judge.judge("plan", …)` с контекстом brief + required +
windows из artifacts.jsonl; вердикты кэшируются в sqlite (ключ включает RUBRIC_VERSION=j2). Пишет
`judge_verdicts.json` (по умолчанию в каталог отчёта; --out — файл или каталог) и печатает per-scenario
балл 1–5 + среднее (G2_route / route_judge_mean).

0 вызовов планировщика: только судья через `app.llm_transport.post_chat(label="judge")`. Бюджет
`--max-cost-rub` (по умолчанию 3 ₽) считается по фактической стоимости `Verdict.cost_rub` (usage
провайдера); попадания в кэш бесплатны. Бюджет исчерпан до вызова или превышен после — цикл
останавливается, оставшиеся сценарии пропускаются, код выхода 2. Сбой судьи по сценарию — запись
об ошибке и код 4 (как у eval_run); отчёт при этом пишется. `--report` без artifacts.jsonl работает,
только если в отчёте уже есть вердикты (`eval_integration --judge`).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXIT_OK, EXIT_CONFIG, EXIT_JUDGE = 0, 2, 4
OUT_NAME = "judge_verdicts.json"


class ConfigError(Exception):
    """Ошибка аргументов/входных файлов — печатается в stderr, код 2."""


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Судья итогового маршрута course-прогона (kind=plan, рубрика j2)")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--run-dir", type=Path, help="каталог course-прогона: report.json + artifacts.jsonl")
    source.add_argument("--report", type=Path, help="report.json (artifacts.jsonl ищется рядом)")
    p.add_argument("--artifacts", type=Path, help="artifacts.jsonl явно (иначе рядом с report.json)")
    p.add_argument("--judge-cache", type=Path, default=None,
                   help="sqlite-кэш судьи (по умолчанию eval/.cache/judge.sqlite3)")
    p.add_argument("--max-cost-rub", type=float, default=3.0, help="бюджет судьи, ₽ (по умолчанию 3)")
    p.add_argument("--out", type=Path, default=None,
                   help=f"файл вердиктов или каталог ({OUT_NAME}); по умолчанию — каталог отчёта")
    p.add_argument("--judge-model", default=None, help="модель судьи (иначе settings.judge_model)")
    return p


def _load_dotenv() -> None:
    """Переменные из <корень>/.env, которых ещё нет в окружении (как eval_run; ключ нужен только судье)."""
    path = ROOT / ".env"
    if not path.is_file():
        return
    try:
        from dotenv import dotenv_values
    except ImportError:
        return
    for key, value in dotenv_values(path).items():
        if value is not None:
            os.environ.setdefault(key, value)


def _read_json(path: Path, what: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{what} не прочитан: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{what} — не JSON-объект: {path}")
    return data


def load_artifacts(path: Path) -> dict[str, dict]:
    """artifacts.jsonl → id → запись (битые строки и записи без id пропускаются)."""
    out: dict[str, dict] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"artifacts.jsonl не прочитан: {path}: {exc}") from exc
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("id"):
            out[str(record["id"])] = record
    return out


def _out_path(out: Path | None, report_path: Path) -> Path:
    if out is None:
        return report_path.parent / OUT_NAME
    return out if out.suffix.lower() == ".json" else out / OUT_NAME


def _skipped(scenario: str, reason: str) -> dict[str, Any]:
    return {"scenario": scenario, "status": "skipped", "reason": reason, "total": None, "scores": None,
            "cached": False, "cost_rub": 0.0, "error": None}


def _mean(entries: list[dict]) -> tuple[float | None, int]:
    totals = [float(entry["total"]) for entry in entries
              if isinstance(entry.get("total"), int | float) and not isinstance(entry.get("total"), bool)]
    return (round(sum(totals) / len(totals), 4) if totals else None), len(totals)


def _payload_from_report(report: Mapping[str, Any], report_path: Path) -> dict[str, Any]:
    """Вердикты, уже встроенные в отчёт (eval_integration --judge): свод без вызовов судьи."""
    entries: list[dict[str, Any]] = []
    rows = [sc["route_judge"] for sc in _course(report).values()
            if isinstance(sc.get("route_judge"), Mapping)]
    for sid, sc in _course(report).items():
        row = sc.get("route_judge")
        if isinstance(row, Mapping):
            entries.append({"scenario": sid, "status": "cached" if row.get("cached") else "judged",
                            "reason": None, "total": row.get("total"), "scores": row.get("scores") or {},
                            "cached": bool(row.get("cached")), "cost_rub": row.get("cost_rub"),
                            "error": None, "model": row.get("model"), "rubric": row.get("rubric")})
        elif sc.get("route_judge_error"):
            entries.append({"scenario": sid, "status": "error", "reason": None, "total": None, "scores": None,
                            "cached": False, "cost_rub": None, "error": str(sc["route_judge_error"])})
        else:
            entries.append(_skipped(sid, "нет вердикта в отчёте (прогон без --judge)"))
    mean, judged = _mean(entries)
    errors = sum(1 for entry in entries if entry["status"] == "error")
    from app.eval.judge import RUBRIC_VERSION
    return {"schema": "eval_judge_route/1", "rubric": RUBRIC_VERSION,
            "judge_model": rows[0].get("model") if rows else report.get("judge_model"),
            "route_judge_mean": mean, "scenarios": len(entries), "judged": judged, "verdicts": entries,
            "judge_calls": 0, "cache_hits": sum(1 for e in entries if e["status"] == "cached"),
            "cost_rub": 0.0, "unknown_cost_calls": 0, "errors": errors, "budget_exceeded": False,
            "stop_reason": None, "max_cost_rub": None, "report": str(report_path),
            "report_run_id": report.get("run_id"), "report_schema": report.get("schema")}


def _course(report: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    scenarios = report.get("scenarios")
    if not isinstance(scenarios, Mapping):
        return {}
    return {str(sid): sc for sid, sc in scenarios.items()
            if isinstance(sc, Mapping) and isinstance(sc.get("course"), Mapping)}


def _print_summary(payload: Mapping[str, Any], out_path: Path) -> None:
    for entry in payload.get("verdicts") or []:
        sid = entry.get("scenario")
        status = entry.get("status")
        if status in ("judged", "cached") and entry.get("total") is not None:
            print(f"G2_route {sid}: {float(entry['total']):.3f} "
                  f"({'кэш' if entry.get('cached') else 'судья'})")
        elif status == "error":
            print(f"G2_route {sid}: ОШИБКА СУДЬИ — {entry.get('error')}")
        else:
            print(f"G2_route {sid}: пропущен — {entry.get('reason') or '—'}")
    mean = payload.get("route_judge_mean")
    print(f"G2_route (route_judge_mean): {'—' if mean is None else f'{float(mean):.3f}'} "
          f"по {payload.get('judged', 0)} сценариям; вызовов судьи {payload.get('judge_calls', 0)}, "
          f"из кэша {payload.get('cache_hits', 0)}, потрачено {float(payload.get('cost_rub') or 0):.4f} ₽ "
          f"из {payload.get('max_cost_rub') if payload.get('max_cost_rub') is not None else '—'} ₽")
    if payload.get("stop_reason"):
        print(f"БЮДЖЕТ/СТОП: {payload['stop_reason']}")
    if payload.get("unknown_cost_calls"):
        print(f"ВНИМАНИЕ: {payload['unknown_cost_calls']} вызовов судьи без стоимости — бюджет не подтверждён")
    print(f"вердикты: {out_path}")


def build_payload(report: Mapping[str, Any], report_path: Path, artifacts_path: Path | None, *,
                  model: str, cache_path: Path | None, max_cost_rub: float) -> dict[str, Any]:
    """Посчитать (или взять из отчёта) вердикты; чистый оркестратор без печати и записи."""
    from app.eval import judge as J
    from app.eval import route_judge as RJ
    course = _course(report)
    if not course:
        raise ConfigError(f"в отчёте {report_path} нет сценариев курса (course) — судить нечего")
    artifacts = load_artifacts(artifacts_path) if artifacts_path and artifacts_path.is_file() else None
    if artifacts is None:
        embedded = any(isinstance(sc.get("route_judge"), Mapping) or sc.get("route_judge_error")
                       for sc in course.values())
        if not embedded:
            where = str(artifacts_path) if artifacts_path else "artifacts.jsonl"
            raise ConfigError(f"нет {where} с финальными планами и нет route_judge в отчёте — "
                              f"нужен course-прогон с artifacts.jsonl или report.json после --judge")
        payload = _payload_from_report(report, report_path)
        mean, judged = _mean(payload["verdicts"])
        payload["route_judge_mean"], payload["judged"] = mean, judged
        return payload
    targets: list[Any] = []
    skipped: dict[str, dict[str, Any]] = {}
    for sid in course:
        record = artifacts.get(sid)
        target = RJ.target_from_record(record) if record else None
        if target is not None:
            targets.append(target)
        else:
            reason = "нет финального плана" if record and not record.get("artifact") else "нет записи в artifacts.jsonl"
            skipped[sid] = _skipped(sid, reason)
    outcome = asyncio.run(RJ.judge_targets(targets, model=model, cache_path=cache_path,
                                           max_cost_rub=max_cost_rub))
    by_id = {entry["scenario"]: entry for entry in outcome["verdicts"]}
    entries = [skipped.get(sid) or by_id.get(sid) or _skipped(sid, "сценарий не оценён") for sid in course]
    mean, judged = _mean(entries)
    payload = {**outcome, "verdicts": entries, "route_judge_mean": mean, "judged": judged,
               "scenarios": len(entries), "report": str(report_path),
               "report_run_id": report.get("run_id"), "report_schema": report.get("schema"),
               "rubric": J.RUBRIC_VERSION}
    return payload


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.max_cost_rub >= 0 or args.max_cost_rub != args.max_cost_rub or args.max_cost_rub == float("inf"):
        print("eval_judge_route: --max-cost-rub должен быть конечным числом ≥ 0", file=sys.stderr)
        return EXIT_CONFIG
    _load_dotenv()
    try:
        if args.run_dir:
            run_dir = args.run_dir.resolve()
            report_path = run_dir / "report.json"
            artifacts_path = args.artifacts.resolve() if args.artifacts else run_dir / "artifacts.jsonl"
        else:
            report_path = args.report.resolve()
            artifacts_path = args.artifacts.resolve() if args.artifacts else report_path.parent / "artifacts.jsonl"
        out_path = _out_path(args.out.resolve() if args.out else None, report_path)
        report = _read_json(report_path, "report.json")
        # perf-события судьи — в отдельный каталог рядом с результатом, чтобы не пачкать события прогона
        os.environ.setdefault("PERF_LOG_DIR", str(out_path.parent / "judge-events"))
        from app.config import get_settings
        from app.eval import judge as J
        model = args.judge_model or get_settings().judge_model
        cache_path = (args.judge_cache.resolve() if args.judge_cache else J.DEFAULT_CACHE_PATH)
        payload = build_payload(report, report_path, artifacts_path, model=model, cache_path=cache_path,
                                max_cost_rub=args.max_cost_rub)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_summary(payload, out_path)
    except ConfigError as exc:
        print(f"eval_judge_route: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if payload["budget_exceeded"]:
        return EXIT_CONFIG
    if payload["errors"]:
        return EXIT_JUDGE
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
