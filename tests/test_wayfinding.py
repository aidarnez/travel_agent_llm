"""Offline checks for planner preferences, map compatibility and advice."""
from copy import deepcopy

import pytest

from app.chat_consultation import fast_intent, schedule_answer
from app.route_template_data import assemble_data, valid_coords


@pytest.mark.parametrize("interest,title", [
    ("Музеи", "Картинная галерея"), ("Гастрономия", "Пекарня"), ("История", "Собор"),
    ("Прогулки", "Бульвар"), ("С детьми", "Кукольный театр"), ("Природа", "Парк у реки"),
    ("Архитектура", "Дворец"), ("Отдых", "Курорт"), ("Шопинг", "Торговый центр"),
    ("Приключения", "Скалодром"), ("Ночная жизнь", "Ночной клуб"), ("Спорт", "Стадион"),
    ("Фотография", "Смотровая площадка"), ("Пляжи", "Городской пляж"), ("SPA", "Сауна"),
    ("Необычные места", "Подземелье"),
])
def test_interest_changes_first_visit(interest, title):
    options = [dict(id="other", title="Почта", lat=55.8, lon=49.12),
               dict(id="pick", title=title, lat=55.803, lon=49.12)]
    day = assemble_data(options, 1, city="Казань", interests=[interest])["days"][0]
    assert day["items"][0]["title"] == title


@pytest.mark.parametrize("pace,limit", [("relaxed",3),("moderate",4),("packed",5)])
def test_mixed_interests_and_pace(pace, limit):
    rows = [dict(id=i, title=name, lat=55.8+i*.001, lon=49.12, visit_minutes=45)
            for i,name in enumerate(["Офис", "Галерея", "Музей архитектуры", "Башня", "Собор", "Дом"])]
    rows.append(dict(id=9,title="Дальний музей",lat=56.2,lon=49.12))
    visits = assemble_data(rows, 1, city="Казань", interests=["Архитектура","Музеи"], pace=pace)["days"][0]["items"]
    assert len(visits) == limit
    assert visits[0]["title"] == "Музей архитектуры"
    assert all(v["estimated_distance_km"] < 1 for v in visits)


@pytest.mark.parametrize("lat,lon", [(0,0), (86,40), (55,181), (float("nan"),40)])
def test_unmappable_points(lat, lon):
    assert not valid_coords(dict(lat=lat,lon=lon))


def test_overnight_train_answer_preserves_itinerary_and_mentions_actual_date():
    data = {"days": [dict(day=1,events=[dict(kind="departure",start=1430,end=35,
        title="Перед отправлением · Поезд",end_at="2027-01-25T00:35:00+03:00")])]}
    original = deepcopy(data)
    for question in ("Во сколько обратный поезд?", "Что по плану на день 1?"):
        assert fast_intent(question,"planned") is False
        assert "00:35 (25.01)" in schedule_answer(data, question)
    assert data == original


def test_required_market_is_kept_alongside_family_interests():
    rows = [dict(id=i, title=name, lat=55.8+dy, lon=49.12, visit_minutes=45)
            for i,(name,dy) in enumerate([("Торговый центр",0),("Галерея",.004),
                 ("Городской парк",.005),("Детский театр",.007),("Рынок",.009),("Собор",.012)])]
    day = assemble_data(rows, 1, [{"city":"Казань","title":"Рынок"}], "Казань",
                        ["Природа","С детьми"], "relaxed")["days"][0]
    assert [v["title"] for v in day["items"]] == ["Рынок","Детский театр","Городской парк"]
