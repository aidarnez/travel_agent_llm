#!/usr/bin/env python
"""Гейт качества: отчёт прогона + baseline + политика → «можно/нельзя» с причинами и кодом выхода.

    python scripts/eval_gate.py --report <report.json> [--baseline <baseline.json>] [--policy eval/policy.json]
                                [--format md|json] [--strict] [--only G1_drop,regressions]

- Политика — eval/policy.json (правила и пороги — app/eval/gate.py, как менять — docs/eval.md).
- Относительные гейты (max_drop_pp, max_drop, max_up_pct) без --baseline пропускаются (skip);
  абсолютные (max, max_rub) и регрессии (min_pass_rate) baseline не требуют.
- --strict: блокирующий применимый гейт без данных (skip) — провал; регрессии, которые не запускались, — провал.
- Гейт с `applies_to`, не включающим схему отчёта (golden G1/G2/G3 на eval_integration/1), — skip с причиной,
  не блокирует и при --strict.
- --only: проверить только перечисленные гейты (например, в CI integration — regressions,known_failures).
- --report можно дать каталогом прогона (eval/runs/<run_id>/) или каталогом out-dir с одним прогоном.

Коды выхода: 0 — можно; 1 — провален блокирующий гейт; 2 — ошибка конфигурации (битая политика,
нечитаемый отчёт/baseline, неизвестный гейт в --only).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_POLICY = ROOT / "eval" / "policy.json"
EXIT_CONFIG = 2


class GateConfigError(Exception):
    """Нечитаемый отчёт/baseline: код 2."""


def _ensure_repo_on_path() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def resolve_report(path: Path) -> Path:
    """Файл report.json: сам путь, <каталог>/report.json или единственный <каталог>/*/report.json."""
    if path.is_file():
        return path
    if (path / "report.json").is_file():
        return path / "report.json"
    found = sorted(path.glob("*/report.json")) if path.is_dir() else []
    if len(found) == 1:
        return found[0]
    raise GateConfigError(f"report.json не найден (или их несколько: {len(found)}): {path}")


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def load_json(path: Path, what: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateConfigError(f"{what} не прочитан: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise GateConfigError(f"{what} — не объект JSON: {path}")
    return data


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Гейт качества eval по политике: можно/нельзя мержить")
    p.add_argument("--report", type=Path, required=True, help="report.json текущего прогона (или его каталог)")
    p.add_argument("--baseline", type=Path, help="baseline (eval/baselines/<slug>.json) для относительных гейтов")
    p.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    p.add_argument("--format", default="md", choices=("md", "json"))
    p.add_argument("--strict", action="store_true", help="нет данных для блокирующего гейта — провал")
    p.add_argument("--only", help="через запятую: id гейтов политики, которые проверять")
    return p


def main(argv: list[str] | None = None) -> int:
    _ensure_repo_on_path()
    from app.eval import gate as G
    from app.eval.renderers import render
    args = _parser().parse_args(argv)
    try:
        policy = G.load_policy(args.policy)
        report_path = resolve_report(args.report)
        report = load_json(report_path, "отчёт")
        baseline = load_json(args.baseline, "baseline") if args.baseline else None
        result = G.evaluate(report, baseline, policy, strict=args.strict,
                            only=args.only.split(",") if args.only else None, report_path=_rel(report_path),
                            baseline_path=_rel(args.baseline) if args.baseline else None,
                            policy_path=_rel(args.policy))
    except (G.PolicyError, GateConfigError) as exc:
        print(f"ОШИБКА КОНФИГУРАЦИИ ГЕЙТА: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    print(render(args.format, result), end="")
    if result["passed"]:
        print("ГЕЙТ: можно", file=sys.stderr)
    else:
        print("ГЕЙТ: нельзя — " + ", ".join(result["blocking_failed"]), file=sys.stderr)
    return int(result["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
