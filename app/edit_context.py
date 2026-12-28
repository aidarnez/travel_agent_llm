"""Ground chat edits in committed versions, never in the assistant's prose."""

import re

from sqlalchemy import select

from app import workspace_versions as versions
from app.models import TripVersion

_UNDO = re.compile(
    r"(?:пожалуйста[, ]+)?(?:а теперь |теперь |а )?(?:"
    r"отмени(?:те)? (?:последн(?:юю|ее|ий) )?(?:правку|изменение|действие)|"
    r"верни(?:те)? (?:вс[её] как было|как было|предыдущую версию(?: маршрута)?|маршрут обратно)|"
    r"откати(?: последнее изменение| правку)?|"
    r"верни(?:те)? (?:прежнюю|исходную|предыдущую|старую) (длительность|продолжительность)"
    r"(?: (?:этого )?(?:посещения|визита))?)[. !]*",
    re.I,
)
_CLAIM = re.compile(
    r"\b(?:вернул|восстановил|откатил|добавил|перен[её]с|заменил|убрал|удалил|изменил|"
    r"сдвинул|продлил|увеличил|сократил|поменял|обновил|закрепил|отменил|исправил|перестроил)(?:а|и)?\b|"
    r"\b(?:маршрут|расписание|правка|изменения|время|длительность|посещение|визит|место|план)\s+"
    r"(?:успешно\s+)?(?:изменен|изменён|обновл[её]н|восстановлен|перенес[её]н|добавлен|применен|сохран[её]н|возвращ[её]н|внесен)\w*",
    re.I,
)


def undo_command(message):
    return _UNDO.fullmatch(message.strip())


def safe_answer(reply):
    if _CLAIM.search(reply) or re.match(r"^(?:готово|сделано|выполнено|исправлено)[.! ]", reply.strip(), re.I):
        return "Маршрут остался прежним. Уточните, какое место, день или время нужно изменить."
    return reply


def recent_changes(trip):
    record = (trip.meta or {}).get(versions.KEY) or {}
    previous = record.get("before")
    if not previous or record.get("after") != versions.fingerprint(versions.snapshot(trip)):
        return []
    old = {r.get("id"): r for r in previous["items"]}
    current = {r.id: r for r in trip.items}
    changes = []
    for i, row in current.items():
        was = old.get(i)
        fields = dict(id=i, title=row.title, day=row.day)
        if not was:
            changes.append(dict(fields, added=True))
            continue
        for key, a, b in (
            ("day", was["day"], row.day),
            ("title", was["title"], row.title),
            ("minutes", was["data"].get("duration_min"), row.data.get("duration_min")),
            ("locked_time", was["data"].get("locked_time"), row.data.get("locked_time")),
            ("locked_day", bool(was["data"].get("locked_day")), bool(row.data.get("locked_day"))),
        ):
            if a != b:
                fields["old_" + key] = a
        if len(fields) > 3:
            changes.append(fields)
    for i in old.keys() - current.keys():
        changes.append(dict(title=old[i]["title"], removed=True))
    return changes


async def context(session, trip):
    # Only local trip versions. No chat transcript, booking records or other trips.
    summaries = (
        await session.scalars(
            select(TripVersion.summary)
            .where(TripVersion.trip_id == trip.id)
            .order_by(TripVersion.number.desc())
            .limit(3)
        )
    ).all()
    return dict(last=recent_changes(trip)[:8], summaries=[s[:120] for s in summaries])


def verify(trip, before, operations):
    """Called after flush and a populate_existing read, inside the write transaction."""
    now = {i.id: i for i in trip.items}
    old = {i["id"]: i for i in before["items"]}
    if versions.snapshot(trip)["items"] == before["items"] and not any(o["action"] == "resize" for o in operations):
        return False
    for op in operations:
        action = op["action"]
        row = now.get(op.get("item_id"))
        if action == "resize":
            if trip.meta["brief"]["days"] != op["days"]:
                return False
            continue
        if action in ("remove", "replace") and row is not None:
            return False
        if action == "remove":
            continue
        if action in ("replace", "add"):
            row = now.get(op.get("created_id"))
            if not row or row.id in old or row.title != op["saved_title"] or row.lat is None or row.lon is None:
                return False
        if row is None or row.day != op.get("day", row.day):
            return False
        if op.get("before_id"):
            other = now.get(op["before_id"])
            if not other or row.day != other.day or row.position >= other.position:
                return False
        if op.get("after_id"):
            other = now.get(op["after_id"])
            if not other or row.day != other.day or row.position <= other.position:
                return False
        if action == "duration" and row.data.get("duration_min") != op["minutes"]:
            return False
        if action in ("time", "unlock_time") and row.data.get("locked_time") != op.get("time"):
            return False
        if action == "time" and str(row.start_time)[:5] != op["time"]:
            return False
        if action in ("lock_day", "unlock_day") and bool(row.data.get("locked_day")) != (action == "lock_day"):
            return False
    return True
