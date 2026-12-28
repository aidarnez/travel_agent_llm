"""Regressions for the interactions between manual places, gaps and hotel bookings."""
from dataclasses import replace
from datetime import date, datetime

import pytest

from app.scheduling import build_schedule
from app.scheduling.placement import preview
from app.scheduling.schemas import Hotel, Point, Ticket, TripScheduleInput, Visit

H = Point("h", (55.79, 49.12))
HERE = Point("p", (55.792, 49.121))
START = date(2027, 5, 8)


def stop(key=-1, **values):
    return replace(Visit(key, "Место", 1, 0, HERE, 60, manual=True), **values)


def trip(*visits, **values):
    return replace(TripScheduleInput(2, visits, start=START,
                   hotel=Hotel("h", "Отель", H, earliest=1200)), **values)


def simulate(source, draft, index=0, automatic=False):
    ordered = [v for v in source.visits if v.day == draft.day]
    result, suggestion = preview(source, ordered, draft, index, automatic)
    if automatic and suggestion:
        return result, suggestion
    ordered.insert(index, draft)
    visits = tuple(replace(v, position=i) for i, v in enumerate(ordered))
    saved = build_schedule(replace(source, visits=visits)).days[draft.day-1]
    assert [(e.kind, e.start, e.end) for e in result.events] == [
        (e.kind, e.start, e.end) for e in saved.events]
    assert result.unscheduled == saved.unscheduled
    assert all(a.end <= b.start for a, b in zip(result.events, result.events[1:], strict=False))
    return result, suggestion


@pytest.mark.parametrize("pace", ["relaxed", "moderate", "packed"])
@pytest.mark.parametrize("bags", [False, True])
def test_after_20_checkin_even_if_normal_day_has_ended(pace, bags):
    source = trip(pace=pace, arrival=Ticket("t","Поезд",H, datetime(2027,5,8,9), 20), luggage=bags)
    result, _ = simulate(source, stop(check_in_side="after", slot_start=1220))
    assert not result.unscheduled and not any(w.hard for w in result.warnings)
    checkin = next(e for e in result.events if e.kind == "check_in")
    added = next(e for e in result.events if e.visit_id == -1)
    assert checkin.start == 1200 and checkin.end < added.start
    assert result.events[-1].kind == "hotel_return"


def test_before_20_pushes_registration_and_after_stays_after():
    source = trip(stop(2, check_in_side="after", slot_start=1220))
    result, _ = simulate(source, stop(check_in_side="before", slot_start=1200))
    assert not result.unscheduled
    events = [e for e in result.events if e.visit_id or e.kind == "check_in"]
    assert [e.visit_id for e in events] == [-1, None, 2]
    assert events[1].start > 1260


def test_preview_recomputes_hotel_for_exact_visit():
    result, _ = simulate(trip(), stop(locked_time=1190))
    assert not result.unscheduled
    assert next(e for e in result.events if e.kind == "check_in").start > 1250


def test_evening_lock_and_unrelated_other_day():
    source = trip(stop(4, day=2, locked_time=770, point=Point("other")))
    result, _ = simulate(source, stop(locked_time=1300))
    assert next(e for e in result.events if e.visit_id == -1).start == 1300


def test_late_manual_cannot_cross_midnight_or_departure():
    result, _ = simulate(trip(), stop(locked_time=1390))
    assert -1 in result.unscheduled
    train = Ticket("D", "Поезд", H, datetime(2027, 5, 8, 22), 45)
    result, _ = simulate(trip(hotel=None,departure=train), stop(locked_time=1240))
    assert -1 in result.unscheduled
    assert next(e for e in result.events if e.kind == "departure").start == 1275


def test_free_time_exact_fit_and_too_short_do_not_push_booking():
    source = trip(stop(1, locked_time=600, manual=False), stop(2, locked_time=720, manual=False), hotel=None)
    base = build_schedule(source).days[0]
    assert any(e.kind == "free_time" and e.start == 660 and e.end == 720 for e in base.events)
    fit, _ = simulate(source, stop(slot_start=660), 1)
    assert [e.start for e in fit.events if e.visit_id] == [600,660,720]
    assert not fit.unscheduled
    late, _ = simulate(source, stop(slot_start=660, duration=61), 1)
    assert late.unscheduled == [-1]
    assert next(e for e in late.events if e.visit_id == 2).start == 720


def test_automatic_suggestion_uses_gap_without_displacing_existing_visits():
    source = trip(stop(1, locked_time=600, manual=False), stop(2, locked_time=720, manual=False), hotel=None)
    result, choice = simulate(source, stop(), 1, automatic=True)
    assert not result.unscheduled and choice
    assert choice["before_item_id"] == 2 and choice["start"] == "11:00"
