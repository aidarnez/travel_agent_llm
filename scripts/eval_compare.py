#!/usr/bin/env python
"""A/B двух моделей (или конфигураций) на одном наборе: pass rate, балл судьи, стоимость, стабильность,
per-scenario win/loss. Подробно — docs/eval.md, раздел «A/B моделей и гейт».

    # сравнить готовые отчёты/baseline (0 вызовов модели, 0 ₽)
    python scripts/eval_compare.py --a eval/baselines/<m1>.json --b eval/runs/<run_id>/report.json \\
        [--format md|json|html] [--out-dir eval/runs] [--policy eval/policy.json]

    # прогнать обе модели (тот же набор, тот же судья) и сравнить; бюджет обязателен
    python scripts/eval_compare.py --run --suite chat_intent --models m1,m2 --budget-rub 20 [--repeats 1]

- Отчёт eval_compare/1 (app/eval/compare.py, метрики — реестр app/eval/metrics.py, группа comparison;
  вёрстка — app/eval/renderers/document.py) пишется в <out-dir>/<id>-cmp/compare.{json,md,html}; в stdout —
  выбранный --format.
- --run: каждая модель — отдельный процесс scripts/eval_run.py (--no-baseline: baseline не перезаписывается)
  в <out-dir>/<id>-cmp/{a,b}/<run_id>/. A получает половину бюджета, B — остаток после фактических трат A;
  eval_run проверяет перед каждым сценарием, что его лимит (max_cost_rub) влезает в остаток, поэтому
  бюджет не превышается. Остановка по бюджету — частичный отчёт сравнения сохраняется, код 2.
- --policy: в отчёт добавляется гейт (app/eval/gate.py) — B против A как baseline; провал блокирующего
  гейта — код 1.

Коды выхода: 0 — сравнение готово; 1 — провален блокирующий гейт (--policy); 2 — ошибка аргументов/отчётов
или остановка по бюджету в --run (частичный отчёт записан).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
EVAL_RUN = ROOT / "scripts" / "eval_run.py"
EXIT_OK, EXIT_GATE, EXIT_CONFIG = 0, 1, 2
# коды scripts/eval_run.py
RUN_OK, RUN_CONFIG, RUN_BUDGET, RUN_JUDGE, RUN_CONTRACT = 0, 2, 3, 4, 5
MAX_BUDGET_RUB = 60.0      # как лимит одного прогона eval_run (MAX_COST_RUB)
MIN_RUN_RUB = 0.01         # меньше — прогон B не запускается (остатка нет)
FORMATS = ("md", "json", "html")


class CompareError(Exception):
    """Ошибка аргументов или отчётов: печатается в stderr, код 2."""


def _ensure_repo_on_path() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def load_report(path: Path) -> dict:
    """report.json / baseline: словарь со scenarios; иначе CompareError."""
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CompareError(f"отчёт не прочитан: {path}: {exc}") from exc
    if not isinstance(report, dict) or not isinstance(report.get("scenarios"), dict):
        raise CompareError(f"не отчёт eval (нет scenarios): {path}")
    return report


# ---------- --run: прогон моделей ----------

RunModel = Callable[[str, float, Path, argparse.Namespace], tuple[int, dict | None, Path | None]]
"""(модель, лимит ₽, каталог) → (код eval_run, report.json | None, путь к нему | None)."""


def find_report(out_dir: Path) -> Path | None:
    """report.json единственного (последнего) прогона в каталоге стороны."""
    found = sorted(Path(out_dir).glob("*/report.json"))
    return found[-1] if found else None


def run_model_subprocess(model: str, cap_rub: float, out_dir: Path, args: argparse.Namespace
                         ) -> tuple[int, dict | None, Path | None]:
    """scripts/eval_run.py для одной модели: тот же набор, судья, повторы; baseline не пишется."""
    cmd = [sys.executable, str(EVAL_RUN), "--suite", args.suite, "--model", model, "--repeats", str(args.repeats),
           "--max-cost-rub", f"{cap_rub:.4f}", "--out-dir", str(out_dir), "--format", "json", "--no-baseline"]
    if args.judge_model:
        cmd += ["--judge-model", args.judge_model]
    print("$ " + " ".join(cmd), file=sys.stderr)
    code = subprocess.run(cmd, stdout=subprocess.DEVNULL, check=False).returncode
    path = find_report(out_dir)
    report = load_report(path) if path else None
    return code, report, path


def spent_rub(report: Mapping[str, Any] | None) -> float:
    """Фактические траты прогона (G3: кандидат + судья)."""
    value = ((report or {}).get("metrics") or {}).get("G3_cost_rub_total")
    return float(value) if isinstance(value, (int, float)) else 0.0


def run_pair(args: argparse.Namespace, cmp_dir: Path, run_model: RunModel = run_model_subprocess
             ) -> tuple[dict, dict, list[Path | None], str | None]:
    """Прогон A, затем B в бюджете: (отчёт A, отчёт B | {}, пути, причина остановки | None).

    A — половина бюджета; B — остаток после фактических трат A. Код 3 eval_run (бюджет) или нехватка
    остатка — остановка; код 2 (конфигурация) — CompareError.
    """
    model_a, model_b = args.models
    reports: list[dict] = []
    paths: list[Path | None] = []
    stop = None
    for name, model in (("a", model_a), ("b", model_b)):
        remaining = round(args.budget_rub - sum(spent_rub(r) for r in reports), 4)
        cap = round(args.budget_rub / 2, 4) if name == "a" else remaining
        if cap < MIN_RUN_RUB:
            stop = f"бюджет: на прогон {name.upper()} ({model}) осталось {remaining:.4f} ₽"
            break
        code, report, path = run_model(model, cap, cmp_dir / name, args)
        if code == RUN_CONFIG or report is None:
            raise CompareError(f"прогон {name.upper()} ({model}) не состоялся: eval_run код {code}")
        reports.append(report)
        paths.append(path)
        if code == RUN_BUDGET:
            stop = f"бюджет: прогон {name.upper()} ({model}) остановлен — {report.get('stopped_reason')}"
            break
        if code in (RUN_JUDGE, RUN_CONTRACT):
            print(f"ВНИМАНИЕ: прогон {name.upper()} завершился с кодом {code} (судья/контракт) — см. отчёт",
                  file=sys.stderr)
    while len(reports) < 2:
        reports.append({})
        paths.append(None)
    return reports[0], reports[1], paths, stop


# ---------- CLI ----------

def _models(value: str) -> list[str]:
    models = [m.strip() for m in value.split(",") if m.strip()]
    if len(models) != 2:
        raise argparse.ArgumentTypeError("нужно ровно две модели: m1,m2")
    return models


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="A/B двух отчётов eval или двух моделей на одном наборе")
    p.add_argument("--a", type=Path, help="отчёт/baseline A (контроль)")
    p.add_argument("--b", type=Path, help="отчёт/baseline B (кандидат)")
    p.add_argument("--run", action="store_true", help="прогнать обе модели через eval_run и сравнить (платно)")
    p.add_argument("--models", type=_models, help="--run: m1,m2 (A — первая)")
    p.add_argument("--suite", default="all", help="--run: набор eval_run (all, chat_intent, regressions, …)")
    p.add_argument("--repeats", type=int, default=1, help="--run: повторов (стабильность при > 1)")
    p.add_argument("--judge-model", help="--run: модель судьи (иначе settings.judge_model; одна на оба прогона)")
    p.add_argument("--budget-rub", type=float, help=f"--run: общий бюджет на оба прогона, ₽ (≤ {MAX_BUDGET_RUB:g})")
    p.add_argument("--format", default="md", choices=FORMATS, help="что печатать в stdout")
    p.add_argument("--out-dir", type=Path, default=ROOT / "eval" / "runs")
    p.add_argument("--policy", type=Path, help="eval/policy.json — добавить гейт B против A")
    return p


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = _parser()
    args = p.parse_args(argv)
    if args.run:
        if args.a or args.b:
            p.error("--run и --a/--b несовместимы")
        if not args.models:
            p.error("--run: нужен --models m1,m2")
        if args.budget_rub is None:
            p.error("--run: нужен --budget-rub")
        if not 0 < args.budget_rub <= MAX_BUDGET_RUB:
            p.error(f"--budget-rub: (0; {MAX_BUDGET_RUB:g}]")
        if not 1 <= args.repeats <= 5:
            p.error("--repeats: 1..5")
    elif not (args.a and args.b):
        p.error("нужны --a и --b (или --run)")
    return args


def write_outputs(report: dict, cmp_dir: Path) -> list[Path]:
    """compare.{json,md,html} в каталог сравнения."""
    from app.eval.renderers import render
    cmp_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for fmt in FORMATS:
        path = cmp_dir / f"compare.{fmt}"
        path.write_text(render(fmt, report), encoding="utf-8")
        paths.append(path)
    return paths


def _rel(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def main(argv: list[str] | None = None, *, run_model: RunModel = run_model_subprocess) -> int:
    _ensure_repo_on_path()
    from app.eval import compare as C
    from app.eval import gate as G
    from app.eval.renderers import render
    args = parse_args(argv)
    cmp_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-cmp"
    cmp_dir = args.out_dir.resolve() / cmp_id
    stop = None
    try:
        policy = G.load_policy(args.policy) if args.policy else None
        if args.run:
            cmp_dir.mkdir(parents=True, exist_ok=True)
            a, b, (a_path, b_path), stop = run_pair(args, cmp_dir, run_model)
        else:
            a, b, a_path, b_path = load_report(args.a), load_report(args.b), args.a, args.b
    except (CompareError, G.PolicyError) as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    report = C.compare(a, b, a_path=_rel(a_path), b_path=_rel(b_path), run_id=cmp_id)
    if args.run:
        report["budget_rub"] = args.budget_rub
        report["spent_rub"] = round(spent_rub(a) + spent_rub(b), 4)
    if stop:
        report["completed"], report["stopped_reason"] = False, stop
    if policy is not None and b:
        report["gate"] = G.evaluate(b, a, policy, report_path=_rel(b_path), baseline_path=_rel(a_path),
                                    policy_path=_rel(args.policy))
    paths = write_outputs(report, cmp_dir)
    print(render(args.format, report), end="")
    print("отчёты: " + ", ".join(str(p) for p in paths), file=sys.stderr)
    if args.run:
        print(f"потрачено {report['spent_rub']:.4f} ₽ из {args.budget_rub:g} ₽", file=sys.stderr)
    if stop:
        print("ОСТАНОВЛЕНО: " + stop, file=sys.stderr)
        return EXIT_CONFIG
    if report.get("gate") and not report["gate"]["passed"]:
        print("ГЕЙТ: провалены " + ", ".join(report["gate"]["blocking_failed"]), file=sys.stderr)
        return EXIT_GATE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
