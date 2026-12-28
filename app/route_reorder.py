"""Reorder sightseeing stops in one day without moving fixed logistics."""
import re
from datetime import time


class ReorderError(ValueError):
    pass


def _minutes(clock):
    return clock.hour * 60 + clock.minute if clock else None


def _duration(row):
    data = row.data or {}
    category = data.get("category")
    if category not in ("sight", "food", "walk", "move"):
        title = getattr(row, "title", "")
        if row.kind == "transport":
            category = "move"
        elif re.search("завтрак|обед|ужин|кафе|ресторан|бар\\b|кофе|рынок|гастро|дегустац|пекарн|чайхан|столов",
                       title, re.I):
            category = "food"
        elif re.search("прогулк|набережн|парк|улиц|бульвар|сквер|аллея", title, re.I):
            category = "walk"
        else:
            category = "sight"
    value = data.get("duration_min")
    return (value if isinstance(value, int) and 1 <= value <= 1440
            else {"sight":90,"food":60,"walk":60,"move":40}[category])


def reorder_day(rows, ordered_ids, original_ids):
    # Match the frontend: fill missing times using the itinerary's position,
    # then show chronological order. Non-place rows keep their slots.
    rows = sorted(rows, key=lambda x: (x.position, x.id))
    minutes = {}
    clock = 600
    for row in rows:
        value = _minutes(row.start_time)
        if value is not None:
            clock = value
        minutes[row.id] = clock
        duration = _duration(row)
        clock += (duration if duration < 60 else int(duration / 30 + .5) * 30) + 30
    rows.sort(key=lambda x: minutes[x.id])
    editable = [x for x in rows if x.kind in ("place", "activity")]
    current_ids = [x.id for x in editable]
    if current_ids != original_ids or len(ordered_ids) != len(current_ids) or set(ordered_ids) != set(current_ids):
        raise ReorderError("Маршрут изменился. Обновите поездку и попробуйте снова.")
    if ordered_ids == current_ids:
        return
    by_id = {x.id: x for x in editable}
    replacements = iter(by_id[i] for i in ordered_ids)
    planned = []
    end = 0
    for old in rows:
        if old.kind in ("place", "activity"):
            row = next(replacements)
            start = max(minutes[old.id], end)
            end = start + _duration(row)
            if end > 1440:
                raise ReorderError("В новом порядке посещения не помещаются в этот день.")
            planned.append((row, time(start // 60, start % 60)))
        else:
            if old.start_time is not None and end > minutes[old.id]:
                raise ReorderError("Новый порядок пересекается с фиксированной остановкой.")
            if old.start_time is not None:
                end = minutes[old.id] + _duration(old)
            planned.append((old, old.start_time))
    for pos, (row, start) in enumerate(planned):
        row.position = pos
        row.start_time = start
        if row.kind in ("place", "activity"):
            data = dict(row.data or {})
            data.pop("estimated_travel_min", None)
            data.pop("estimated_distance_km", None)
            row.data = data
