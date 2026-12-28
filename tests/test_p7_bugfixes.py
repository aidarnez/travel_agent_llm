"""P7: исправления регрессий, найденных eval (R4, R6–R9). Без сети, БД и LLM."""
import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from app.agent import AgentOutput, EmptyPlanError, PlanDay, PlanItem, TripPlan, apply_plan, enforce_stages, plan_dates
from app.chat_consultation import chat_intent, fast_intent
from app.models import Trip, TripItem, User
from app.route_template_data import assemble_data


class Session:
    """Минимальная сессия для apply_plan на новой поездке: add/flush, без SQL."""

    def __init__(self):
        self.added = []
        self.executed = []

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def execute(self, stmt):
        self.executed.append(stmt)

    async def scalars(self, stmt):
        return SimpleNamespace(all=lambda: [])


def plan(days, **fields):
    return TripPlan(title="Казань", destination="Казань", days=days, **fields)


def two_days():
    return [PlanDay(day=1, items=[PlanItem(title="Кремль"), PlanItem(title="Баумана")]),
            PlanDay(day=2, items=[PlanItem(title="Слобода"), PlanItem(title="Чаша")])]


# ---------- R4: «Мы будем с ребёнком» — уточнение поездки, а не справка ----------

@pytest.mark.parametrize("message", [
    "Мы будем с ребёнком, хотим спокойно", "Мы будем с ребенком пяти лет", "Едем с детьми",
    "Путешествуем всей семьёй", "Хотим не спеша", "Без спешки, пожалуйста", "Поедем с дочкой",
])
@pytest.mark.parametrize("stage", ["discovery", "ideas", "transport", "planned"])
def test_r4_party_and_pace_are_plan(message, stage):
    assert fast_intent(message, stage) is True


@pytest.mark.parametrize("message", [
    "Что посмотреть с ребёнком?", "Посоветуй, куда сходить с детьми", "Какие музеи подходят для детей",
    "Найди ресторан для семьи с детьми", "Расскажи про Кремль спокойно", "Можно ли с ребёнком в мечеть?",
])
def test_r4_questions_with_children_stay_answer(message):
    assert fast_intent(message, "ideas") is False


def test_r4_child_traveler_decided_without_llm():
    trip = SimpleNamespace(meta={"stage": "ideas", "brief": {"destination": "Казань"}}, items=[])
    llm = mock.AsyncMock(side_effect=AssertionError("LLM не нужен"))
    with mock.patch("app.chat_consultation.complete_json", llm):
        assert asyncio.run(chat_intent("Мы будем с ребёнком, хотим спокойно", [], trip)) is True
    llm.assert_not_called()


# ---------- R6: пустой план не стирает маршрут ----------

def test_r6_apply_plan_rejects_empty_plan_before_any_change():
    session = Session()
    trip = Trip(id=7, user_id=1, title="Казань", destination="Казань", start_date=date(2027, 6, 14))
    for days in ([], [PlanDay(day=1, items=[]), PlanDay(day=2, items=[])]):
        with pytest.raises(EmptyPlanError, match="Предыдущая версия сохранена"):
            asyncio.run(apply_plan(session, User(id=1), trip, plan(days)))
    assert session.executed == [] and session.added == []   # ни удаления пунктов, ни новых строк
    assert trip.title == "Казань" and trip.start_date == date(2027, 6, 14)
    assert issubclass(EmptyPlanError, ValueError)


def test_r6_empty_plan_without_route_is_a_turn_without_plan():
    out = AgentOutput(reply="Готово", stage="planned", trip=plan([]))
    result = enforce_stages(out, None, "ideas", "Собери маршрут сейчас")
    assert result.trip is None and result.stage != "planned"


def test_r6_empty_plan_on_existing_route_reaches_apply_plan():
    trip = SimpleNamespace(meta={"stage": "planned", "brief": {"destination": "Казань", "days": 2}},
                           items=[object()])
    out = AgentOutput(reply="Пересобрал", stage="planned", trip=plan([]))
    result = enforce_stages(out, trip, "planned", "Пересобери маршрут целиком")
    assert result.trip is not None   # отказ (409) — в apply_plan, а не молча «ход без плана»
    with pytest.raises(EmptyPlanError):
        asyncio.run(apply_plan(Session(), User(id=1), None, result.trip))


# ---------- R8: план без дат не стирает даты брифа ----------

def test_r8_plan_without_dates_keeps_brief_dates():
    brief = {"start_date": "2027-06-14", "end_date": "2027-06-15"}
    trip = Trip(user_id=1, title="Новая поездка", meta={"brief": brief})
    assert plan_dates(trip, plan(two_days())) == (date(2027, 6, 14), date(2027, 6, 15))
    session = Session()
    result = asyncio.run(apply_plan(session, User(id=1), trip, plan(two_days())))
    assert (result.start_date, result.end_date) == (date(2027, 6, 14), date(2027, 6, 15))
    assert len([x for x in session.added if isinstance(x, TripItem)]) == 4


def test_r8_plan_dates_win_and_explicit_clear_is_respected():
    trip = Trip(user_id=1, title="x", start_date=date(2027, 6, 1), end_date=date(2027, 6, 2),
                meta={"brief": {"start_date": "2027-06-14", "end_date": "2027-06-15"}})
    p = plan(two_days(), start_date=date(2027, 7, 1), end_date=date(2027, 7, 2))
    assert plan_dates(trip, p) == (date(2027, 7, 1), date(2027, 7, 2))
    # Редактор параметров очистил даты: бриф с пустыми датами — поездка без дат
    trip.meta = {"brief": {"start_date": None, "end_date": None}}
    assert plan_dates(trip, plan(two_days())) == (None, None)
    # Брифа с датами нет — даты строки не трогаем
    trip.meta = {"brief": {"destination": "Казань"}}
    assert plan_dates(trip, plan(two_days())) == (date(2027, 6, 1), date(2027, 6, 2))
    assert plan_dates(None, plan(two_days())) == (None, None)


# ---------- R9: PATCH /trips/{id} синхронизирует meta.brief ----------

def _stored_trip(**fields) -> Trip:
    """Trip, каким его вернула бы БД: server_default-поля заполнены (ответ PATCH валидируется как TripDetail)."""
    now = datetime(2030, 1, 1, tzinfo=UTC)
    defaults = {"tags": [], "status": "draft", "route_revision": 0, "packing_state": {},
                "created_at": now, "updated_at": now}
    return Trip(**(defaults | fields))


def test_r9_patch_updates_brief_dates_and_city():
    from app.routers import trips
    from app.schemas import TripUpdate
    trip = _stored_trip(id=5, user_id=1, title="Казань", destination="Казань",
                start_date=date(2030, 6, 14), end_date=date(2030, 6, 16),
                meta={"stage": "ideas", "brief": {"destination": "Казань", "start_date": "2030-06-14",
                                                  "end_date": "2030-06-16", "days": 3, "travelers": 2}})
    session = mock.MagicMock()
    session.commit = mock.AsyncMock()
    user = SimpleNamespace(id=1, preferences={})
    body = TripUpdate(start_date=date(2030, 6, 21), end_date=date(2030, 6, 23), destination="Свияжск")
    with mock.patch.object(trips, "_get_own_trip", mock.AsyncMock(return_value=trip)), \
         mock.patch.object(trips.scheduler, "recalculate", mock.AsyncMock(return_value=trip)), \
         mock.patch.object(trips.prefetch, "after_form") as after_form:
        asyncio.run(trips.update_trip(5, body, user, session))
    assert trip.meta["brief"] == {"destination": "Свияжск", "start_date": "2030-06-21", "end_date": "2030-06-23",
                                  "days": 3, "travelers": 2}
    assert trip.meta["stage"] == "ideas"
    sent = after_form.call_args.args[0]
    assert (sent["start_date"], sent["end_date"]) == (date(2030, 6, 21), date(2030, 6, 23))
    session.commit.assert_awaited_once()


def test_r9_patch_title_only_keeps_brief_and_no_brief_is_not_created():
    from app.routers import trips
    from app.schemas import TripUpdate
    brief = {"destination": "Казань", "start_date": "2030-06-14"}
    trip = _stored_trip(id=5, user_id=1, title="Казань", destination="Казань", meta={"brief": dict(brief)})
    bare = _stored_trip(id=6, user_id=1, title="x", destination="Казань", meta={"stage": "planned"})
    session = mock.MagicMock()
    session.commit = mock.AsyncMock()
    user = SimpleNamespace(id=1, preferences={})
    for t, body in ((trip, TripUpdate(title="Выходные")), (bare, TripUpdate(start_date=date(2030, 1, 1)))):
        with mock.patch.object(trips, "_get_own_trip", mock.AsyncMock(return_value=t)), \
             mock.patch.object(trips.scheduler, "recalculate", mock.AsyncMock(return_value=t)), \
             mock.patch.object(trips.route_history, "record", mock.AsyncMock()), \
             mock.patch.object(trips.prefetch, "after_form"):
            asyncio.run(trips.update_trip(t.id, body, user, session))
    assert trip.meta["brief"] == brief
    assert bare.meta == {"stage": "planned"}


# ---------- R7: изолированное место не становится днём из одного пункта ----------

def _vyborg():
    center = [(60.7130, 28.7290), (60.7160, 28.7400), (60.7150, 28.7330), (60.7170, 28.7360),
              (60.7145, 28.7420), (60.7125, 28.7350)]
    rows = [{"id": f"c{n}", "title": f"Центр {n}", "lat": lat, "lon": lon, "category": "архитектура"}
            for n, (lat, lon) in enumerate(center)]
    rows.append({"id": "monrepo", "title": "Парк Монрепо", "lat": 60.7330, "lon": 28.7290, "category": "парк"})
    return rows


def test_r7_isolated_place_does_not_make_single_stop_day():
    result = assemble_data(_vyborg(), days=2, city="Выборг")
    counts = [len(d["items"]) for d in result["days"]]
    assert len(counts) == 2 and min(counts) >= 2, counts
    titles = [i["title"] for d in result["days"] for i in d["items"]]
    assert len(titles) == len(set(titles))


def test_r7_well_separated_districts_still_get_own_days():
    rows = [{"id": f"a{n}", "title": f"A{n}", "lat": 55.75 + n * 0.002, "lon": 37.60} for n in range(3)]
    rows += [{"id": f"b{n}", "title": f"B{n}", "lat": 55.80 + n * 0.002, "lon": 37.70} for n in range(3)]
    result = assemble_data(rows, days=2, city="Город")
    days = [{i["title"][0] for i in d["items"]} for d in result["days"]]
    assert sorted(map(sorted, days)) == [["A"], ["B"]]
