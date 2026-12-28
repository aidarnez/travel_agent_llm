"""JSON-отчёт eval_run (report.json): словарь отчёта как есть."""
from __future__ import annotations

import json


def render(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
