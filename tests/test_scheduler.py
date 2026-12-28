from dataclasses import replace
from datetime import date, datetime

import pytest

from app.scheduling import build_schedule
from app.scheduling.scheduler import break_key
from app.scheduling.schemas import BreakOverride, Hotel, Point, Ticket, TripScheduleInput, Visit
from app.scheduling.travel_time import DistanceMatrix, Leg, estimate

START = date(2026, 12, 18)
HOTEL = Point("H", (55.79, 49.12))
TERMINAL = Point("T", (55.78, 49.11))


def visit(i, day=1, *, fixed=None, duration=60, coordinates=(55.79, 49.12)):
    return Visit(i, str(i), day, i, Point(str(i), coordinates), duration, locked_time=fixed)


def run(source, **kwargs):
    result = build_schedule(source, **kwargs)
    expected = sorted(v.id for v in source.visits)
    scheduled = [event.visit_id for day in result.days for event in day.events if event.visit_id is not None]
    missing = [item for day in result.days for item in day.unscheduled]
    assert sorted(scheduled + missing) == expected
    for day in result.days:
        assert all(a.end <= b.start for a, b in zip(day.events, day.events[1:], strict=False))
        for event in day.events:
            if event.visit_id:
                selected = next(v for v in source.visits if v.id == event.visit_id)
                assert event.end - event.start == selected.duration
                if selected.locked_time is not None:
                    from app.scheduling.timeline import trip_clock

                    assert (event.day, trip_clock(source, event.day).local_minute(event.start)) == (
                        selected.day,
                        selected.locked_time,
                    )
                if selected.locked_day:
                    assert event.day == selected.day
    return result


@pytest.mark.parametrize("days", [1, 3, 7])
def test_empty(days):
    result = run(TripScheduleInput(days, ()))
    assert not any(d.events for d in result.days)


def test_fixed_intersection_and_determinism():
    source = TripScheduleInput(1, (visit(1, fixed=600), visit(2, fixed=630)))
    first = run(source)
    assert first == run(source)
    assert first.days[0].unscheduled == [2]
    assert any(w.code == "LOCKED_TIME_CONFLICT" and w.visit_ids == (1, 2) for w in first.warnings)
    flexible = replace(source, visits=(source.visits[0], replace(source.visits[1], locked_time=None)))
    assert next(e for e in run(flexible).days[0].events if e.visit_id == 2).start >= 670


def test_late_night_train_reschedule_then_optimize():
    source = TripScheduleInput(
        3,
        (visit(1), visit(2, 2, fixed=600)),
        start=START,
        timezone="Europe/Moscow",
        arrival=Ticket("train", "Казань", TERMINAL, datetime.fromisoformat("2026-12-18T19:30-00:00"), 15),
    )
    first = run(source)
    assert first.days[0].unscheduled == [1]
    assert not any(e.kind == "breakfast" for e in first.days[0].events)
    improved = run(source, mode="optimize_trip")
    assert improved.improved and improved.after.unscheduled_places == 0
    shifted = run(replace(source, start=date(2026, 12, 20)))
    assert any(w.code == "BOOKING_DATE_MISMATCH" for w in shifted.warnings)


def test_airport_buffer_counts_the_transfer_once():
    source = TripScheduleInput(
        1,
        (visit(1, fixed=630, duration=110),),
        start=START,
        departure=Ticket("air", "Аэропорт", TERMINAL, datetime(2026, 12, 18, 15), 120),
    )
    matrix = DistanceMatrix([source.visits[0].point, TERMINAL], lambda *_: Leg(40, 7, "Транспорт"))
    events = run(source, matrix=matrix).days[0].events
    (transfer,) = [e for e in events if e.kind == "transfer"]
    assert (transfer.start, transfer.end) == (740, 780)


def test_hotel_and_luggage_cancel():
    source = TripScheduleInput(
        3,
        (visit(1), visit(2, 2), visit(3, 3)),
        start=START,
        hotel=Hotel("hotel", "Отель", HOTEL, breakfast=True),
        arrival=Ticket("train", "Казань", TERMINAL, datetime(2026, 12, 18, 8, 30), 15),
        departure=Ticket("back", "Казань", TERMINAL, datetime(2026, 12, 20, 19), 45),
    )
    result = run(source)
    kinds = [[e.kind for e in day.events] for day in result.days]
    assert kinds[0].count("check_in") == 1
    assert kinds[1].index("breakfast") < kinds[1].index("hotel_departure") < kinds[1].index("place")
    assert kinds[1][-1] == "hotel_return"
    assert "check_out" in kinds[2] and "luggage_pickup" in kinds[2] and "hotel_return" not in kinds[2]
    assert not any("luggage" in e.kind for d in run(replace(source, luggage=False)).days for e in d.events)


def test_lunch_exception_and_restaurant():
    source = TripScheduleInput(1, (visit(1), visit(2, fixed=780), visit(3)))
    assert any(e.kind == "lunch" for e in run(source).days[0].events)
    key = break_key(source, 1, "lunch")
    changed = replace(source, breaks={key: BreakOverride(deleted=True)})
    assert not any(e.kind == "lunch" for e in run(changed).days[0].events)
    restaurant = replace(visit(2, fixed=780), kind="restaurant", meal="lunch")
    assert not any(e.kind == "lunch" for e in run(replace(source, visits=(visit(1), restaurant))).days[0].events)


def test_geographic_optimum_and_other_day_is_unchanged():
    visits = (visit(1, 2), visit(3, 2), visit(2, 2), visit(4, 1, fixed=600))
    visits = tuple(replace(v, position=i) for i, v in enumerate(visits))
    times = {"1H": 5, "2H": 20, "3H": 5, "12": 15, "13": 20, "23": 5}
    matrix = DistanceMatrix(
        [v.point for v in visits] + [HOTEL],
        lambda a, b: Leg(times.get("".join(sorted((a.key, b.key))), 0), 0, "Дорога"),
    )
    source = TripScheduleInput(3, visits, hotel=Hotel("hotel", "Отель", HOTEL))
    result = run(source, mode="optimize_day", day=2, matrix=matrix)
    assert (result.before.travel_minutes, result.after.travel_minutes) == (50, 30)
    assert result.days[0] == run(source, matrix=matrix).days[0]
    reordered = tuple(replace(v, position=i) for i, v in enumerate(v for d in result.days for v in d.visits))
    assert not run(replace(source, visits=reordered), mode="optimize_day", day=2, matrix=matrix).improved


def test_unknown_coordinates_cost_time_and_preserve_day():
    a, b = visit(1), visit(2, coordinates=None)
    assert estimate(a.point, a.point).minutes == 0
    assert estimate(a.point, b.point).minutes > 0
    out = run(TripScheduleInput(3, (a, b)), mode="optimize_trip")
    assert out.after.distance_km is None
    assert any(w.code == "MISSING_COORDINATES" and 2 in w.visit_ids for w in out.warnings)
    assert out.days[0].visits[1].id == 2


def test_night_arrival_splits_readiness_and_preserves_dates():
    source = TripScheduleInput(
        3,
        (visit(1, 1), visit(2, 2), visit(3, 3)),
        start=START,
        timezone="Europe/Moscow",
        arrival=Ticket("night", "Вокзал", TERMINAL, datetime.fromisoformat("2026-12-19T00:10+04:00"), 75),
    )
    result = run(source)
    first = next(e for e in result.days[0].events if e.kind == "arrival")
    second = next(e for e in result.days[1].events if e.kind == "arrival")
    assert (first.start, first.end, second.start, second.end) == (1390, 1440, 0, 25)
    assert 1 in result.days[0].unscheduled
    assert 2 not in result.days[1].unscheduled


def test_drop_bags_then_check_in_on_final_return():
    source = TripScheduleInput(
        2,
        (visit(1, duration=120, coordinates=(55.8, 49.13)), visit(2, duration=120, coordinates=(55.8, 49.14))),
        start=START,
        hotel=Hotel("h", "Отель", HOTEL),
        arrival=Ticket("t", "Вокзал", TERMINAL, datetime(2026, 12, 18, 9, 32), 15),
    )
    for mode in ("reschedule", "optimize_day"):
        day = run(source, mode=mode, day=1).days[0]
        assert not day.unscheduled
        assert [e.kind for e in day.events if e.booking_id == "h"] == ["luggage_drop", "check_in"]
        assert day.events[-1].kind == "check_in"
        assert day.events[-2].kind == "transfer"
        assert day.events[-1].start >= 18 * 60
        assert day.events[-1].end <= 21 * 60
    for alt in (
        replace(source, hotel=replace(source.hotel, latest=15 * 60)),
        replace(source, luggage=False),
        replace(source, hotel=replace(source.hotel, luggage=False)),
    ):
        events = run(alt).days[0].events
        assert next(e.end for e in events if e.kind == "check_in") <= 15 * 60


def test_checkin_can_follow_fixed_excursion_and_rest_can_be_edited():
    source = TripScheduleInput(
        2,
        (replace(visit(1, fixed=840, duration=90), kind="excursion"),),
        start=START,
        hotel=Hotel("hotel", "Отель", HOTEL, latest=1140),
    )
    result = run(source)
    excursion = next(e for e in result.days[0].events if e.kind == "excursion")
    registration = next(e for e in result.days[0].events if e.kind == "check_in")
    assert registration.start >= excursion.end
    relaxed = TripScheduleInput(1, tuple(visit(i, duration=110) for i in range(4)), pace="packed")
    meals_off = {break_key(relaxed, 1, kind): BreakOverride(deleted=True) for kind in ("breakfast", "lunch", "dinner")}
    relaxed = replace(relaxed, breaks=meals_off)
    rest = [e for e in run(relaxed).days[0].events if e.kind == "rest"]
    assert rest
    assert not any(
        e.id == rest[0].id
        for e in run(replace(relaxed, breaks={**meals_off, rest[0].id: BreakOverride(deleted=True)})).days[0].events
    )


def test_preferred_clock_is_soft_and_never_crowds_fixed_excursion():
    preferred = replace(visit(1, duration=40), preferred_time=565)
    source = TripScheduleInput(1, (preferred,))
    source = replace(source, breaks={break_key(source, 1, "breakfast"): BreakOverride(deleted=True)})
    result = run(source)
    assert next(e for e in result.days[0].events if e.visit_id == 1).start == 565
    fixed = replace(visit(2, fixed=600), kind="excursion")
    result = run(replace(source, visits=(preferred, fixed)))
    assert [e.start for e in result.days[0].events if e.visit_id] == [540, 600]


@pytest.mark.parametrize(
    ("when", "at", "expected", "offsets", "length"),
    [
        (date(2026, 3, 29), "2026-03-29T01:50+01:00", (110, 140), ("+01:00", "+02:00"), 1380),
        (date(2026, 10, 25), "2026-10-25T02:50+02:00", (170, 200), ("+02:00", "+01:00"), 1500),
    ],
)
def test_transport_buffers_cross_clock_changes(when, at, expected, offsets, length):
    from app.scheduling.service import encode_event
    from app.scheduling.timeline import trip_clock

    source = TripScheduleInput(
        1,
        (),
        start=when,
        timezone="Europe/Paris",
        arrival=Ticket("R", "Вокзал", TERMINAL, datetime.fromisoformat(at), 30),
    )
    event = next(e for e in run(source).days[0].events if e.kind == "arrival")
    data = encode_event(source, event)
    assert trip_clock(source, 1).length == length
    assert (event.start, event.end) == expected
    assert data["start_at"].endswith(offsets[0]) and data["end_at"].endswith(offsets[1])
    assert data["duration"] == 30


def test_nonexistent_local_lock_and_confirmed_fold():
    from types import SimpleNamespace

    from app.scheduling.service import normalize_visit
    from app.scheduling.timeline import day_clock

    tz = "Europe/Paris"
    first, second = (day_clock(date(2026, 10, 25), tz).elapsed(155, fold=fold) for fold in (0, 1))
    assert second - first == 60
    booked = normalize_visit(
        SimpleNamespace(
            id=2,
            title="Экскурсия",
            day=1,
            position=0,
            lat=55.79,
            lon=49.12,
            start_time=None,
            data={"confirmed_interval": {"start": "2026-10-25T02:55+02:00", "end": "2026-10-25T02:25+01:00"}},
        ),
        tz,
    )
    assert booked.duration == 30 and booked.locked_time == 175 and booked.fixed_fold == 0
    lost_hour = TripScheduleInput(1, (visit(1, fixed=145),), start=date(2026, 3, 29), timezone=tz)
    result = run(lost_hour)
    assert result.days[0].unscheduled == [1]
    assert any(w.code == "OUTSIDE_DAY_WINDOW" and "перевода часов" in w.message for w in result.warnings)


def test_same_day_terminal_and_late_hotel_have_no_duplicate_path():
    source = TripScheduleInput(
        1,
        (visit(1, duration=60),),
        start=START,
        timezone="Europe/Moscow",
        hotel=Hotel("hotel", "Отель", HOTEL, checkout=1410),
        arrival=Ticket("R", "Вокзал", TERMINAL, datetime(2026, 12, 18, 8, 30), 15),
        departure=Ticket("X", "Аэропорт", Point("airport", (55.605, 49.28)), datetime(2026, 12, 18, 20), 120),
    )
    result = run(source)
    events = result.days[0].events
    assert sum(e.kind == "check_in" for e in events) == 1
    assert sum(e.kind == "check_out" for e in events) == 1
    assert not any(e.kind == "hotel_return" for e in events)
    preflight = next(i for i, e in enumerate(events) if e.kind == "departure")
    assert events[preflight - 1].kind == "transfer" and events[preflight - 1].end == 1080

    late = replace(source, departure=None, days=2, arrival=replace(source.arrival, at=datetime(2026, 12, 18, 23)))
    events = run(late).days[0].events
    assert not any(e.kind in ("breakfast", "lunch", "dinner") for e in events)
    assert next(e for e in events if e.kind == "check_in").start > 1380


def test_very_early_train_starts_at_hotel_and_blocks_visits():
    source = TripScheduleInput(
        2,
        (visit(1, 2, fixed=600),),
        start=START,
        hotel=Hotel("hotel", "Отель без координат", Point("hotel")),
        departure=Ticket("R", "Вокзал", TERMINAL, datetime(2026, 12, 19, 6), 45),
    )
    out = run(source)
    assert out.days[1].unscheduled == [1]
    assert [e.kind for e in out.days[1].events[:2]] == ["check_out", "hotel_departure"]
    assert out.days[1].events[-1].kind == "departure"
    assert "DEPARTURE_CONFLICT" in {w.code for w in out.warnings}
    assert out.after.distance_km is None


def test_trip_clusters_with_short_first_day_and_keeps_fixed_items():
    near = (55.79, 49.12)
    far = (55.91, 49.25)
    visits = (
        replace(visit(1, 1, coordinates=far), locked_day=True),
        visit(2, 1, coordinates=near),
        visit(3, 2, coordinates=far),
        visit(4, 2, coordinates=near),
        visit(5, 2, coordinates=far),
        visit(6, 3, coordinates=None),
        visit(7, 3, fixed=900),
        visit(8, 1, coordinates=near),
    )
    trip = TripScheduleInput(
        3, visits, start=START, arrival=Ticket("R", "Вокзал", TERMINAL, datetime(2026, 12, 18, 17), 15)
    )
    result = run(trip, mode="optimize_trip")
    assert result.after.unscheduled_places <= result.before.unscheduled_places
    assert any(v.id == 1 for v in result.days[0].visits)
    assert [v.id for v in result.days[2].visits] == [6, 7]
    assert result == run(trip, mode="optimize_trip")


@pytest.mark.parametrize("hour,minute", [(0, 0), (0, 20), (1, 15), (5, 59)])
def test_night_train_includes_transfer_and_buffer_on_last_day(hour, minute):
    from app.scheduling.service import encode_event, normalize_ticket

    at = datetime(2026, 12, 20, hour, minute)
    ticket = normalize_ticket(
        {"mode": "rail", "from": {"name": "Вокзал", "lat": 55.78, "lon": 49.11}, "departure_at": at.isoformat()},
        False,
        [],
    )
    source = TripScheduleInput(
        2,
        (visit(1), visit(2, 2)),
        start=START,
        timezone="Europe/Moscow",
        hotel=Hotel("H", "Отель", HOTEL, luggage=True),
        departure=ticket,
    )
    result = run(source)
    assert len(result.days) == 2
    assert not any(w.hard for w in result.warnings)
    events = result.days[-1].events
    transfer, departure = events[-2:]
    assert (transfer.kind, departure.kind) == ("transfer", "departure")
    assert transfer.end == departure.start == 1440 + hour * 60 + minute - 45
    assert departure.end == 1440 + hour * 60 + minute
    assert encode_event(source, departure)["end_at"] == at.isoformat() + "+03:00"
    assert all(e.end <= 1440 for e in events[:-2])
    assert any(e.kind == "check_out" for e in events)
    assert any(e.kind == "luggage_pickup" for e in events)
    later = replace(source, departure=replace(ticket, at=at.replace(hour=6)))
    assert any(w.code == "BOOKING_DATE_MISMATCH" for w in run(later).warnings)


def test_repair_reschedules_blocker_without_moving_fixed_visit():
    from app.scheduling.repair import repair

    source = TripScheduleInput(1, (visit(1, duration=120), visit(2, fixed=600)))
    first = build_schedule(source)
    assert first.days[0].unscheduled
    updated = repair(source, first, {})
    assert not updated.days[0].unscheduled
    assert [(e.visit_id, e.start) for e in updated.days[0].events if e.visit_id][0] == (2, 600)
    assert {v.id for v in updated.days[0].visits} == {1, 2}


def test_repair_preserves_unavoidable_conflicts_and_parked_items():
    from app.scheduling.repair import repair

    source = TripScheduleInput(2, (visit(1, fixed=600), visit(2, fixed=630), replace(visit(3), pending_placement=True)))
    first = build_schedule(source)
    updated = repair(source, first, {})
    assert updated is first
    assert 3 in updated.days[0].unscheduled
    assert any(w.hard for w in updated.warnings)


def test_repair_from_catalog_requires_matching_id_city_and_name(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.scheduling import repair

    source = TripScheduleInput(1, (visit(1, coordinates=None), visit(2, coordinates=None)))
    trip = SimpleNamespace(
        destination="Казань",
        items=[
            SimpleNamespace(id=i, title=name, data=dict(attraction_id="a")) for i, name in [(1, "Кремль"), (2, "Парк")]
        ],
    )
    monkeypatch.setattr(repair, "location_names", AsyncMock(return_value=["Казань"]))
    monkeypatch.setattr(
        repair, "places_in_location", AsyncMock(return_value=[dict(id="a", title="Кремль", lat=55.79, lon=49.12)])
    )
    result, found = asyncio.run(repair.restore_points(None, trip, source))
    assert found == {1: (55.79, 49.12)}
    assert result.visits[1].point.coordinates is None


def test_airport_transfer_uses_kzn_code_and_reserves_time_for_unknown_airports():
    from app.scheduling.service import normalize_ticket

    def flight(stop):
        return normalize_ticket({"id":"SU-1195", "mode":"avia", "from":stop,
                                 "departure_at":"2027-01-06T20:35:00+03:00"}, False, [], "Казань")
    kzn = flight("Казань, KZN, терм. B")
    assert flight({"airport":{"iata":"kzn"}}).point == kzn.point
    assert kzn.point.coordinates == (55.60844, 49.29824)
    assert 25 < estimate(HOTEL, kzn.point).km < 35
    assert 75 <= estimate(HOTEL, kzn.point).minutes <= 105
    assert kzn.buffer == 120
    assert flight({"iata":"KZN", "lat":55.6, "lon":49.3}).point.coordinates == (55.6, 49.3)
    unknown = flight("Казань")
    assert unknown.point.coordinates is None and estimate(HOTEL, unknown.point).minutes == 75
    assert estimate(HOTEL, Point("other")).minutes == 20
