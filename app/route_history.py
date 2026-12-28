"""Immutable route revisions. Writers hold the trip row lock until commit."""

from sqlalchemy import select

from app import workspace_versions as versions
from app.models import TripVersion

# Do not copy search results, chat cards, undo payloads or unrelated user state.
ROUTE_KEYS = {
    "brief",
    "stage",
    "day_titles",
    "schedule",
    "schedule_settings",
    "schedule_breaks",
    "schedule_blocks",
    "timezone",
    "ticket_choice",
    "hotel_choice",
    "route_source",
    "route_template_id",
}


def project(data):
    return {**data, "meta": {k: v for k, v in data["meta"].items() if k in ROUTE_KEYS}}


def capture(trip):
    return project(versions.snapshot(trip))


def short(value, limit=38):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def describe(old, new):
    """Show the direct change before any downstream shifts in start times."""
    a, b = old["meta"], new["meta"]
    for key, label in (("hotel_choice", "Отель"), ("ticket_choice", "Билет")):
        x, y = a.get(key) or {}, b.get(key) or {}
        if x == y:
            continue
        if key == "ticket_choice":
            direction = next((k for k in ("outbound", "return") if x.get(k) != y.get(k)), None)
            if not direction:
                continue
            label += " туда" if direction == "outbound" else " обратно"
            x, y = x.get(direction) or {}, y.get(direction) or {}

        def title(row, label=label):
            return short(row.get("name") or row.get("number") or row.get("carrier") or label)

        if not y:
            return f"{label} · убран из плана ({title(x)})"
        if x and x.get("id") == y.get("id") and x.get("booked") != y.get("booked"):
            status = "отмечено как забронированное" if y.get("booked") else "снята отметка о брони"
            return f"{title(y)} · {status}"
        if x and title(x) != title(y):
            return f"{label} · {title(x)} → {title(y)}"
        return f"{label} · {title(y)}"

    if old.get("destination") != new.get("destination"):
        return f"Направление · {short(new.get('destination') or 'не выбрано')}"
    if any(old.get(k) != new.get(k) for k in ("start_date", "end_date")):
        dates = [v for v in (new.get("start_date"), new.get("end_date")) if v]
        return "Даты · " + (" — ".join(dates) or "без точных дат")
    if a.get("schedule_settings") != b.get("schedule_settings"):
        return "Хранение багажа " + (
            "включено" if (b.get("schedule_settings") or {}).get("luggage", True) else "отключено"
        )
    old_blocks, new_blocks = a.get("schedule_blocks") or {}, b.get("schedule_blocks") or {}
    for key, block in new_blocks.items():
        if block != old_blocks.get(key):
            stamp = block["start"]
            return (
                f"{short(block['title'])} · день {block['day']}, "
                f"{stamp // 60:02}:{stamp % 60:02}, {block['duration']} мин"
            )
    for key in old_blocks.keys() - new_blocks.keys():
        return f"{short(old_blocks[key]['title'])} · блок удалён"
    for key, value in (b.get("schedule_breaks") or {}).items():
        if value == (a.get("schedule_breaks") or {}).get(key):
            continue
        event = next((e for d in (a.get("schedule") or {}).get("days", []) for e in d["events"] if e["id"] == key), {})
        name = short(event.get("title") or "Перерыв")
        if value.get("deleted"):
            return f"{name} · убран из расписания"
        start = value.get("start")
        if isinstance(start, int):
            return f"{name} · {start // 60:02}:{start % 60:02}, {value.get('duration')} мин"

    prev = {x["id"]: x for x in old["items"]}
    curr = {x["id"]: x for x in new["items"]}
    added = [x for i, x in curr.items() if i not in prev]
    removed = [x for i, x in prev.items() if i not in curr]
    if added and removed:
        if len(added) == len(removed) == 1:
            return f"{short(removed[0]['title'])} → {short(added[0]['title'])}"
        return f"Перестроен маршрут · добавлено {len(added)}, убрано {len(removed)}"
    if added or removed:
        rows = added or removed
        action = "Добавлено" if added else "Удалено"
        extra = f" и ещё {len(rows) - 1}" if len(rows) > 1 else ""
        return f"{action} · {short(rows[0]['title'])}{extra} · день {rows[0]['day']}"
    for i, row in curr.items():
        prior = prev[i]
        name = short(row["title"])
        if prior["title"] != row["title"]:
            return f"{short(prior['title'])} → {name}"
        if prior["day"] != row["day"]:
            return f"{name} · день {prior['day']} → {row['day']}"

    if list(prev) != list(curr):
        # Prefer the largest displacement over incidental one-slot shifts.
        ranks = {key: i for i, key in enumerate(prev)}
        ids = list(curr)
        _, key = max(enumerate(ids), key=lambda pair: abs(ranks[pair[1]] - pair[0]))
        day = curr[key]["day"]
        same = [i for i in ids if curr[i]["day"] == day]
        old_rank = 1 + sum(ranks[i] < ranks[key] for i in same)
        return f"День {day} · {short(curr[key]['title'])} · позиция {old_rank} → {same.index(key) + 1}"

    for i, row in curr.items():
        x, y = prev[i].get("data") or {}, row.get("data") or {}
        name = short(row["title"])
        if x.get("locked_day", x.get("locked")) != y.get("locked_day", y.get("locked")):
            return name + (" · день закреплён" if y.get("locked_day", y.get("locked")) else " · день откреплён")
        for key, label in (("locked_time", "закреплено"), ("preferred_time", "начало")):
            if x.get(key) != y.get(key):
                return f"{name} · {label} {y[key]}" if y.get(key) else f"{name} · время автоматически"
        if x.get("duration_min") != y.get("duration_min") and y.get("duration_min"):
            return f"{name} · длительность {y['duration_min']} мин"
    brief = b.get("brief") or {}
    for key, label in (("pace", "Темп"), ("travelers", "Путешественников"), ("days", "Дней")):
        if brief.get(key) != (a.get("brief") or {}).get(key):
            v = brief.get(key) or "по умолчанию"
            v = {
                "packed": "насыщенный",
                "active": "насыщенный",
                "relaxed": "без спешки",
                "moderate": "сбалансированный",
            }.get(str(v), v)
            return f"{label} · {short(v)}"
    for i, row in curr.items():
        if row.get("start_time") != prev[i].get("start_time"):
            return short(row["title"]) + " · " + (row["start_time"][:5] if row.get("start_time") else "без времени")
    return "Обновлены параметры поездки" if a.get("brief") != b.get("brief") else "Обновлено расписание"


async def latest(session, trip_id):
    return (
        await session.execute(
            select(TripVersion.number, TripVersion.digest)
            .where(TripVersion.trip_id == trip_id)
            .order_by(TripVersion.number.desc())
            .limit(1)
        )
    ).first()


async def record(session, trip, before, label=None):
    if trip.route_revision:
        return
    old = project(before) if before is not None else None
    new = capture(trip)
    if old == new:
        return
    with session.no_autoflush:
        head = await latest(session, trip.id)
    number, digest = head if head else (0, None)

    def append(data, summary):
        nonlocal number, digest
        value = versions.fingerprint(data)
        if value == digest:
            return
        number += 1
        digest = value
        session.add(TripVersion(trip_id=trip.id, number=number, snapshot=data, summary=summary, digest=value))

    if old is not None:
        append(old, "Исходный маршрут" if not head else "Состояние перед изменением")
    if old and label and label.startswith(("Оптимизирован", "Маршрут оптимизирован", "Отменено последнее")):
        label = ("Отмена" if label.startswith("Отменено") else "Оптимизация") + " · " + describe(old, new)
    append(new, label or (describe(old, new) if old and number else "Маршрут создан"))


async def restore(session, trip, target, label):
    before = versions.snapshot(trip)
    extras = {k: v for k, v in before["meta"].items() if k not in ROUTE_KEYS}
    await versions.restore(session, trip, {**target, "meta": {**extras, **target["meta"]}})
    trip = await versions.reload_trip(session, trip.id)
    from app.scheduling.service import bump

    bump(trip)
    await record(session, trip, before, label)
    versions.remember(trip, before)
    return trip


def preview(data):
    meta = data["meta"]
    hotel = meta.get("hotel_choice") or {}
    tickets = meta.get("ticket_choice") or {}
    return {
        "start": data.get("start_date"),
        "end": data.get("end_date"),
        "hotel": hotel.get("name"),
        "tickets": [
            dict(
                direction=k,
                number=v.get("number"),
                carrier=v.get("carrier"),
                departure=v.get("departure_at"),
                arrival=v.get("arrival_at"),
            )
            for k, v in tickets.items()
            if isinstance(v, dict)
        ],
        "days": [
            {
                "day": d["day"],
                "events": [
                    {"title": e["title"], "start": e["start"], "end": e["end"]}
                    for e in d["events"]
                    if e["kind"] != "transfer"
                ],
            }
            for d in (meta.get("schedule") or {}).get("days", [])
        ],
        "items": [{"day": x["day"], "title": x["title"], "time": x.get("start_time")} for x in data["items"]],
    }
