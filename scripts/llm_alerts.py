"""Алерты по порогам LLM-метрик (app/eval/thresholds.py) — cron 03:20 UTC, после rollup.

    python scripts/llm_alerts.py [--since 1d] [--until D] [--log-dir DIR] [--report PATH] [--baseline PATH]
                                 [--eval-report PATH] [--thresholds PATH] [--webhook URL] [--json]

- Без `--report` строит отчёт сам (`llm_report.py --format json --group-by operation` за `--since`).
- `--baseline` — JSON-отчёт llm_report за эталонный период (для C4 «× базы»); `--eval-report` —
  `eval/runs/<id>/report.json` прогона с `--baseline` (для Q18). Нет файла — проверка пропускается
  и печатается в `skipped`.
- `--webhook` (или `ALERT_WEBHOOK_URL`): POST JSON `{"text": …}` — формат Telegram sendMessage
  (`chat_id` — в query URL). Шлётся, только если есть алерты. Без URL — dry-run: текст только в stdout.
  URL не печатается (в нём токен бота).
- В тексте только имена метрик, группы и числа — никаких текстов пользователей и ответов модели.

Коды выхода: 0 — нет critical (warn допустимы); 1 — есть critical; 2 — ошибка (аргументы, отчёт не построен,
webhook не принял сообщение) — чтобы cron не принял сбой доставки за «всё хорошо».
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.eval import thresholds as th  # noqa: E402  (после sys.path: scripts/ — не пакет)

EXIT_OK, EXIT_CRITICAL, EXIT_ERROR = 0, 1, 2
WEBHOOK_TIMEOUT = 10


class AlertError(Exception):
    pass


def _read_json(path: Path, what: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AlertError(f"{what} не прочитан: {path}: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise AlertError(f"{what}: ожидался JSON-объект: {path}")
    return data


def build_report(log_dir: str, since: str, until: str | None) -> dict:
    import llm_report
    argv = ["--log-dir", log_dir, "--since", since, "--format", "json", "--group-by", "operation"]
    if until:
        argv += ["--until", until]
    out = io.StringIO()
    code = llm_report.main(argv, stdout=out)
    if code not in (llm_report.EXIT_OK, llm_report.EXIT_EMPTY, llm_report.EXIT_STRICT):
        raise AlertError(f"llm_report завершился с кодом {code}")
    return json.loads(out.getvalue())


def check(report: dict, *, thresholds, baseline=None, eval_report=None, daily_cost_limit_rub=None) -> dict:
    """Чистая проверка: {"status", "alerts", "skipped", "period"}."""
    if report.get("group_by", "operation") != "operation":
        raise AlertError(f"отчёт сгруппирован по {report.get('group_by')!r}, нужен operation")
    data = th.augment(report, daily_cost_limit_rub=daily_cost_limit_rub)
    alerts, skipped = th.evaluate(thresholds, data, baseline=baseline, eval_report=eval_report)
    if not daily_cost_limit_rub:
        skipped = ["C12: DAILY_COST_LIMIT_RUB не задан" if s.startswith("C12:") else s for s in skipped]
    no_records = "no records" in (report.get("warnings") or [])
    return {"status": th.status(alerts), "period": report.get("period"), "no_records": no_records,
            "alerts": [a.as_dict() for a in alerts], "lines": [th.format_alert(a) for a in alerts],
            "skipped": skipped}


def message(result: dict) -> str:
    period = result.get("period") or {}
    counts = {lvl: sum(a["level"] == lvl for a in result["alerts"]) for lvl in ("critical", "warn")}
    head = (f"Remanso LLM: {result['status'].upper()} — critical {counts['critical']}, warn {counts['warn']} "
            f"({period.get('from', '?')} — {period.get('to', '?')})")
    lines = [head, *("• " + line for line in result["lines"])]
    if result.get("no_records"):
        lines.append("• в окне нет записей LLM — проверь, что приложение пишет логи")
    return "\n".join(lines)


def send(url: str, text: str) -> int:
    import httpx
    try:
        response = httpx.post(url, json={"text": text}, timeout=WEBHOOK_TIMEOUT)
    except httpx.HTTPError as exc:
        raise AlertError(f"webhook: {type(exc).__name__}") from None
    if response.status_code >= 300:
        raise AlertError(f"webhook: HTTP {response.status_code}")
    return response.status_code


def main(argv=None, *, stdout=None) -> int:
    stdout = stdout or sys.stdout
    p = argparse.ArgumentParser(description="Алерты по порогам LLM-метрик")
    p.add_argument("--since", default="1d")
    p.add_argument("--until")
    p.add_argument("--log-dir", default=os.environ.get("PERF_LOG_DIR") or str(Path.cwd() / "logs"))   # как llm_report
    p.add_argument("--report", type=Path, help="готовый JSON llm_report (иначе строится из логов)")
    p.add_argument("--baseline", type=Path, help="JSON llm_report эталонного периода (C4)")
    p.add_argument("--eval-report", type=Path, help="report.json прогона eval_run с --baseline (Q18)")
    p.add_argument("--thresholds", type=Path, help="JSON с переопределениями порогов")
    p.add_argument("--webhook", help="URL для POST {\"text\": …} (иначе ALERT_WEBHOOK_URL; нет — dry-run)")
    p.add_argument("--json", action="store_true", help="вывод JSON вместо текста")
    args = p.parse_args(argv)

    from app.config import get_settings
    settings = get_settings()
    try:
        path = args.thresholds or (Path(settings.llm_thresholds_path) if settings.llm_thresholds_path else None)
        thresholds = th.load_thresholds(file_text=path.read_text(encoding="utf-8") if path else None,
                                        env_json=settings.llm_thresholds or None)
        report = _read_json(args.report, "отчёт") if args.report else build_report(args.log_dir, args.since, args.until)
        baseline = _read_json(args.baseline, "базовый отчёт") if args.baseline else None
        eval_report = _read_json(args.eval_report, "отчёт eval_run") if args.eval_report else None
        result = check(report, thresholds=thresholds, baseline=baseline, eval_report=eval_report,
                       daily_cost_limit_rub=settings.daily_cost_limit_rub or None)
    except (AlertError, ValueError, OSError) as exc:
        print(f"llm_alerts: {exc}", file=sys.stderr)
        return EXIT_ERROR

    text = message(result)
    webhook = args.webhook or settings.alert_webhook_url
    if result["alerts"] or result["no_records"]:
        if webhook:
            try:
                result["webhook"] = f"sent (HTTP {send(webhook, text)})"
            except AlertError as exc:
                print(f"llm_alerts: {exc}", file=sys.stderr)
                result["webhook"] = "failed"
        else:
            result["webhook"] = "dry-run (webhook не задан)"
    else:
        result["webhook"] = "not needed (нет алертов)"

    if args.json:
        stdout.write(json.dumps({k: v for k, v in result.items() if k != "lines"}, ensure_ascii=False,
                                indent=1) + "\n")
    else:
        stdout.write(text + "\n")
        if result["skipped"]:
            stdout.write("Пропущено: " + "; ".join(result["skipped"]) + "\n")
        stdout.write(f"webhook: {result['webhook']}\n")
    if result["status"] == "critical":
        return EXIT_CRITICAL
    return EXIT_ERROR if result["webhook"] == "failed" else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
