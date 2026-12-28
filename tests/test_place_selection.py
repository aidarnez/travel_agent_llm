"""Large selections must survive the form, API, scheduler and trip conversion."""

from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.hybrid import api, personal
from app.hybrid.account import materialize
from app.hybrid.stream import Journal
from app.routers.chat import _clean_form
from app.routers.trips import VisitBatch
from app.scheduling.config import MAX_SELECTED_PLACES


@pytest.mark.asyncio
async def test_large_selection_reaches_route(monkeypatch):
    ids = [str(i) for i in range(20)]
    body = api.Plan(
        brief=dict(destination="Казань", days=7, travelers=2, place_ids=ids + ["0"]),
        extras=[dict(role="event", title="Встреча", day=1, start=900, end=960)],
    )
    monkeypatch.setattr(api, "jobs", {})
    monkeypatch.setattr(api, "starts", deque())
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(polza_api_key="test"))
    generate = AsyncMock()
    monkeypatch.setattr(api, "generate", generate)
    job_id = "a" * 24
    response = await api.plan(job_id, body, SimpleNamespace(id=1))
    assert response.status_code == 204
    await api.jobs[1, job_id].task
    trip = generate.await_args.args[2]
    brief = trip.meta["brief"]
    assert brief["place_ids"] == ids
    points = {
        uid: dict(id=uid, uid=uid, title="Парк " + uid, source="remanso",
                  role="walk", coordinates=[55.79, 49.12 + int(uid) * .001])
        for uid in ids
    }
    form = personal.parse(
        "world", dict(picks=brief["place_ids"], extras=body.extras),
        [55.79, 49.12], days=7, catalog=list(points.values()),
    )
    form["brief"] = dict(brief, children=0)
    personal.add_required(points, form, "world", brief)
    db = dict(points=points, ix={i: int(i) for i in ids},
              matrix=[[80 * abs(int(i) - int(j)) for i in ids] for j in ids])
    opts, rows = personal.proposals(db, brief, form)
    days = personal.assemble(db, brief, opts, rows[0][1], {}, {})
    job = Journal("world", form)
    job.job_id = job_id
    materialize(trip, job, dict(days=days, decisions=[], warnings=[]))
    assert sorted(p.data["attraction_id"] for p in trip.items if "attraction_id" in p.data) == sorted(ids)
    meeting = next(p for p in trip.items if p.title == "Встреча")
    assert (meeting.day, meeting.data["locked_time"]) == (2, "15:00")


def test_large_custom_selection_and_infeasible_day():
    extras = [dict(title=f"Visit {i}", role="custom", duration=60) for i in range(16)]
    body = api.Plan(brief={}, extras=extras)
    form = personal.parse("world", dict(extras=body.extras), [55, 37], days=1, catalog=[])
    points = {}
    personal.add_required(points, form, "world", {})
    assert len(points) == 16
    with pytest.raises(personal.InvalidPlan, match="добавьте дни"):
        personal.proposals(dict(points=points), dict(days=1), form)


@pytest.mark.asyncio
async def test_selection_boundary_and_interests():
    ids = [str(i) for i in range(MAX_SELECTED_PLACES)]
    form = _clean_form(dict(place_ids=ids, interests=ids))
    assert form["place_ids"] == ids
    assert form["interests"] == ids[:15]
    body = api.Plan(brief=dict(days=1, travelers=1, place_ids=ids),
                    extras=[dict(role="custom", title="Extra")])
    with pytest.raises(HTTPException) as error:
        await api.plan("a" * 24, body, SimpleNamespace(id=1))
    assert error.value.status_code == 422


def test_batch_and_live_pins():
    visits = [dict(title=f"Stop {i}", lat=55, lon=37 + i * .001) for i in range(20)]
    batch = VisitBatch(day=1, visits=visits, expected_revision="test")
    journal = Journal("world")
    for item in batch.visits:
        journal.visible[item.title] = item.title
        assert journal.set_pin(item.title, True) == "ok"
    assert len(journal.pins) == len(visits)
