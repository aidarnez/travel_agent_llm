"""Детерминированная нормализация плана: одно место — один день (V5).

Чистые функции без БД и LLM. Повтор места в последующих днях удаляется, первое вхождение остаётся.
Не дедуплицируются пункты, которые V5 не считает местами (`app.eval.validators.repeatable_slot` —
одно правило на нормализацию и валидатор): переезды, жильё, заметки и слоты дня без заведения —
«Обед», «Ужин в центре», «Свободное время» без location_name и attraction_id. Удалять их из второго
и следующих дней значит менять темп и содержание поездки. «Обед в ресторане X» — место.
"""
from collections.abc import Iterable, Mapping
from datetime import time

from app.eval.validators import repeatable_slot

MIN_ITEMS = 2
REFILL_MINUTES = 60
LATEST_START = 21 * 60


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def title_key(title) -> str:
    return " ".join(str(title or "").split()).casefold()


def _keys(item) -> list[str]:
    keys = []
    if _get(item, "attraction_id"):
        keys.append("id:" + str(_get(item, "attraction_id")))
    if title_key(_get(item, "title")):
        keys.append("t:" + title_key(_get(item, "title")))
    return keys


def _minutes(value: time | None) -> int | None:
    return value.hour * 60 + value.minute if isinstance(value, time) else None


def _next_start(items) -> time | None:
    """Сразу после последнего пункта с временем; без времени в дне или поздно — None."""
    ends = [_minutes(i.start_time) + (i.duration_minutes or REFILL_MINUTES)
            for i in items if _minutes(i.start_time) is not None]
    if not ends or max(ends) > LATEST_START:
        return None
    end = max(ends)
    return time(end // 60, end % 60)


def _coord(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _refill_item(candidate, start: time | None):
    from app.agent import PlanItem
    title = str(_get(candidate, "title") or _get(candidate, "name") or "").strip()[:255]
    lat, lon = _coord(_get(candidate, "lat")), _coord(_get(candidate, "lon"))
    ident = _get(candidate, "attraction_id") or _get(candidate, "catalog_id")
    return PlanItem(kind="place", category="sight", title=title, location_name=title,
                    description=_get(candidate, "description") or None, start_time=start,
                    duration_minutes=REFILL_MINUTES,
                    lat=lat if lon is not None else None, lon=lon if lat is not None else None,
                    attraction_id=str(ident) if ident else None)


def dedupe_plan_days(plan, candidates: Iterable = ()):
    """Новый план без повторов мест между днями; исходный не меняется.

    Ключ места — attraction_id (если есть) и нормализованный title: совпадение любого — дубль.
    Повтор внутри одного дня не трогаем (это не V5). Если день после удаления стал короче MIN_ITEMS,
    добираем его неиспользованными кандидатами (идеи, каталог); кандидатов нет — оставляем как есть.
    """
    if plan is None or not getattr(plan, "days", None):
        return plan
    plan = plan.model_copy(deep=True)
    first_day: dict[str, int] = {}
    for index, day in enumerate(plan.days):
        for item in day.items:
            if not repeatable_slot(item):
                for key in _keys(item):
                    first_day.setdefault(key, index)
    shrunk = []
    for index, day in enumerate(plan.days):
        kept = [i for i in day.items
                if repeatable_slot(i) or all(first_day.get(k, index) == index for k in _keys(i))]
        if len(kept) != len(day.items):
            day.items = kept
            shrunk.append(day)
    pool = []
    for candidate in candidates or ():
        keys = _keys({"title": _get(candidate, "title") or _get(candidate, "name"),
                      "attraction_id": _get(candidate, "attraction_id") or _get(candidate, "catalog_id")})
        if keys and keys[-1].startswith("t:") and not any(k in first_day for k in keys):
            pool.append((candidate, keys))
            for k in keys:
                first_day[k] = -1   # кандидат уже взят или занят — второй раз не попадёт
    for day in shrunk:
        while len(day.items) < MIN_ITEMS and pool:
            candidate, _ = pool.pop(0)
            day.items.append(_refill_item(candidate, _next_start(day.items)))
    return plan


def idea_refill_candidates(ideas) -> list[dict]:
    """Идеи из диалога как запас для добора: liked раньше proposed, rejected не используются."""
    rows = []
    for status in ("liked", "proposed"):
        for idea in ideas or ():
            if _get(idea, "status") == status and str(_get(idea, "title") or "").strip():
                rows.append({"title": _get(idea, "title"), "description": _get(idea, "description")})
    return rows
