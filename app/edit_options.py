"""Preview small counteroffers on the actual scheduler, with no committed route changes."""
import re
from copy import deepcopy
from itertools import islice
from uuid import uuid4

from app import edit_context
from app import workspace_versions as versions
from app.hybrid.preferences import limits
from app.route_edit import apply_operations
from app.route_edit_data import EditError
from app.scheduling import service
from app.scheduling.edits import role

KEY = "_edit_option"
ACCEPT = "Применить вариант"


def choice(text):
    match = re.fullmatch(r"применить вариант(?: №?([1-3]))?[.!]?", text.strip(), re.I)
    return int(match[1] or 1) if match else None


def public(bundle):
    if not bundle or "options" not in bundle:
        return []
    return [dict(token=bundle["token"], number=n, **option["view"])
            for n, option in enumerate(bundle["options"], 1)]


def variants(before, ops):
    items = {r["id"]: r for r in before["items"]}
    brief = before["meta"].get("brief") or {}
    days = max([brief.get("days") if type(brief.get("days")) is int else 1, *(r["day"] for r in items.values())])
    if not ops or any(o["action"] not in ("duration", "add", "move", "time", "replace") for o in ops):
        return
    if limits(brief).get("morning"):
        yield ops, True
    if len(ops) == 1:
        op = ops[0]
        row = items.get(op.get("item_id"))
        if op["action"] in ("add", "move") and not op.get("before_id"):
            day = op["day"]
            for d in (day+1, day-1, day+2, day-2):
                if 1 <= d <= days and (not row or d != row["day"]):
                    yield [dict(op, day=d)], False
        if op["action"] == "time" and not row["start_time"]:
            return
        if op["action"] == "time":
            # Search back towards a known feasible start, without crossing midnight.
            hh, mm = map(int, op["time"].split(":"))
            saved = str(row["start_time"])[:5]
            direction = -1 if saved < op["time"] else 1
            for step in (15, 30, 60, 120, 180, 240, 300, 330, 360, 390, 420, 450, 480):
                hour, minute = divmod(hh*60+mm+direction*step, 60)
                value = f"{hour:02}:{minute:02}"
                if not min(saved, op["time"]) < value < max(saved, op["time"]):
                    break
                yield [dict(op, time=value)], False
            return
        if op["action"] == "duration":
            previous = row["data"].get("duration_min")
            if previous and op["minutes"] > previous+1:
                yield [dict(op, minutes=(previous+op["minutes"])//2)], False
    if len(ops) >= 8:
        return
    targets = {op.get("item_id") for op in ops}
    affected = {op.get("day") or items[op["item_id"]]["day"] for op in ops}
    for row in items.values():
        data = row["data"]
        if (row["day"] not in affected or row["id"] in targets or row["kind"] not in ("place", "activity")
                or role(row) not in ("walk", "museum") or (data.get("duration_min") or 0) < 30
                or any(data.get(k) for k in ("locked", "locked_day", "locked_time", "confirmed_interval",
                                              "manual", "pending_placement"))):
            continue
        if len(ops) == 1 and ops[0]["action"] in ("add", "move") and not ops[0].get("before_id"):
            for day in (row["day"]-1, row["day"]+1):
                if 1 <= day <= days:
                    yield [*ops, dict(action="move", item_id=row["id"], day=day)], False
        if role(row) != "walk":
            continue
        for cut in (15, 30):
            if data["duration_min"]-cut >= 30:
                yield [*ops, dict(action="duration", item_id=row["id"], minutes=data["duration_min"]-cut)], False


def signature(trip):
    # Inserted rows receive fresh sequence IDs after rolling back a preview.
    return versions.fingerprint(sorted((v.day, v.position, v.title, str(v.start_time),
                                        v.data.get("duration_min"), v.lat, v.lon) for v in trip.items))


async def execute(session, trip, before, option, catalog=None):
    from app.routers.trips import edit_conflict

    agent, changed = await apply_operations(session, trip, deepcopy(option["ops"]),
                                             message=option["request"], catalog=catalog)
    if not changed:
        raise EditError(agent.output.reply)
    notes = []
    trip = await service.recalculate(session, trip, before, only_day=agent.edited_days,
                                     edit_ops=agent.edit_operations, allow_late=option["late"], notices=notes)
    trip = await versions.reload_trip(session, trip.id)
    if not edit_context.verify(trip, before, agent.edit_operations) or edit_conflict(before, trip, agent.edited_days):
        raise EditError("Не удалось подтвердить вариант.")
    if option.get("signature") and signature(trip) != option["signature"]:
        raise EditError("Условия поездки изменились.")
    return trip, agent, notes


_FIELDS = {"add": ("name", "day", "before_id", "after_id"), "move": ("item_id", "day", "before_id"),
           "replace": ("item_id", "name"), "time": ("item_id", "time"), "duration": ("item_id", "minutes"),
           "remove": ("item_id",), "lock_day": ("item_id",), "unlock_day": ("item_id",),
           "unlock_time": ("item_id",)}


def clean(agent):
    return [dict(action=o["action"], **{k: o[k] for k in _FIELDS[o["action"]] if k in o})
            for o in agent.edit_operations]


def stamp(row):
    if not row:
        return None
    data = row["data"]
    return dict(day=row["day"], time=str(row["start_time"])[:5] if row["start_time"] else None,
                minutes=data.get("duration_min"), locked=bool(data.get("locked_day", data.get("locked"))),
                fixed=bool(data.get("locked_time")))


def changes(before, trip, operations):
    old = {x["id"]: x for x in before["items"]}
    new = {x["id"]: x for x in versions.snapshot(trip)["items"]}
    targets = {o.get("item_id") for o in operations}
    result = []
    for i in dict.fromkeys([*old, *new]):
        first, last = stamp(old.get(i)), stamp(new.get(i))
        if first == last:
            continue
        row = new.get(i) or old[i]
        result.append(dict(title=row["title"], before=first, after=last, direct=i in targets or i not in old))
    return sorted(result, key=lambda r: (not r["direct"], (r["after"] or r["before"])["day"],
                                         (r["after"] or r["before"])["time"] or "99:99"))


def description(diff):
    lines = []
    for change in diff:
        if not change["direct"]:
            continue
        title, a, b = change["title"], change["before"], change["after"]
        if not b:
            lines.append(f"убрать «{title}» из дня {a['day']}")
            continue
        verb = "добавить" if not a else "перенести" if a["day"] != b["day"] else "оставить"
        when = f"в {b['time']}" if b["time"] else "без времени"
        duration = f" на {b['minutes']} мин" if b["minutes"] else ""
        lines.append(f"{verb} «{title}» в день {b['day']} {when}{duration}")
    return ", ".join(lines) or "изменить порядок посещений"


def pack(before, trip, ops, request, late, notes):
    diff = changes(before, trip, ops)
    if not diff:
        raise EditError("В расписании нет изменений.")
    if late:
        notes = [*notes, "Музей начнётся после 12:00."]
    return dict(ops=ops, request=request, late=late, signature=signature(trip),
                view=dict(summary=description(diff), changes=diff, notes=notes))


def bundle(before, options):
    return dict(options=options, baseline=versions.fingerprint(before), token=uuid4().hex)


def harm(option):
    collateral = [c for c in option["view"]["changes"] if not c["direct"]]
    def minute(x):
        h, m = map(int, (x["time"] or "00:00").split(":"))
        return h*60+m
    shifts = [abs(minute(c["after"])-minute(c["before"])) for c in collateral if c["before"] and c["after"]]
    return (sum(o["action"] == "remove" for o in option["ops"]), len(option["ops"]),
            max(shifts, default=0), sum(shifts), len(collateral))


async def evaluate(session, tid, before, request, candidates, catalog, validate=None):
    """Each preview is rolled back, including version, undo and chat side effects."""
    options = {}
    for ops, late in islice(candidates, 16):
        savepoint = await session.begin_nested()
        try:
            trip = await versions.reload_trip(session, tid)
            trial = dict(ops=ops, request=request, late=late)
            trip, agent, notes = await execute(session, trip, before, trial, catalog)
            if validate and not validate(trip, agent):
                continue
            option = pack(before, trip, ops, request, late, notes)
            options.setdefault(option["signature"], option)
        except EditError:
            continue
        finally:
            await savepoint.rollback()
    if options:
        return bundle(before, sorted(options.values(), key=harm)[:3])


async def preview(session, tid, before, agent, request):
    return await evaluate(session, tid, before, request, variants(before, clean(agent)), agent.edit_catalog)
