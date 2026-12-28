import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.main import app
from app.routers.chat import ChatRequest, PlanningRequest, PrepareTripRequest, chat, planning_chat, prepare_trip
from app.single_city import CITY_HINT, multi_stop_request, outside_city, visible_trip


def test_only_single_city_apis_are_public():
    assert not any(path.startswith(("/multicity", "/catalog/regional-hubs")) for path in app.openapi()["paths"])


def test_hidden_records_are_not_modified():
    old = SimpleNamespace(route_revision=1, meta={"brief": {"days": 5}})
    assert not visible_trip(old)
    assert old.route_revision == 1 and old.meta["brief"]["days"] == 5
    assert not visible_trip(SimpleNamespace(route_revision=0, meta={"brief": {"regional_hubs": ["a", "b"]}}))
    assert visible_trip(SimpleNamespace(route_revision=0, meta={}))


@pytest.mark.parametrize("query", [
    "Москва → Казань → Сочи", "Вена -> Прага", "Составь маршрут Москва и Тула",
    "Добавь второй город", "Добавь Казань на два дня", "хочу в Москву и Казань на 5 дней",
    "Контекст: маршрут, день 1. Добавь город Тулу", "Составь поездку по нескольким городам",
])
def test_no_multicity_commands(query):
    assert multi_stop_request(query)


@pytest.mark.parametrize("query", [
    "Сравни Москву и Казань", "Как добраться из Москвы в Тулу?", "Найди билеты Москва → Казань",
    "Добавь Кремль", "Добавь Кремль и музей", "Составь маршрут из Москвы в Казань",
    "Составь маршрут по паркам и музеям", "Что по плану на день 2?",
])
def test_normal_actions_are_still_available(query):
    assert not multi_stop_request(query)


def test_no_draft_or_llm_needed_for_redirect():
    message = "Казань → Самара"
    assert asyncio.run(planning_chat(PlanningRequest(message=message), None)).proposal is None
    response = asyncio.run(chat(ChatRequest(message=message), SimpleNamespace(id=1), None))
    assert response.reply == CITY_HINT and response.trip is None and not response.plan_ready
    with pytest.raises(HTTPException) as exc:
        asyncio.run(prepare_trip(PrepareTripRequest(brief={"destination": message, "days": 3}), None, None))
    assert exc.value.status_code == 422


def test_single_city_form_scope():
    assert not outside_city("Москва", "Россия", "Москва")
    assert not outside_city("Санкт-Петербург")
    assert not outside_city("Ростов-на-Дону, Россия")
    assert not outside_city("Сингапур", "Сингапур")
    assert outside_city("Москва, Казань")
    assert outside_city("Казань и Самара")
    assert outside_city("Италия")
    assert outside_city("Карелия", "Россия", "Карелия")
