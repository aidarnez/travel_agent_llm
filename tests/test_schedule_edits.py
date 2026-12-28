from datetime import time
from types import SimpleNamespace

import pytest

from app.route_edit_data import EditError
from app.scheduling import service
from app.scheduling.edits import reschedule_edit


def visit(i, start, length=45, role="walk", **data):
    return SimpleNamespace(
        id=i, title=f"Точка {i}", day=1, position=i, start_time=time(*divmod(start, 60)) if start else None,
        lat=55.75, lon=37.61, kind="place",
        data=dict(hybrid_role=role, duration_min=length, category="restaurant" if data.get("meal") else "sight",
                  preferred_time=time(*divmod(start, 60)).strftime("%H:%M") if start else None, **data))


def run_edit(items, notes="", flexible=()):
    meta = dict(brief=dict(days=1, notes=notes), hybrid=dict(timezone="Europe/Moscow"))
    trip = SimpleNamespace(start_date=None, end_date=None, destination="Москва", items=items, meta=meta)
    source, _ = service.input_for(trip)
    rows = {i.id:vars(i) for i in items}
    before = dict(meta=meta, items=[row for i,row in rows.items() if i not in flexible])
    result = reschedule_edit(source, before, rows, {1}, set(flexible))
    return result.days[0]


def test_keeps_existing_clocks_and_dinner_after_long_gap():
    day = run_edit([visit(1, 780), visit(2, 855, 60, "meal", meal="lunch"),
                    visit(3, 960), visit(4, 1080, 60, "dinner", meal="dinner")])
    assert [e.start for e in day.events if e.visit_id] == [780, 855, 960, 1080]
    assert not any(v.locked_time for v in day.visits)
    assert not any(e.kind == "breakfast" for e in day.events)


def test_finds_gap_before_evening_commitment_without_reordering_other_stops():
    rows = [visit(1, 600), visit(2, 1200, 60, locked_time="20:00"), visit(3, None, 90)]
    day = run_edit(rows, flexible=[3])
    assert [v.id for v in day.visits] == [1, 3, 2]
    assert day.visits[-1].locked_time == 1200
    assert not day.unscheduled
    assert next(e.start for e in day.events if e.visit_id == 1) == 600
    with pytest.raises(EditError):
        run_edit(rows)  # explicit end position, no alternative placement authorized


def test_declines_morning_violation_and_excess_walks():
    with pytest.raises(EditError, match="утренними"):
        run_edit([visit(1, 600, 120, "museum", opens_min=600),
                  visit(2, 715, 60, "museum")], "Музеи только утром")
    with pytest.raises(EditError, match="лимит"):
        run_edit([visit(1, 600), visit(2, 740), visit(3, None)],
                 "До двух прогулок в день", [3])


def test_honors_transfers_and_keeps_real_travel_across_unlocated_pause():
    rows = [visit(1, 660, 60, hybrid_uid="a"),
            visit(2, 720, 60, "meal", source="pause", meal="lunch"),
            visit(3, 780, hybrid_uid="b", hybrid_leg=dict(origin="a", minutes=25, km=3, mode="transit"))]
    rows[1].lat = rows[1].lon = None
    rows[2].lon = 37.65
    day = run_edit(rows)
    assert [(e.start,e.end) for e in day.events if e.kind=="transfer"] == [(780,805)]
    assert next(e.start for e in day.events if e.visit_id == 3) == 805

def test_explicit_request_only_overrides_its_own_preference():
    from app.scheduling.edits import check_preferences
    old = vars(visit(1, 600))
    first = vars(visit(2, None))
    second = vars(visit(3, None))
    before = dict(items=[old])
    rules = dict(visits=1)
    rows = {1: old, 2: first}
    notes = check_preferences(before, rows, {1}, rules, {2})
    assert "2 вместо 1" in notes[0] and rules["visits"] == 1
    with pytest.raises(EditError, match="лимит"):
        check_preferences(before, {**rows, 3: second}, {1}, rules, {2})

def test_explicit_time_can_override_morning_but_not_museum_opening():
    row = visit(1, 660, 60, "museum", opens_min=600, locked_time="13:00")
    meta = dict(brief=dict(days=1, notes="Музеи только утром"), hybrid=dict(timezone="Europe/Moscow"))
    trip = SimpleNamespace(start_date=None, end_date=None, destination="Москва", items=[row], meta=meta)
    rows = {1:vars(row)}
    before = dict(meta=meta, items=[vars(row)])
    source, _ = service.input_for(trip)
    cmd = [dict(action="time", item_id=1, explicit=True)]
    with pytest.raises(EditError):
        reschedule_edit(source, before, rows, {1}, set())
    result = reschedule_edit(source, before, rows, {1}, set(), operations=cmd)
    assert next(e.start for e in result.days[0].events if e.visit_id == 1) == 780
    row.data["locked_time"] = "09:30"
    source, _ = service.input_for(trip)
    with pytest.raises(EditError):
        reschedule_edit(source, before, rows, {1}, set(), operations=cmd, allow_late=True)
