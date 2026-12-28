import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.booking_options import _with_checkout
from app.chat_consultation import answer_question, fast_intent, schedule_answer
from app.route_template_data import assemble_data
from app.route_templates import day_summary

SCHEDULE = {
    "days": [
        {
            "day": 1,
            "events": [
                dict(kind="place", visit_id=10, title="Площадь", start=600, end=660),
                dict(kind="transfer", title="Пешком", start=660, end=675),
            ],
        },
        {
            "day": 2,
            "events": [
                dict(kind="place", visit_id=12, title="Музей", start=720, end=810),
                dict(kind="departure", title="Перед отправлением · Рейс", start=960, end=1080),
            ],
        },
    ]
}


@pytest.mark.parametrize(
    "query,text",
    [
        ("Что у нас во второй день?", "День 2. 12:00 Музей"),
        ("Что по плану на день 2?", "День 2. 12:00 Музей"),
        ("Во сколько обратный вылет?", "18:00 · Отправление"),
        ("Сколько времени на дорогу в первый день?", "15 мин"),
        ("Покажи маршрут на день 8", "нет дня 8"),
    ],
)
def test_local_schedule_answers(query, text):
    assert fast_intent(query, "planned") is False
    assert text in schedule_answer(SCHEDULE, query)


def test_summary_uses_final_schedule():
    assert day_summary(SCHEDULE["days"]) == "День 1. Площадь\nДень 2. Музей"
    assert schedule_answer(SCHEDULE, "Открыт ли музей во второй день?") is None
    assert "18:00 Отправление" in schedule_answer(SCHEDULE, "Что по плану на день 2?")


def test_catalog_no_zero_point_or_duplicates():
    rows = [
        dict(id=n, title=name, lat=lat, lon=lon)
        for n, name, lat, lon in [(1, "Музей", 55.79, 49.12), (2, "Музей", 55.79, 49.12), (3, "Пусто", 0, 0)]
    ]
    plan = assemble_data(rows, 1, city="Казань")
    assert [i["title"] for i in plan["days"][0]["items"]] == ["Музей"]


@pytest.mark.asyncio
async def test_sonar_only_exposes_provider_links():
    trip = SimpleNamespace(meta={"stage": "planned", "schedule": SCHEDULE}, items=[], destination="Казань")
    settings = SimpleNamespace(
        llm_base_url="https://example.test",
        polza_api_key="test",
        places_web_search_enabled=True,
        chat_web_search_model="perplexity/sonar",
    )
    client = MagicMock()
    response = MagicMock()
    response.json.return_value = {
        "choices": [{"message": {"content": '{"reply":"До 19 часов[1]","source_url":"https://fake.org"}'}}],
        "citations": ["https://museum.example.org/hours", "javascript:unsafe"],
    }
    client.post = AsyncMock(return_value=response)
    with (
        patch("app.chat_consultation.get_settings", return_value=settings),
        patch("app.chat_consultation.httpx.AsyncClient") as http,
    ):
        http.return_value.__aenter__.return_value = client
        answer, cards = await answer_question(trip, [], "Проверь в интернете. Часы работы музея?")
        assert "plugins" not in client.post.call_args.kwargs["json"]
        assert answer.output.reply == "До 19 часов"
        assert [x["url"] for x in answer.sources] == ["https://museum.example.org/hours"]
        assert cards == []
        answer, cards = await answer_question(trip, [], "Проверь в интернете. Сколько сейчас стоит вход в музей?")
        assert "До 19 часов" in answer.output.reply and not cards
        response.json.return_value = {"choices": [{"message": {"content": '{"reply":"До 19 часов"}'}}]}
        answer, cards = await answer_question(trip, [], "Проверь в интернете. Часы работы музея?")
        assert "не удалось проверить" in answer.output.reply
        assert answer.sources == []


@pytest.mark.asyncio
async def test_checkout_timeout_preserves_supplier_link():
    with patch("app.booking_options.checkout_link", new=AsyncMock(side_effect=asyncio.TimeoutError)):
        offer = await _with_checkout({"checkout_ref": {"id": 1}, "url": "https://hotel.tutu.ru/"})
        assert offer["url"] == "https://hotel.tutu.ru/"
        assert "checkout_ref" not in offer


@pytest.mark.asyncio
async def test_draft_picks_resolved_inside_city_and_kept_after_planning():
    from app.agent import PlanDay, PlanItem, TripPlan
    from app.route_templates import include_selected_places, selected_places
    from app.routers.chat import _clean_form

    brief = _clean_form({"destination": "Тула", "place_ids": ["a", "a", "b", "bad", "foreign"]})
    assert brief["place_ids"] == ["a", "b", "bad", "foreign"]
    rows = [
        dict(id="a", title="Музей", lat=54.17, lon=37.59),
        dict(id="b", title="Парк", lat=54.19, lon=37.60),
        dict(id="bad", title="Без точки", lat=0, lon=0),
    ]
    with (
        patch("app.route_templates.location_names", AsyncMock(return_value=["Тула"])),
        patch("app.route_templates.places_in_location", AsyncMock(return_value=rows)) as query,
    ):
        picks = await selected_places(None, brief)
    query.assert_awaited_once_with(None, "Тула")
    assert [place["catalog_id"] for place in picks] == ["a", "b"]
    plan = TripPlan(title="Выходные", days=[PlanDay(day=1, items=[PlanItem(title="Музей")])])
    include_selected_places(plan, picks)
    include_selected_places(plan, picks)
    assert [(x.attraction_id, x.lat, x.lon) for x in plan.days[0].items] == [
        ("a", 54.17, 37.59),
        ("b", 54.19, 37.60),
    ]


@pytest.mark.asyncio
async def test_empty_day_without_destination_has_no_generator_or_partner_request():
    from app.routers.chat import PrepareTripRequest, prepare_trip

    session = MagicMock(commit=AsyncMock())
    user = SimpleNamespace(id=1, preferences={})
    body = PrepareTripRequest(brief={"place_ids": ["ignored"]}, empty=True)
    with (
        patch("app.routers.chat.present_trip", AsyncMock()) as present,
        patch("app.routers.chat.prefetch.after_form") as search,
    ):
        await prepare_trip(body, user, session)
        trip = present.await_args.args[1]
        assert not trip.destination and trip.status == "planned" and not trip.items
        assert trip.meta["brief"]["days"] == 1 and "place_ids" not in trip.meta["brief"]
        assert not trip.meta.get("_route_pending")
        search.assert_not_called()
        session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_draft_preferences_used_as_booking_filters():
    from app.booking_filters import effective_filters
    from app.booking_search import trip_brief
    from app.routers.chat import PrepareTripRequest, prepare_trip

    session = MagicMock(commit=AsyncMock())
    user = SimpleNamespace(id=1, preferences={})
    body = PrepareTripRequest(
        brief={"destination": "Казань", "days": 3, "start_date": "2027-01-22"},
        booking_filters={
            "tickets": {"mode": "rail", "outbound": {"departure": {"period": "morning"}}, "max_transfers": 0},
            "hotel": {
                "min_rating": 8,
                "budget": 7000,
                "budget_unit": "night",
                "breakfast": "included",
                "free_cancellation": True,
            },
        },
    )
    with patch("app.routers.chat.present_trip", AsyncMock()) as present, patch("app.routers.chat.prefetch.after_form"):
        await prepare_trip(body, user, session)
        trip = present.await_args.args[1]
        f = effective_filters(trip_brief(trip, user.preferences))
        assert f.tickets.mode == "rail" and f.tickets.itinerary == "roundtrip"
        assert f.tickets.outbound.departure.period == "morning" and f.tickets.max_transfers == 0
        assert f.hotel.budget == 7000 and f.hotel.budget_unit == "night" and f.hotel.min_rating == 8
        assert f.hotel.breakfast == "included" and f.hotel.free_cancellation
