"""Фильтры поиска отелей по фикстуре и заглушка геокодинга (app/eval/fixtures.py)."""
import asyncio

import pytest

from app.eval import fixtures as F

HOTELS = {"hotels": [
    {"id": "h1", "name": "Дешёвый", "price_per_night": 3000, "stars": 2, "breakfast": False,
     "free_cancellation": False, "rating": 7.0},
    {"id": "h2", "name": "Хороший", "price_per_night": 6000, "stars": 4, "breakfast": True,
     "free_cancellation": True, "rating": 9.1},
    {"id": "h3", "name": "Без рейтинга", "price_per_night": 5000, "stars": 3, "breakfast": True,
     "free_cancellation": True},
]}
DATES = {"check_in": "2030-06-14", "check_out": "2030-06-16"}


def _ids(args):
    return [h["id"] for h in F.hotels_from(HOTELS, {**DATES, **args})["hotels"]]


@pytest.mark.parametrize(("args", "expected"), [
    ({}, ["h1", "h2", "h3"]),
    ({"price_max_per_night": "5000"}, ["h1", "h3"]),
    ({"stars": [3, 4]}, ["h2", "h3"]),
    ({"breakfast_included": True}, ["h2", "h3"]),
    ({"free_cancellation": True}, ["h2", "h3"]),
    ({"min_rating": 8}, ["h2"]),                       # нет рейтинга — как 0
    ({"stars": [4], "min_rating": 9}, ["h2"]),
])
def test_hotel_filters(args, expected):
    assert _ids(args) == expected


def test_unparsable_filter_does_not_drop_hotels():
    """Фильтр, который не разобрать (цена-строка, stars не список), — отель не отбрасывается."""
    assert _ids({"price_max_per_night": "дорого"}) == ["h1", "h2", "h3"]
    assert _ids({"stars": 4}) == ["h1", "h2", "h3"]


def test_price_total_for_all_nights_and_default_dates():
    found = F.hotels_from(HOTELS, {**DATES, "adults": 2})
    assert (found["nights"], found["adults"]) == (2, 2)
    assert [h["price_total"] for h in found["hotels"]] == [6000, 12000, 10000]
    assert all("price_per_night" not in h for h in found["hotels"])
    fallback = F.hotels_from(HOTELS, {"check_in": "скоро"})
    assert fallback["nights"] == 1 and fallback["adults"] == 1


def test_place_lookup_is_disabled():
    assert asyncio.run(F.Fixtures().place_lookup("Казанский Кремль", city="Казань")) is None
