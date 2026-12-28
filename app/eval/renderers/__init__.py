"""Рендереры отчёта eval_run: формат → render(report: dict) -> str; файл прогона — report.<формат>.

Новый формат = один модуль в этом пакете с функцией `render(report) -> str`: он находится сам
(имя модуля = имя формата = расширение файла). Служебные модули (`tables`, `document`) — не форматы.
Только stdlib.
"""
from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable

_HELPERS = {"tables", "document"}


Renderer = Callable[[dict], str]
"""Рендерер: словарь report.json → текст файла report.<формат>."""


def _discover() -> dict[str, Renderer]:
    """Модули пакета с функцией `render` (кроме служебных) → {имя модуля: render}, по алфавиту."""
    out: dict[str, Renderer] = {}
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
        if info.name in _HELPERS or info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        if callable(getattr(module, "render", None)):
            out[info.name] = module.render
    return out


RENDERERS: dict[str, Renderer] = _discover()   # {"html": ..., "json": ..., "md": ...}


def render(fmt: str, report: dict) -> str:
    """Отчёт в формате `fmt` ("md" | "html" | "json" | …); неизвестный формат — ValueError.

    >>> render("md", report).startswith("# Golden-прогон")
    True
    """
    try:
        return RENDERERS[fmt](report)
    except KeyError:
        raise ValueError(f"неизвестный формат отчёта {fmt!r}; есть: {', '.join(RENDERERS)}") from None
