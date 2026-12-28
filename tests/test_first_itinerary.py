"""Проверки первого плана после ответа агента и удаления дублей."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent import run_agent
from app.llm import LLMError
from app.models import Trip, User


def draft(*days, reply="Готово"):
    return {
        "stage": "planned", "reply": reply,
        "trip": {"title": "Маршрут", "days": [
            {"day": n, "items": [{"title": title} for title in titles]} for n, titles in enumerate(days, 1)
        ]},
    }


async def turn(stage, *answers, message="Собери маршрут", **brief):
    trip = Trip(user_id=1, title="t", items=[], meta={
        "stage": stage, "brief": {"destination": "Казань", "days": 2, **brief},
    })
    settings = SimpleNamespace(tutu_enabled=False, llm_reasoning_search="none", llm_reasoning_plan="low")
    llm = AsyncMock(side_effect=answers)
    with patch("app.agent.get_settings", return_value=settings), patch("app.agent.complete_json", llm):
        res = await run_agent(User(id=1, preferences={}), trip, [], message)
    return res.output, llm


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["ideas", "lodging"])
async def test_repair_after_dedupe_preserves_choices(stage):
    short = draft(["Кремль", "Слобода"], ["Кремль", "Театр"])
    fixed = draft(["Кремль", "Слобода"], ["Театр", "Парк"])
    fixed["hotel_choice_id"] = "other"
    out, llm = await turn(stage, {"reply": "Готовлю", "hotel_choice_id": "selected"}, short, fixed)
    assert [len(d.items) for d in out.trip.days] == [2, 2]
    assert out.hotel_choice_id == "selected"
    assert llm.await_count == 3
    assert "День 2" in llm.await_args.args[0][-1]["content"]
    assert llm.await_args.kwargs["retries"] == 0 and not llm.await_args.kwargs.get("tools")


@pytest.mark.asyncio
async def test_inclusive_dates_override_nights_in_brief_plan_title_and_reply():
    answer = draft(["Кремль", "Слобода"], ["Театр", "Парк"], ["Музей", "Галерея"],
                   reply="Вот маршрут на два дня. Отель на две ночи.")
    answer["brief"] = {"days": 2}
    answer["trip"]["title"] = "План на 2 дня"
    out, llm = await turn("lodging", answer, start_date="2030-05-04", end_date="2030-05-06")
    assert llm.await_count == 1
    assert out.brief["days"] == len(out.trip.days) == 3
    assert str(out.trip.start_date) == "2030-05-04" and str(out.trip.end_date) == "2030-05-06"
    assert out.reply == "Вот маршрут на 3 дня. Отель на две ночи."
    assert out.trip.title == "План на 3 дня"


@pytest.mark.asyncio
async def test_missing_checkout_day_repaired_once_or_rejected():
    short = draft(["Кремль", "Слобода"], ["Театр", "Парк"])
    long = draft(["Кремль", "Слобода"], ["Театр", "Парк"], ["Музей", "Галерея"])
    dates = {"start_date": "2030-05-04", "end_date": "2030-05-06"}
    out, llm = await turn("lodging", short, long, **dates)
    assert len(out.trip.days) == 3 and llm.await_count == 2
    with pytest.raises(LLMError, match="Длительность"):
        await turn("lodging", short, short, **dates)


@pytest.mark.asyncio
async def test_no_retry_for_edits_or_intentionally_light_days():
    short = draft(["Кремль", "Слобода"], ["Театр"])
    for stage, message, brief in [("planned", "Оставь театр", {}), ("ideas", "Только одно место в день", {}),
                                  ("lodging", "Утром уезжаем", {"departure": "11:00"})]:
        out, llm = await turn(stage, short, message=message, **brief)
        assert len(out.trip.days[1].items) == 1 and llm.await_count == 1


@pytest.mark.asyncio
async def test_bad_refinement_does_not_replace_visits_or_loop():
    short = draft(["Кремль", "Слобода"], ["Театр"])
    for bad in [LLMError("timeout"), short, draft(["Кремль", "Слобода"], ["Парк", "Музей"])]:
        out, llm = await turn("ideas", short, bad)
        assert llm.await_count == 2
        assert [i.title for i in out.trip.days[1].items] == ["Театр"]
