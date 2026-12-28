"""Multi-turn product scenarios with real context, editor and scheduling."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from test_place_requests import itinerary, persistence
from test_trip_assistant import cafe, snapshot

from app import dialogue, place_requests, trip_answers, trip_context, turn, visit_conversation, visit_search
from app.chat_consultation import answer_question


async def search(t, state, message, session=None):
    intent = await turn.interpret(message, t, [], state)
    return await place_requests.handle(session, t, intent, state, None, message)


@pytest.mark.asyncio
async def test_empty_results_keep_task_and_category_change_keeps_constraints(monkeypatch):
    t, state = itinerary(), dict(day=1)
    request = turn.PlaceRequest(kind="кафе", meal="lunch", free_slot=True, feature="терраса", radius_km=1.25)
    find = AsyncMock(side_effect=[([], "Нет совпадений."), ([cafe()], ""), ([cafe()], "")])
    monkeypatch.setattr(visit_search, "find", find)
    reply, _, changed = await place_requests.handle(
        None, t, turn.Turn(actions=["places"], place_requests=[request]), state, None, "Найди кафе на обед с террасой"
    )
    assert not changed and "Условия поиска сохранены" in reply and state["last"] == "places"
    assert not state["options"] and state["place_tasks"][0]["request"]["meal"] == "lunch"
    await search(t, state, "Лучше ресторан")
    args = find.await_args.args
    assert args[2].kind == "ресторан" and args[2].feature == "терраса"
    assert args[2].meal == "lunch" and args[2].radius_km == 1.25 and args[3] == 1
    assert state["option_requests"][0]["slot"]["start"] == 720
    await search(t, state, "Еще два")
    assert find.await_args.args[2].count == 2 and find.await_args.args[4]


@pytest.mark.asyncio
async def test_comparison_then_not_farther_then_add_keeps_lunch_slot(monkeypatch):
    t, state = itinerary(), dict(day=1)
    session = persistence(monkeypatch, t)
    close = {**cafe(), "id": "close", "title": "Ближнее кафе", "lat": 55.751}
    far = {**cafe(), "id": "far", "title": "Дальнее кафе", "lat": 55.85}
    alternative = {**cafe(), "id": "alternative", "title": "Другой ресторан", "lat": 55.7505}
    find = AsyncMock(side_effect=[([far, close], ""), ([alternative], "")])
    monkeypatch.setattr(visit_search, "find", find)
    before = {r.id: r.start_time for r in t.items}
    await search(t, state, "Давай выберем заведение для обеда в свободный перерыв", session)
    reply, _, changed = await search(t, state, "Какое кафе самое удобное по маршруту?", session)
    assert not changed and "Удобнее вариант 2" in reply
    assert "дороги примерно на" in reply and "мин меньше, чем у варианта 1" in reply
    reply, _, changed = await search(t, state, "А что-нибудь другое, но не дальше", session)
    assert not changed and "не дальше" in reply
    intent = find.await_args.args[2]
    assert intent.meal == "lunch" and 0 < intent.max_distance_km < 0.2
    assert find.await_args.args[3] == 1 and find.await_count == 2
    reply, _, changed = await search(t, state, "Добавь вариант 1", session)
    assert changed and "Другой ресторан" in reply and "Внутри перерыва 12:00–14:00" in reply
    assert "Время остальных посещений этого дня не изменилось" in reply
    assert {r.id: r.start_time for r in t.items if r.id in before} == before
    assert not state["place_tasks"]


def test_not_farther_is_enforced_below_default_minimum_radius():
    t = itinerary()
    close = {**cafe(), "lat": 55.7501}
    further = {**cafe(), "id": "b", "title": "Дальше", "lat": 55.7505}
    state = dict(options=[close], recommended_option=1)
    limit, note = visit_conversation.distance_limit(t, state, dict(meal="lunch", radius_km=2.5), 1)
    assert note is None and 0 < limit < 0.1
    found = visit_search.rank(
        [close, further], turn.Turn(kind="кафе", max_distance_km=limit), (55.75, 37.61), [], set(), (55.75, 37.61)
    )
    assert found == [close]


@pytest.mark.asyncio
async def test_explicit_day_refinement_gets_new_slot_and_clears_day_exclusions(monkeypatch):
    t, state = itinerary(), dict(day=1)
    second = deepcopy(t.meta["schedule"]["days"][0])
    second["day"] = 2
    second["events"][1].update(start=780, end=900, id="free:2")
    t.meta["schedule"]["days"].append(second)
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    await search(t, state, "Найди кафе на обед")
    reply, _, changed = await search(t, state, "А на второй день?")
    assert not changed and "День 2" in reply and "13:00–15:00" in reply
    assert find.await_args.args[3] == 2 and not find.await_args.args[4]
    assert state["option_requests"][0]["day"] == 2


@pytest.mark.asyncio
async def test_rejected_lunch_can_be_previewed_shorter_then_explicitly_saved(monkeypatch):
    t, state = itinerary(), dict(day=1)
    t.meta["schedule"]["days"][0]["events"][1]["end"] = 765
    session = persistence(monkeypatch, t)
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    await search(t, state, "Найди кафе на обед", session)
    original = snapshot(t)
    reply, _, changed = await search(t, state, "Проверь вариант 1 на 60 минут", session)
    assert not changed and "Проверь вариант 1 на 30 минут" in reply and snapshot(t) == original
    reply, _, changed = await search(t, state, "Проверь вариант 1 на 30 минут", session)
    assert not changed and "помещается" in reply and snapshot(t) == original
    reply, _, changed = await search(t, state, "Добавь вариант 1", session)
    assert changed and "12:00–12:30" in reply
    added = next(r for r in t.items if r.title == cafe()["title"])
    assert added.data["duration_min"] == 30


@pytest.mark.asyncio
async def test_named_meal_preview_never_calls_mutator(monkeypatch):
    t, state = itinerary(), dict(day=1)
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    apply = AsyncMock(side_effect=AssertionError("Preview cannot write"))
    monkeypatch.setattr(place_requests, "apply_choice", apply)
    request = turn.PlaceRequest(action="add", query=cafe()["title"], meal="lunch")
    _, cards, changed = await place_requests.handle(
        None,
        t,
        turn.Turn(actions=["preview"], place_requests=[request]),
        state,
        None,
        "Можно ли добавить кафе на обед?",
    )
    assert cards and not changed
    apply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,expected",
    [
        ("Насколько насыщенный первый день?", ["посещений — 3", "около 40 мин", "перерывов — 120 мин"]),
        ("Где самый длинный переезд в день 1?", ["25 мин", "11:00–11:25"]),
        ("Когда будет время отдохнуть в день 1?", ["12:00–14:00", "120 мин"]),
    ],
)
async def test_day_answers_use_saved_metrics_without_llm_or_search(monkeypatch, message, expected):
    t = itinerary()
    t.meta["schedule"]["days"][0]["events"].extend(
        [
            dict(kind="transfer", start=660, end=685, title="Музей → центр"),
            dict(kind="transfer", start=900, end=915, title="Центр → галерея"),
        ]
    )
    t.meta["_dialog"] = dict(pending_visit_question=dict(kind="time"), day=2)
    original = deepcopy(t.items)
    monkeypatch.setattr(turn.llm, "complete_json", AsyncMock(side_effect=AssertionError("No model expected")))
    assert dialogue.question(message)
    assert visit_conversation.classify(message, t.meta["_dialog"]).actions == ["question"]
    result, cards = await answer_question(t, [], message, selected_day=2)
    assert all(value in result.output.reply for value in expected)
    assert not cards and t.items == original and "pending_visit_question" not in t.meta["_dialog"]


def test_day_metrics_do_not_invent_transfers_or_double_count_overlapping_breaks():
    t = itinerary()
    d = t.meta["schedule"]["days"][0]
    d["events"].append(dict(kind="rest", start=750, end=800))
    d["unscheduled"] = [99]
    facts = trip_answers.day_facts(d)
    assert facts["travel_minutes"] is None and facts["rest_minutes"] == 120
    reply = trip_answers.day_answer(t.meta["schedule"], "Насколько насыщенный день?")
    assert "дорога ещё не рассчитана" in reply and "оценка неполная" in reply
    assert trip_answers.day_answer(None, "Когда можно отдохнуть?").startswith("Сохранённого расписания")
    assert trip_context.question_context(t, 1)["day_metrics"][0] == facts


def test_recommendation_gives_exact_difference_not_quality_claims():
    rows = [
        dict(number=i, title=f"Кафе {i}", feasible=True, start="12:00", end="13:00", shifted=[], travel_minutes=m)
        for i, m in [(1, 25), (2, 40)]
    ]
    reply, number = trip_answers.comparison(rows)
    assert number == 1 and "на 15 мин меньше" in reply
    assert all(word not in reply for word in ("вкуснее", "дешевле", "рейтинг"))
    rows[1]["travel_minutes"] = 25
    reply, number = trip_answers.comparison(rows)
    assert number is None and "нет однозначно лучшего" in reply


def test_mutation_summary_reports_actual_shift_instead_of_claiming_unchanged():
    from datetime import time

    t = itinerary()
    before = snapshot(t)
    t.items[0].start_time = time(10, 30)
    reply = trip_answers.change_receipt(t, before, t.items[1])
    assert "10:00 → 10:30" in reply and "не изменилось" not in reply
