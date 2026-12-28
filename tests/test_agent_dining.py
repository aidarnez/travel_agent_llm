from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import orchestrator
from app.hybrid.dining import add_metadata, describe
from app.hybrid.personal import layout
from app.scheduling.optimizer import build_schedule
from app.scheduling.schemas import Point, TripScheduleInput, Visit


def food(i, day, meal="breakfast", **options):
    return Visit(
        i,
        "Cafe" + str(i),
        day,
        i,
        Point(str(i), (55.0 + i * 0.001, 37.0)),
        45,
        kind="restaurant",
        meal=meal,
        preferred_time=480 if meal == "breakfast" else 720,
        agent_meal=True,
        **options,
    )


def test_repair_three_breakfasts_and_two_lunches():
    meals = (
        food(1, 1),
        food(2, 1),
        food(3, 1),
        food(4, 1, "lunch"),
        food(5, 1, "lunch"),
    )
    result = build_schedule(TripScheduleInput(3, meals), mode="optimize_trip")
    assert {v.id for d in result.days for v in d.visits} == set(range(1, 6))
    for d in result.days:
        assert len([v for v in d.visits if v.meal == "breakfast"]) == 1
        assert len([v for v in d.visits if v.meal == "lunch"]) <= 1
        assert (
            len(
                [
                    e
                    for e in d.events
                    if e.kind == "breakfast" or e.visit_id in (1, 2, 3)
                ]
            )
            == 1
        )


def test_manual_meal_wins_without_losing_place():
    meals = (food(1, 1), food(2, 1, manual=True, locked_time=570))
    for mode in ("reschedule", "optimize_trip", "optimize_day"):
        result = build_schedule(TripScheduleInput(1, meals), mode=mode, day=1)
        if mode != "reschedule":
            assert result.improved
        d = result.days[0]
        assert 1 in d.unscheduled
        assert any(e.visit_id == 2 for e in d.events)
        assert not any(e.kind == "breakfast" for e in d.events)


def test_multiple_days_stay_separate():
    meals = (food(1, 1), food(2, 2), food(3, 3))
    result = build_schedule(TripScheduleInput(3, meals), mode="optimize_trip")
    assert [[v.id for v in d.visits] for d in result.days] == [[1], [2], [3]]


@pytest.mark.parametrize("role", ["meal", "breakfast"])
def test_invalid_pair(role):
    p = dict(role=role, source="pause", coordinates=None)
    db = dict(bounds={"day-1": (0, 1440)}, points={"1": p, "2": p})
    assert layout(db, "day-1", ["1", "2"], {}) is None


def test_factual_card():
    p = dict(
        role="breakfast",
        source="osm",
        coordinates=[55, 37],
        venue=dict(cuisine="coffee_shop;pastry"),
    )
    add_metadata(p, {"wikimedia_commons": "File:Coffee House.jpg", "amenity": "cafe"})
    describe([p, dict(role="museum", title="Музей", coordinates=[55.001, 37])])
    assert "кофе, выпечка" in p["why"] and "110 м" in p["why"]
    assert p["photo"].startswith("https://upload.wikimedia.org/")
    assert p["photo_source"].endswith("File:Coffee_House.jpg")
    safe = {}
    add_metadata(
        safe,
        {
            "image": "https://unrelated.test/photo.jpg",
            "wikimedia_commons": "Category:Cafe",
        },
    )
    assert "photo" not in safe


@pytest.mark.asyncio
async def test_rebuild_uses_agent_and_keeps_food_metadata():
    from app.hybrid import chat_plan

    brief = dict(destination="Казань", days=1, start_date="2027-05-08")
    trip = SimpleNamespace(
        meta=dict(brief=brief),
        title="Казань",
        destination="Казань",
        start_date=date(2027, 5, 8),
        items=[object()],
    )
    form = dict(required=[], tickets={}, brief=dict(children=0))

    def finish(city, key, emit, job):
        p = dict(
            uid="N1",
            title="Coffee",
            source="photon",
            role="breakfast",
            coordinates=[55, 37],
            start=480,
            end=525,
        )
        emit("done", days=[dict(route=[p], km=1)], decisions=[], warnings=[])

    with (
        patch.object(chat_plan, "prepare", new=AsyncMock(return_value=("world", form))),
        patch.object(chat_plan, "run", finish),
        patch.object(
            chat_plan,
            "get_settings",
            return_value=SimpleNamespace(polza_api_key="test"),
        ),
    ):
        agent, _ = await orchestrator.plan(
            None, None, trip, {}, [], "Перестрой весь маршрут", []
        )
    item = agent.output.trip.days[0].items[0]
    assert item.title == "Coffee" and item._agent_data["meal"] == "breakfast"
    assert agent.route_source == "hybrid_agent"
