"""HTML-отчёт eval_run: блоки `document.build` → один standalone-файл (стили инлайн, без JS и CDN)."""
from __future__ import annotations

from app.eval.renderers import document as D
from app.eval.renderers.tables import escape, html_table, inline_html

STYLE = """
:root { --fg:#1d2433; --muted:#5b6475; --bg:#ffffff; --panel:#f6f7f9; --line:#e3e6eb; --accent:#2f5bd3;
        --warn-bg:#fff6e0; --warn-line:#f0b429; --note-bg:#eef3ff; --note-line:#8aa4f0; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#e6e9ef; --muted:#a2aab8; --bg:#14171c; --panel:#1c2027; --line:#2c323c; --accent:#8fb0ff;
          --warn-bg:#3a2f12; --warn-line:#c9971d; --note-bg:#1b2540; --note-line:#4d68b3; }
}
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font:14px/1.5 -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
main { max-width: 1120px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 22px; margin: 0 0 16px; }
h2 { font-size: 18px; margin: 32px 0 12px; padding-bottom: 6px; border-bottom: 1px solid var(--line); }
h3 { font-size: 15px; margin: 22px 0 8px; color: var(--muted); }
p { margin: 10px 0; }
code { font: 12.5px/1.4 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background: var(--panel);
       border: 1px solid var(--line); border-radius: 4px; padding: 0 4px; }
.callout { border-left: 4px solid var(--warn-line); background: var(--warn-bg); padding: 10px 14px;
           border-radius: 4px; margin: 0 0 18px; }
.callout.note { border-left-color: var(--note-line); background: var(--note-bg); font-style: italic; }
table { border-collapse: collapse; width: 100%; margin: 6px 0 4px; font-variant-numeric: tabular-nums; }
th, td { text-align: left; vertical-align: top; padding: 6px 10px; border-bottom: 1px solid var(--line); }
th { background: var(--panel); font-weight: 600; color: var(--muted); font-size: 12.5px; }
tbody tr:nth-child(even) td { background: color-mix(in srgb, var(--panel) 55%, transparent); }
table.params { width: auto; min-width: 50%; }
table.params td:first-child, table.legend td:first-child, table.metrics td:first-child { white-space: nowrap; }
table.metrics td:nth-child(2), table.metrics td:nth-child(3) { white-space: nowrap; font-weight: 600; }
table.metrics td:nth-child(4), table.legend td:nth-child(2) { color: var(--muted); }
footer { margin-top: 40px; color: var(--muted); font-size: 12px; }
"""


def render(report: dict) -> str:
    body = []
    for block in D.build(report):
        if isinstance(block, D.Heading):
            body.append(f"<h{block.level}>{inline_html(block.text)}</h{block.level}>")
        elif isinstance(block, D.Callout):
            cls = "callout" if block.kind == "warning" else f"callout {escape(block.kind)}"
            body.append(f'<div class="{cls}">{inline_html(block.text)}</div>')
        elif isinstance(block, D.Table):
            body.append(html_table(block.header, block.rows, css_class=block.name))
        else:
            body.append(f"<p>{inline_html(block.text)}</p>")
    title = escape(D.title(report))
    footer = escape(f"{D.tool(report)} · {report.get('schema', '')} · {report.get('created_at', '')}")
    return ("<!DOCTYPE html>\n<html lang=\"ru\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{title}</title>\n<style>{STYLE}</style>\n</head>\n<body>\n<main>\n"
            + "\n".join(body)
            + f"\n<footer>{footer}</footer>\n</main>\n</body>\n</html>\n")
