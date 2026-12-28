from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.booking_options import snapshot
from app.chat_consultation import answer_question
from app.route_template_data import assemble_data
from app.scheduling.service import normalize_ticket
from app.terminals import terminal_point


@pytest.mark.asyncio
async def test_return_train_search_ignores_day_open_in_ui():
    schedule = {"days": [dict(day=1, events=[]), dict(day=3, events=[
        dict(kind="departure", start=1430, end=35, title="Перед отправлением · Московский вокзал",
             end_at="2027-01-25T00:35:00+03:00")])]}
    trip = SimpleNamespace(meta={"stage": "planned", "schedule": schedule}, items=[])
    result, _ = await answer_question(trip, [], "Во сколько обратный поезд?", selected_day=1)
    assert "00:35 (25.01)" in result.output.reply


def test_kazan_station_from_supplier():
    label = "Казань — Казань Пасс (2060500)"
    ticket = normalize_ticket({"mode": "rail", "to": label, "arrival_at": "2027-01-29T07:50:00+03:00"},
                              True, [], "Казань")
    assert ticket.point.coordinates == (55.78806, 49.09972)
    assert terminal_point(label, "Москва") is None
    assert terminal_point("Казань — Казань-2 (2060961)", "Казань") == (55.84306, 49.08056)


def test_price_order_after_reserving_an_airline_on_first_page():
    brief = dict(origin="Москва", destination="Санкт-Петербург", start_date="2027-01-22",
                 days=3, travelers=2, booking_filters={"tickets": {"itinerary": "outbound", "sort": "price"}})
    fares = [dict(id=str(n), price_total=3000+n, mode="rail", departure_at="2027-01-22T00:01:00+03:00",
                  arrival_at="2027-01-22T09:32:00+03:00") for n in range(26)]
    fares.append(dict(fares[0], id="plane", mode="avia", price_total=7091.04))
    with patch("app.booking_options._poll", return_value=("ready", {"items": fares})):
        results = snapshot(brief, scope="tickets")["sections"]["outbound"]["result"]["items"]
    assert len(results) == 24 and results[-1]["mode"] == "avia"
    assert [r["price_total"] for r in results] == sorted(r["price_total"] for r in results)


def test_saved_museum_has_time_on_full_day():
    rows = [dict(id="1", title="Эрмитаж", category="Музей", lat=59.94, lon=30.314),
            dict(id="2", title="Дворцовая площадь", category="Улица и площадь", lat=59.939, lon=30.316),
            dict(id="3", title="Новая Голландия", category="Парк и сад", lat=59.929, lon=30.29),
            dict(id="4", title="Русский музей", category="Музей", lat=59.938, lon=30.332)]
    saved = [dict(city="Санкт-Петербург", place_key="catalog:1")]
    itinerary = assemble_data(rows, 3, saved, "Санкт-Петербург", ["Прогулки", "Музеи"], travel_days={1, 3})
    middle = itinerary["days"][1]["items"]
    assert middle[0]["title"] == "Эрмитаж"
    assert middle[0]["duration_minutes"] == 180
    assert sum(i["title"] == "Эрмитаж" for d in itinerary["days"] for i in d["items"]) == 1
    assert "visit_minutes" not in rows[0]
