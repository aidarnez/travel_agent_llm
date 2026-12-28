"""Общие таблицы для отчётов: markdown (eval_run, llm_report) и HTML. Только stdlib."""
from __future__ import annotations

import html
import re
from collections.abc import Iterable, Sequence


def escape(text) -> str:
    """HTML-экранирование значения ячейки/текста."""
    return html.escape("" if text is None else str(text), quote=True)


_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def inline_html(text) -> str:
    """Мини-разметка ячеек (та же, что в markdown): `код` и **жирный** → HTML; остальное экранируется."""
    out = escape(text)
    out = _CODE.sub(lambda m: f"<code>{m.group(1)}</code>", out)
    return _BOLD.sub(lambda m: f"<strong>{m.group(1)}</strong>", out)


def _md_cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def markdown_table(header: Sequence, rows: Iterable[Sequence]) -> list[str]:
    """Строки markdown-таблицы: заголовок, разделитель, строки. `|` в ячейках экранируется."""
    lines = ["| " + " | ".join(_md_cell(h) for h in header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(_md_cell(c) for c in row) + " |" for row in rows]
    return lines


def html_table(header: Sequence, rows: Iterable[Sequence], *, css_class: str = "") -> str:
    cls = f' class="{escape(css_class)}"' if css_class else ""
    head = "".join(f"<th>{inline_html(h)}</th>" for h in header)
    body = "".join("<tr>" + "".join(f"<td>{inline_html(c)}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table{cls}><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
