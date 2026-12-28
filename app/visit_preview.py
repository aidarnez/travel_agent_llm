"""Pure preview using the same edit scheduler as a saved addition. No database writes."""

from copy import deepcopy
from datetime import time
from types import SimpleNamespace

from app import perf, trip_context
from app.route_edit import _snapshot
from app.route_edit_data import EditError, apply_edits
from app.scheduling import service
from app.scheduling.edits import reschedule_edit
from app.scheduling.timeline import trip_clock


def candidate(place, duration=None):
    from app.visit_search import key

    result = deepcopy(place)
    if key(result.get("category")) in ("кафе", "кофейня", "cafe", "coffee"):
        result["visit_minutes"] = 30
    if duration is not None:
        result["visit_minutes"] = duration
    return result


def addition(trip, place, day, after=""):
    operation = dict(action="add", name=place["title"], day=day)
    if after:
        anchor = trip_context.landmark(trip, after, day)
        if not anchor or not any(x.id == anchor.get("id") for x in trip.items):
            raise EditError("Укажите посещение из выбранного дня, после которого добавить место.")
        ordered = sorted((x for x in trip.items if x.day == day), key=lambda x: x.position)
        index = next(i for i, x in enumerate(ordered) if x.id == anchor["id"])
        operation["after_id"] = anchor["id"]
        if index + 1 < len(ordered):
            operation["before_id"] = ordered[index + 1].id
    return operation


def check(trip, before, place, day, after="", *, operation=None, visit_data=None, slot=None):
    """Return feasibility and shifted visits; keep the ORM and its metadata untouched."""
    with perf.span("visit_preview", day=day) as trace:
        try:
            if not service.supported(trip):
                raise EditError("Проверка доступна для поездки в один город.")
            op = deepcopy(operation) if operation is not None else addition(trip, place, day, after)
            updated, _, _ = apply_edits(_snapshot(trip), [op], [place], server_schedule=True)
            items = []
            for number, rows in updated.items():
                for position, row in enumerate(rows):
                    row = deepcopy(row)
                    row.pop("edit_index", None)
                    if row["id"] is None:
                        row["id"] = -1
                        row["data"] = {**row["data"], **(visit_data or {})}
                    row.update(day=number, position=position)
                    if row["start_time"]:
                        row["start_time"] = time.fromisoformat(row["start_time"])
                    items.append(SimpleNamespace(**row))
            draft = SimpleNamespace(
                items=items,
                meta=deepcopy(trip.meta),
                destination=trip.destination,
                start_date=trip.start_date,
                end_date=trip.end_date,
            )
            if slot:
                for field in ("schedule_blocks", "schedule_breaks"):
                    blocks = dict(draft.meta.get(field) or {})
                    blocks.pop(slot.get("id"), None)
                    draft.meta[field] = blocks
            source, warnings = service.input_for(draft)
            op["created_id"] = -1
            rows = {r.id: vars(r) for r in items}
            flexible = {-1} if op["action"] == "add" and not (op.get("before_id") or op.get("after_id")) else set()
            result = reschedule_edit(source, before, rows, {day}, flexible, operations=[op])
            target = next(d for d in result.days if d.number == day)
            event = next((e for e in target.events if e.visit_id == -1), None)
            if event is None or target.unscheduled or any(w.hard for w in (*warnings, *target.warnings)):
                raise EditError("Не удалось подтвердить, что посещение помещается вместе с остальными событиями.")
            old = {r["id"]: r for r in before["items"]}
            wall = trip_clock(source, day)

            def stamp(minute):
                local = wall.local_minute(minute)
                return f"{local // 60:02d}:{local % 60:02d}"

            shifted = [
                e.title
                for e in target.events
                if e.visit_id in old
                and old[e.visit_id]["start_time"]
                and stamp(e.start) != str(old[e.visit_id]["start_time"])[:5]
            ]
            if slot and (
                wall.local_minute(event.start) < slot["start"] or wall.local_minute(event.end) > slot["end"] or shifted
            ):
                raise EditError("Обед с дорогой не помещается в выбранный перерыв без сдвига других посещений.")
            start = stamp(event.start)
            end = stamp(event.end)
            trace["feasible"] = True
            return dict(
                feasible=True,
                start=start,
                end=end,
                shifted=shifted,
                reply=f"«{place['title']}» помещается в день {day}: {start}–{end}."
                + (" Сдвинется время: " + ", ".join(shifted) + "." if shifted else "")
                + " Это предварительный расчёт: дорога ориентировочная, часы работы места не подтверждены."
                + " Маршрут не изменён. Чтобы добавить, напишите «Добавь этот вариант».",
            )
        except (EditError, trip_context.ContextError) as exc:
            trace["feasible"] = False
            return dict(feasible=False, reply=str(exc) + " Маршрут не изменён.")
