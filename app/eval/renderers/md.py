"""Markdown-отчёт eval_run: блоки `document.build` → markdown."""
from __future__ import annotations

from app.eval.renderers import document as D
from app.eval.renderers.tables import markdown_table


def render(report: dict) -> str:
    parts = []
    for block in D.build(report):
        if isinstance(block, D.Heading):
            parts.append("#" * block.level + " " + block.text)
        elif isinstance(block, D.Callout):
            parts.append("> " + (block.text if block.kind == "warning" else f"_{block.text}_"))
        elif isinstance(block, D.Table):
            parts.append("\n".join(markdown_table(block.header, block.rows)))
        else:
            parts.append(block.text)
    return "\n\n".join(parts) + "\n"
