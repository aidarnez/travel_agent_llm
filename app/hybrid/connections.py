"""Share booking constraints with the editor without reordering a checked itinerary."""

from dataclasses import replace
from itertools import pairwise

from app.scheduling import service
from app.scheduling.config import pace_for
from app.scheduling.logistics import windows
from app.scheduling.schemas import Day, Event, Metrics, Point, ScheduleResult, Visit
from app.scheduling.timeline import trip_clock
from app.scheduling.travel_time import ZERO, estimate

from .personal import InvalidPlan


def leg(a, b):
    return estimate(a, b) if a and b else ZERO


def booking_windows(trip, form):
    source, warnings = service.input_for(trip)
    events = tuple(
        Visit(
            n,
            p["title"],
            p["day"] + 1,
            n,
            Point(str(n), tuple(p["coordinates"]) if p["coordinates"] else None),
            p["duration"],
            locked_time=p["fixed"],
        )
        for n, p in enumerate(form["required"])
        if p["role"] == "event"
    )
    source = replace(
        source, visits=events, timezone=form["brief"].get("timezone") or source.timezone
    )
    slots = {}
    anchors = []
    for j, window in enumerate(windows(source, pace_for(source.pace), leg)):
        warnings.extend(window.warnings)
        clock = trip_clock(source, j + 1)
        lo, hi = form["bounds"][j]
        start, end = window.start_point, window.end_point
        sections = []
        ordered = sorted(window.anchors, key=lambda a: a.start)
        anchors.append(ordered)
        for a in ordered:
            left = clock.local_minute(a.start) if a.start <= clock.length else 1440
            right = clock.local_minute(a.end) if a.end <= clock.length else 1440
            if a.kind != "arrival" and left > lo:
                sections.append((lo, min(left, hi), start, a.point))
            if a.kind == "departure":
                hi = min(hi, left)
                break
            lo = max(lo, right)
            start = a.point
        else:
            if lo < hi:
                sections.append((lo, hi, start, end))
        slots[form["brief"]["calendar"][j]] = sections
    for warning in warnings:
        if warning.hard and warning.code.startswith("HOTEL_"):
            raise InvalidPlan(warning.message)
        form["notices"].append(warning.message)
    form.update(sections=slots, bookings=(source, anchors, warnings))


def publish_schedule(trip, form, days):
    """Persist the exact times from layout, including transfers and hotel stops."""
    source, anchors, warnings = form["bookings"]
    saved = iter(trip.items)
    results = []
    for j, day in enumerate(days, 1):
        clock = trip_clock(source, j)
        events = list(anchors[j - 1])
        visits = []
        for p in day["route"]:
            row = next(saved)
            visit = service.normalize_visit(row, source.timezone)
            visits.append(visit)
            start = clock.elapsed(p["start"], strict=True)
            if start is None or clock.elapsed(p["end"], strict=True) != start + visit.duration:
                raise InvalidPlan("Проверьте время посещения в день перевода часов.")
            if p["travel_min"]:
                events.append(
                    Event(
                        f"{j}:transfer:{row.id}",
                        "transfer",
                        j,
                        start - p["travel_min"],
                        start,
                        p.get("leg_title") or "Пешком",
                        estimated=True,
                        distance_km=p.get("leg_km"),
                    )
                )
            events.append(
                Event(
                    f"visit:{row.id}",
                    visit.kind,
                    j,
                    start,
                    start + visit.duration,
                    row.title,
                    visit.point,
                    visit_id=row.id,
                    generated=False,
                )
            )
            if p.get("exit_min"):
                end = start + visit.duration
                events.append(
                    Event(
                        f"{j}:return:{row.id}",
                        "transfer",
                        j,
                        end,
                        end + p["exit_min"],
                        p["exit_title"],
                        estimated=True,
                        distance_km=p["exit_km"],
                    )
                )
        events.sort(key=lambda a: (a.start, a.end))
        # A direct transfer between reservations can be the only trip on arrival
        # or departure day. No visit exists to carry that leg.
        direct = []
        for a, b in pairwise(events):
            if not a.booking_id or not b.booking_id:
                continue
            transfer = leg(a.point, b.point)
            if transfer.minutes:
                direct.append(
                    Event(
                        f"{j}:transfer:{a.id}>{b.id}",
                        "transfer",
                        j,
                        b.start - transfer.minutes,
                        b.start,
                        transfer.title,
                        estimated=True,
                        distance_km=transfer.km,
                    )
                )
        events.extend(direct)
        events.sort(key=lambda a: (a.start, a.end))
        if any(a.end > b.start for a, b in pairwise(events)):
            raise InvalidPlan("В расписании пересекаются посещения и бронирования.")
        available = sum(max(0, hi - lo) for lo, hi, *_ in form["sections"][day["date"]])
        results.append(Day(j, tuple(visits), events, available=available))
    transfers = [e for d in results for e in d.events if e.kind == "transfer"]
    km = (
        None
        if any(e.distance_km is None for e in transfers)
        else sum(e.distance_km for e in transfers)
    )
    metrics = Metrics(sum(e.end - e.start for e in transfers), km, len(trip.items), 0, 0)
    service.apply_result(trip, source, ScheduleResult(results, warnings, metrics, metrics))
    service.bump(trip)
