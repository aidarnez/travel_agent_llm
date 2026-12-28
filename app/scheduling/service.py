"""Adapt persisted single-city trips to the pure scheduling engine."""

import asyncio
import re
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from math import isfinite
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import workspace_versions as versions

from .config import DURATIONS
from .optimizer import build_schedule
from .scheduler import break_key
from .schemas import BreakOverride, Event, Hotel, Point, ScheduleBlock, Ticket, TripScheduleInput, Visit, Warning
from .timeline import trip_clock

VERSION = 1
REVISION_KEY = "_schedule_revision"
VISIT_KINDS = {"place", "activity"}
_GENERIC = re.compile(r"^(?:завтрак|обед|ужин|перерыв|отдых|свободное время)(?:\s+.*)?$", re.I)
_CATEGORY_NAMES = (
    ("large_museum", r"крупный музей|эрмитаж|лувр"),
    ("museum", r"музей|museum|галерея"),
    ("cafe", r"кафе|cafe|кофейн"),
    ("restaurant", r"ресторан|restaurant|food|столовая|бистро"),
    ("architecture", r"архитектур|architecture"),
    ("monument", r"памятник|monument"),
    ("religious", r"собор|храм|церковь|мечеть|religious"),
    ("viewpoint", r"смотровая|viewpoint"),
    ("park", r"парк|park|nature"),
    ("street", r"улица|набережная|walk|street"),
)
_ZONE_NAMES = {
    "казань": "Europe/Moscow",
    "москва": "Europe/Moscow",
    "санкт-петербург": "Europe/Moscow",
    "париж": "Europe/Paris",
}


def revision(trip):
    return versions.fingerprint([dict(trip.meta or {}).get(REVISION_KEY), versions.snapshot(trip)])


def bump(trip):
    trip.meta = {**(trip.meta or {}), REVISION_KEY: uuid4().hex}
    trip.updated_at = datetime.now(UTC)


def number(value, default, low, high):
    try:
        if isinstance(value, bool):
            return default
        parsed = int(value)
        return parsed if low <= parsed <= high else default
    except (ValueError, TypeError, OverflowError):
        return default


def clock(value, default=None):
    try:
        value = time.fromisoformat(value) if isinstance(value, str) else value
        return value.hour * 60 + value.minute if isinstance(value, time) else default
    except ValueError:
        return default


def parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def point(key, row):
    try:
        coordinates = (
            float(row.get("lat", row.get("latitude"))),
            float(row.get("lon", row.get("lng", row.get("longitude")))),
        )
        if not all(isfinite(n) and abs(n) <= bound for n, bound in zip(coordinates, (90, 180), strict=False)):
            coordinates = None
    except (ValueError, TypeError):
        coordinates = None
    return Point(key, coordinates)


def zone_for(trip, meta, brief, hotel, tickets):
    named = (
        meta.get("timezone")
        or brief.get("timezone")
        or (meta.get("hybrid") or {}).get("timezone")
        or hotel.get("timezone")
    )
    if isinstance(named, str):
        try:
            return ZoneInfo(named).key
        except (ValueError, ZoneInfoNotFoundError):
            pass
    coords = point("hotel", hotel).coordinates
    if coords is None:
        coords = next(
            (value for row in trip.items if (value := point("", {"lat": row.lat, "lon": row.lon}).coordinates)), None
        )
    if coords:
        from app.multicity_geo import _zones

        found = _zones().timezone_at(lat=coords[0], lng=coords[1])
        if found:
            return found
    found = _ZONE_NAMES.get((trip.destination or "").split(",")[0].strip().casefold())
    if found:
        return found
    for direction, endpoint in (("outbound", "to"), ("return", "from")):
        ticket = tickets.get(direction) or {}
        stop = ticket.get(endpoint) or {}
        if isinstance(stop, dict) and stop.get("timezone"):
            try:
                return ZoneInfo(stop["timezone"]).key
            except (ValueError, ZoneInfoNotFoundError, TypeError):
                pass
    return "UTC"


def normalize_ticket(row, arrival, warnings, city=None):
    if not row:
        return None
    key = row.get("id") or ("outbound" if arrival else "return")
    endpoint = "to" if arrival else "from"
    raw = row.get("arrival_at" if arrival else "departure_at")
    try:
        if not isinstance(raw, str) or len(raw) < 16:
            raise ValueError("Missing time")
        at = datetime.fromisoformat(raw)
    except ValueError:
        warnings.append(
            Warning("BOOKING_DATE_MISMATCH", 1, "У выбранного билета нет точной даты и времени.", hard=True)
        )
        return None
    stop = row.get(endpoint) or {}
    if not isinstance(stop, dict):
        stop = {"name": stop}
    if at.tzinfo is None and stop.get("timezone"):
        try:
            at = at.replace(tzinfo=ZoneInfo(stop["timezone"]))
        except (ValueError, ZoneInfoNotFoundError, TypeError):
            pass
    terminal = stop.get("station") or stop.get("airport")
    details = {**stop, **terminal} if isinstance(terminal, dict) else stop
    if isinstance(details.get("location"), dict):
        details = {**details, **details["location"]}
    title = details.get("name") or details.get("title") or (terminal if isinstance(terminal, str) else None)
    title = title or row.get("number") or ("Точка прибытия" if arrival else "Точка отправления")
    mode = str(row.get("mode") or row.get("type") or "").lower()
    is_air = mode in ("avia", "air", "flight", "plane")
    source, target = row.get("from"), row.get("to")

    def country(endpoint):
        return (endpoint.get("country_code") or endpoint.get("country")) if isinstance(endpoint, dict) else None

    international = row.get("international") or bool(
        country(source) and country(target) and country(source) != country(target)
    )
    defaults = (
        (75, 180)
        if is_air and international
        else ((40, 120) if is_air else ((15, 45) if mode in ("rail", "train") else (10, 30)))
    )
    explicit = number(row.get("arrival_buffer_min" if arrival else "departure_buffer_min"), None, 0, 1440)
    minimum = defaults[0 if arrival else 1]
    terminal_point = point(f"terminal:{endpoint}:{key}", details)
    if is_air:
        from app.terminals import airport_point

        coords = terminal_point.coordinates
        if coords in (None, (0, 0)):
            coords = airport_point(details, str(title))
        terminal_point = Point(terminal_point.key, coords, airport=True)
    if mode in ("rail", "train") and terminal_point.coordinates in (None, (0, 0)):
        from app.terminals import terminal_point as lookup

        terminal_point = Point(terminal_point.key, lookup(title, city))
    return Ticket(
        str(key),
        str(title),
        terminal_point,
        at,
        max(minimum, explicit or 0),
        explicit is None or explicit < minimum,
        rail=mode in ("rail", "train"),
    )


def normalize_visit(row, timezone, selected_ids=()):
    def local_moment(value):
        if not isinstance(value, str) or "T" not in value:
            return None
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        return moment.astimezone(ZoneInfo(timezone)) if moment.tzinfo else moment

    data = row.data or {}
    category = str(data.get("category") or "").casefold()
    if category not in DURATIONS:
        category = next(
            (name for name, pattern in _CATEGORY_NAMES if re.search(pattern, f"{category} {row.title}", re.I)), category
        )
    interval = data.get("confirmed_interval") or {}
    if not isinstance(interval, dict):
        interval = {}
    if not interval and data.get("booked") and category == "excursion":
        interval = {"start": data.get("starts_at"), "end": data.get("ends_at")}
    first, last = local_moment(interval.get("start")), local_moment(interval.get("end"))
    confirmed_start = clock(first.time() if first else interval.get("start"))
    confirmed_end = clock(last.time() if last else interval.get("end"))
    known_duration = number(data.get("duration_min") or data.get("duration_minutes"), None, 1, 1440)
    duration = known_duration or DURATIONS.get(category, 60)
    if first and last:
        zone = ZoneInfo(timezone)
        first_instant = first.replace(tzinfo=zone) if first.tzinfo is None else first
        last_instant = last.replace(tzinfo=zone) if last.tzinfo is None else last
        seconds = (last_instant.astimezone(UTC) - first_instant.astimezone(UTC)).total_seconds()
        if seconds > 0:
            duration = known_duration = int((seconds + 59) // 60)
    elif confirmed_start is not None and confirmed_end is not None and confirmed_end > confirmed_start:
        duration = known_duration = confirmed_end - confirmed_start
    if "locked_time" in data:
        fixed = clock(data["locked_time"])
    else:
        fixed = clock(row.start_time) if data.get("manual") else None
    if confirmed_start is not None:
        fixed = confirmed_start
    kind = (
        "excursion"
        if confirmed_start is not None or category == "excursion"
        else ("restaurant" if category in ("restaurant", "cafe") else "place")
    )
    preferred = clock(data.get("preferred_time"))
    if "preferred_time" not in data:
        preferred = clock(row.start_time)
    return Visit(
        row.id,
        row.title,
        row.day,
        row.position,
        point(f"visit:{row.id}", {"lat": row.lat, "lon": row.lon}),
        duration,
        kind,
        bool(data.get("locked_day", data.get("locked", False))) or fixed is not None,
        fixed,
        preferred,
        data.get("meal"),
        bool(data.get("manual")),
        data.get("source"),
        first.date() if first else None,
        first.fold if first else 0,
        known_duration is None,
        slot_start=clock(data.get("slot_start")),
        check_in_side=data.get("check_in_side"),
        pending_placement=bool(data.get("pending_placement")) and fixed is None,
        agent_museum=data.get("hybrid_role") == "museum",
        opens=number(data.get("opens_min"), None, 0, 1439),
        closes=number(data.get("closes_min"), None, 0, 1440),
        not_before=number(data.get("opens_min"), min(preferred or 600, 600), 0, 1439),
        agent_meal=bool(data.get("hybrid_role") in ("breakfast", "meal", "dinner") and data.get("meal")),
        selected=bool(data.get("attraction_id") and data["attraction_id"] in selected_ids),
    )


def input_for(trip):
    meta = trip.meta or {}
    brief = meta.get("brief") or {}
    dated_days = (trip.end_date - trip.start_date).days + 1 if trip.start_date and trip.end_date else None
    days = max(
        1,
        dated_days
        or number(brief.get("days"), None, 1, 366)
        or max(
            [
                1,
                *(row.day for row in trip.items),
                *(int(key) for key in (meta.get("day_titles") or {}) if str(key).isdigit()),
            ]
        ),
    )
    raw_hotel = meta.get("hotel_choice") or {}
    hotel = None
    if raw_hotel:
        key = str(raw_hotel.get("id") or "hotel")
        hotel = Hotel(
            key,
            raw_hotel.get("name") or raw_hotel.get("title") or "Отель",
            point(f"hotel:{key}", raw_hotel),
            parse_date(raw_hotel.get("check_in")),
            parse_date(raw_hotel.get("check_out")),
            clock(raw_hotel.get("check_in_time"), 840),
            clock(raw_hotel.get("check_in_latest"), 1440),
            clock(raw_hotel.get("check_out_time"), 720),
            bool(raw_hotel.get("breakfast") or raw_hotel.get("breakfast_included")),
            (raw_hotel["luggage_storage"] if isinstance(raw_hotel.get("luggage_storage"), bool) else None),
            not bool(raw_hotel.get("check_in_time") and raw_hotel.get("check_out_time")),
        )
    tickets = meta.get("ticket_choice") or {}
    warnings = []
    timezone = zone_for(trip, meta, brief, raw_hotel, tickets)
    visits = tuple(
        normalize_visit(row, timezone, brief.get("place_ids") or ())
        for row in trip.items
        if row.kind in VISIT_KINDS
        and not (
            _GENERIC.fullmatch(row.title.strip())
            and not (row.data or {}).get("manual")
            and not row.location_name
            and not (row.data or {}).get("attraction_id")
            and row.lat is None
            and row.lon is None
        )
    )
    # Hybrid form times without an offset came from the traveler. Entries with
    # offsets were copied from booking choices, which can since have been removed.
    manual = {
        side: value
        for side, value in ((meta.get("hybrid") or {}).get("tickets") or {}).items()
        if not tickets.get(side) and isinstance(value, dict) and "offset" not in value
    }
    bounds = ()
    if manual:
        from app.hybrid.personal import trip_bounds

        bounds = tuple(trip_bounds(manual, days))
    changes = {key: BreakOverride(**row) for key, row in (meta.get("schedule_breaks") or {}).items()}
    return TripScheduleInput(
        days,
        visits,
        trip.start_date,
        timezone,
        brief.get("pace") or "moderate",
        normalize_ticket(tickets.get("outbound"), True, warnings, trip.destination),
        normalize_ticket(tickets.get("return"), False, warnings, trip.destination),
        hotel,
        changes,
        (meta.get("schedule_settings") or {}).get("luggage", True),
        city=trip.destination,
        travelers=number(brief.get("travelers"), 1, 1, 60),
        revision=meta.get(REVISION_KEY),
        manual_bounds=bounds,
        blocks=tuple(ScheduleBlock(key, **value) for key, value in (meta.get("schedule_blocks") or {}).items()),
    ), warnings


def iso_at(source, day, minute):
    instant = trip_clock(source, day).instant(minute)
    return instant.isoformat() if instant else None


def encode_event(source, event):
    data = asdict(event)
    data.pop("point")
    data["coordinates"] = list(event.point.coordinates) if event.point and event.point.coordinates else None
    clock = trip_clock(source, event.day)
    data.update(
        start=clock.local_minute(event.start),
        end=clock.local_minute(event.end),
        start_at=iso_at(source, event.day, event.start),
        end_at=iso_at(source, event.day, event.end),
        duration=event.end - event.start,
    )
    return data


def saved_hybrid_day(source, rows, number):
    """Keep a previously unmaterialized day's original clocks and transfer estimates."""
    events, pending = [], []
    wall = trip_clock(source, number)
    for visit in sorted((v for v in source.visits if v.day == number), key=lambda v: v.position):
        row = rows[visit.id]
        start = wall.elapsed(clock(row.start_time), strict=True)
        if start is None:
            pending.append(row.id)
            continue
        leg = (row.data or {}).get("hybrid_leg") or {}
        minutes = leg.get("minutes", 0)
        if minutes and start >= minutes:
            title = "Пешком" if leg.get("mode") == "walk" else "Городской транспорт · оценка"
            events.append(
                Event(
                    f"{number}:transfer:{row.id}",
                    "transfer",
                    number,
                    start - minutes,
                    start,
                    title,
                    estimated=True,
                    distance_km=leg.get("km"),
                )
            )
        events.append(
            Event(
                f"visit:{row.id}",
                visit.kind,
                number,
                start,
                start + visit.duration,
                row.title,
                visit.point,
                visit_id=row.id,
                generated=False,
            )
        )
    lo, hi = source.manual_bounds[number - 1] if source.manual_bounds else (0, 1440)
    return dict(
        day=number,
        events=[encode_event(source, e) for e in events],
        unscheduled=pending,
        available_minutes=max(0, hi - lo),
    )


def apply_result(trip, source, result, warnings=(), *, only_day=None):
    rows = {row.id: row for row in trip.items}
    old_days = {d["day"]: d for d in ((trip.meta or {}).get("schedule") or {}).get("days", [])}
    affected = {only_day} if isinstance(only_day, int) else only_day
    if (
        affected
        and not old_days
        and (trip.meta or {}).get("hybrid")
        and not (source.hotel or source.arrival or source.departure)
    ):
        old_days = {d.number: saved_hybrid_day(source, rows, d.number) for d in result.days if d.number not in affected}
    old_warnings = ((trip.meta or {}).get("schedule") or {}).get("warnings", [])
    data = []
    for day in result.days:
        if affected and day.number not in affected and day.number in old_days:
            data.append(old_days[day.number])
            continue
        clock = trip_clock(source, day.number)
        times = {e.visit_id: clock.local_minute(e.start) for e in day.events if e.visit_id is not None}
        for position, visit in enumerate(day.visits):
            row = rows[visit.id]
            row.day, row.position = day.number, position
            row.data = {
                **(row.data or {}),
                "locked_time": None if visit.locked_time is None else str(time(*divmod(visit.locked_time, 60)))[:5],
                "preferred_time": None
                if visit.preferred_time is None
                else str(time(*divmod(visit.preferred_time, 60)))[:5],
            }
            minute = times.get(visit.id)
            row.start_time = time(*divmod(minute, 60)) if minute is not None else None
        data.append(
            dict(
                day=day.number,
                events=[encode_event(source, event) for event in day.events],
                unscheduled=day.unscheduled,
                available_minutes=day.available,
            )
        )
    serialized_warnings = [
        asdict(w) for w in [*warnings, *result.warnings] if not affected or w.day in affected or w.day not in old_days
    ]
    if affected:
        serialized_warnings.extend(w for w in old_warnings if w["day"] not in affected and w["day"] in old_days)
    titles = dict((trip.meta or {}).get("day_titles") or {})
    for day in data:
        if affected and day["day"] not in affected:
            continue
        key = str(day["day"])
        prefix = f"{trip.destination}: "
        if str(titles.get(key) or "").startswith(prefix):
            first = next((e["title"] for e in day["events"] if e.get("visit_id") is not None), None)
            titles[key] = (prefix + first)[:255] if first else f"День {key}"
    metrics = asdict(result.after)
    if only_day and old_days:
        # A partial edit retains the other days exactly, including their original transfer estimates.
        legs = [e for d in data for e in d["events"] if e["kind"] == "transfer"]
        metrics.update(
            travel_minutes=sum(e["duration"] for e in legs),
            distance_km=None
            if any(e.get("distance_km") is None for e in legs)
            else round(sum(e["distance_km"] for e in legs), 2),
            scheduled_places=sum(e.get("visit_id") is not None for d in data for e in d["events"]),
            unscheduled_places=sum(len(d["unscheduled"]) for d in data),
        )
    trip.meta = {
        **(trip.meta or {}),
        "day_titles": titles,
        "schedule": dict(
            version=VERSION, timezone=source.timezone, days=data, warnings=serialized_warnings, metrics=metrics
        ),
    }


def supported(trip):
    meta = trip.meta or {}
    return not trip.route_revision and len((meta.get("brief") or {}).get("regional_hubs") or []) <= 1


async def recalculate(
    session,
    trip,
    before,
    *,
    mode="reschedule",
    only_day=None,
    edit_ops=None,
    allow_late=False,
    notices=None,
    preserve_order=False,
):
    from app.route_history import record

    trip = await versions.reload_trip(session, trip.id)
    if not supported(trip):
        if "schedule" in (trip.meta or {}):
            trip.meta = {k: v for k, v in trip.meta.items() if k != "schedule"}
            bump(trip)
        await record(session, trip, before)
        if before is not None:
            versions.remember(trip, before)
        return trip
    source, warnings = await asyncio.to_thread(input_for, trip)
    if before and only_day and mode == "reschedule":
        # A deleted generated meal must not reappear as an automatic break.
        remaining = {row.id for row in trip.items}
        changes = dict((trip.meta or {}).get("schedule_breaks") or {})
        for row in before["items"]:
            data = row.get("data") or {}
            meal = data.get("meal")
            if row["id"] not in remaining and data.get("hybrid_role") and meal:
                key = break_key(source, row["day"], meal)
                changes[key] = {"deleted": True}
                source.breaks[key] = BreakOverride(deleted=True)
        if changes:
            trip.meta = {**trip.meta, "schedule_breaks": changes}
    if edit_ops is not None and before and only_day and mode == "reschedule":
        from .edits import reschedule_edit

        days = {only_day} if isinstance(only_day, int) else only_day
        flexible = {
            o["created_id"]
            for o in edit_ops
            if o["action"] == "add" and not o.get("before_id") and not o.get("after_id")
        }
        origin = {x["id"]: x["day"] for x in before["items"]}
        flexible.update(
            o["item_id"]
            for o in edit_ops
            if o["action"] == "move" and not o.get("before_id") and origin.get(o["item_id"]) != o["day"]
        )
        rows = {r.id: dict(id=r.id, day=r.day, title=r.title, kind=r.kind, data=r.data) for r in trip.items}
        result = await asyncio.to_thread(
            reschedule_edit,
            source,
            before,
            rows,
            days,
            flexible,
            operations=edit_ops,
            allow_late=allow_late,
            notices=notices,
        )
    else:
        result = await asyncio.to_thread(build_schedule, source, mode=mode)
        if mode == "reschedule" and not preserve_order and (result.warnings or any(d.unscheduled for d in result.days)):
            from .repair import repair

            result = await asyncio.to_thread(repair, source, result, (trip.meta or {}).get("brief") or {}, only_day)
    apply_result(trip, source, result, warnings, only_day=only_day)
    if before is None or versions.snapshot(trip) != before:
        bump(trip)
    await record(session, trip, before)
    if before is not None:
        versions.remember(trip, before)
    return trip


def reorder_visits(rows, ordered_ids, original_ids, scheduled_ids=None, visible_ids=None):
    editable = sorted(
        (row for row in rows if row.kind in VISIT_KINDS and (scheduled_ids is None or row.id in scheduled_ids)),
        key=lambda row: (row.position, row.id),
    )
    by_id = {row.id: row for row in editable}
    expected = visible_ids if visible_ids is not None else [row.id for row in editable]
    if (
        expected != original_ids
        or set(expected) != by_id.keys()
        or len(ordered_ids) != len(by_id)
        or set(ordered_ids) != by_id.keys()
    ):
        return False
    for item_id, position in zip(ordered_ids, [row.position for row in editable], strict=False):
        by_id[item_id].position = position
    return True


def fixed_time(row, value):
    row.data = {
        **(row.data or {}),
        "locked_time": value.isoformat(timespec="minutes") if value else None,
        "manual": True,
    }
