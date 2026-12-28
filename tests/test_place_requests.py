from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_trip_assistant import cafe, item, snapshot, trip

from app import dialogue, place_requests, turn, visit_search

FIRST = (
    "1. Добавь место для обеда, в расписании во время свободного перерыва, 2) "
    "вместо Alie хочу другое заведение, какие варианты можешь предложить?"
)
SECOND = "давай заменим Aile на Корчма Млин и найдем еще заведение для обеда"


def itinerary():
    t = trip(item(), item(2, "Aile", 1080), item(3, "Галерея", 960))
    t.items[1].data.update(meal="dinner", category="food")
    t.items[2].position = 2
    t.items[1].position = 3
    t.meta["schedule"] = dict(
        timezone="Europe/Moscow",
        days=[
            dict(
                day=1,
                events=[
                    dict(id="museum", visit_id=1, kind="place", start=600, end=660),
                    dict(id="free:1", visit_id=None, kind="free_time", start=720, end=840),
                    dict(id="gallery", visit_id=3, kind="place", start=960, end=1020),
                    dict(id="dinner", visit_id=2, kind="restaurant", start=1080, end=1140),
                ],
                unscheduled=[],
            )
        ],
    )
    for event in t.meta["schedule"]["days"][0]["events"]:
        event["title"] = next((r.title for r in t.items if r.id == event.get("visit_id")), "Свободное время")
    return t


@pytest.mark.parametrize(
    "message,actions", [(FIRST, ["add", "search"]), (SECOND, ["replace", "search"]), ("найди кафе на обед", ["search"])]
)
@pytest.mark.asyncio
async def test_user_requests_keep_each_task_without_model(message, actions):
    intent = await turn.interpret(message, itinerary(), [], dict(day=1))
    assert [r.action for r in intent.place_requests] == actions
    if message == SECOND:
        assert intent.place_requests[0].query == "Корчма Млин"
    assert any(r.meal == "lunch" and not r.query for r in intent.place_requests)


@pytest.mark.asyncio
async def test_two_groups_have_global_numbers_and_correct_replacement_targets(monkeypatch):
    t = itinerary()
    original = snapshot(t)
    state = dict(day=1)
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    intent = await turn.interpret(FIRST, t, [], state)
    answer, cards, changed = await place_requests.handle(None, t, intent, state, None, FIRST)
    assert not changed and snapshot(t) == original
    assert "День 1, обед (12:00–14:00)" in answer
    assert "замена «Aile»" in answer and "1. " in answer and "2. " in answer
    assert state["option_requests"][0]["request"]["meal"] == "lunch"
    assert state["option_requests"][1]["request"]["target"] == "Aile"
    assert all(c.args[3] == 1 for c in find.await_args_list)


def test_fuzzy_target_never_silently_replaces_a_visit():
    row, note = place_requests.target_visit(itinerary(), "Alie", 1)
    assert row is None and "Aile" in note


def test_multiple_free_slots_do_not_guess():
    t = itinerary()
    t.meta["schedule"]["days"][0]["events"].append(dict(id="free:2", kind="free_time", start=870, end=930))
    slot, note = place_requests.meal_slot(t, 1, "lunch", True)
    assert slot is None and "несколько" in note


@pytest.mark.asyncio
async def test_search_meal_purpose_is_not_a_name_or_description_filter(monkeypatch):
    from app.hybrid import world

    t = itinerary()
    monkeypatch.setattr(world, "city_info", AsyncMock(return_value=dict(lat=55.75, lon=37.61)))
    monkeypatch.setattr(visit_search.route_edit, "_candidates", AsyncMock(return_value=[cafe()]))
    intent = turn.Turn(query="кафе на обед", feature="обед", count=1)
    found, _ = await visit_search.find(None, t, intent, 1, [], "найди кафе на обед")
    assert found and intent.query == "" and intent.feature == "" and intent.meal == "lunch"


class MemorySession:
    def __init__(self, t):
        self.trip = t
        self.counter = 100

    def add(self, row):
        self.counter += 1
        row.id = self.counter
        self.trip.items.append(row)

    async def flush(self):
        pass

    async def delete(self, row):
        self.trip.items.remove(row)


def persistence(monkeypatch, t):
    from app import route_history

    monkeypatch.setattr(dialogue.versions, "reload_trip", AsyncMock(return_value=t))
    monkeypatch.setattr(dialogue.versions, "snapshot", snapshot)
    monkeypatch.setattr(dialogue.versions, "remember", lambda *_: None)
    monkeypatch.setattr(route_history, "record", AsyncMock())
    return MemorySession(t)


@pytest.mark.asyncio
async def test_explicit_replacement_and_lunch_search_use_real_editor(monkeypatch):
    t = itinerary()
    session = persistence(monkeypatch, t)
    replacement = {**cafe(), "id": "mlyn", "title": "Корчма Млин", "category": "restaurant"}
    find = AsyncMock(side_effect=[([replacement], ""), ([cafe()], "")])
    monkeypatch.setattr(visit_search, "find", find)
    state = dict(day=1)
    intent = await turn.interpret(SECOND, t, [], state)
    answer, cards, changed = await place_requests.handle(session, t, intent, state, None, SECOND)
    assert changed and "Заменил «Aile»" in answer and "обед" in answer
    assert not any(r.title == "Aile" for r in t.items)
    new = next(r for r in t.items if r.title == "Корчма Млин")
    assert new.day == 1 and new.data["meal"] == "dinner" and new.data["duration_min"] == 60
    assert len(cards) == 1 and state["option_requests"][0]["request"]["meal"] == "lunch"


@pytest.mark.asyncio
async def test_lunch_choice_uses_saved_gap_and_does_not_shift_visits(monkeypatch):
    t = itinerary()
    session = persistence(monkeypatch, t)
    before = {r.id: r.start_time for r in t.items}
    slot, _ = place_requests.meal_slot(t, 1, "lunch", True)
    request = turn.PlaceRequest(action="add", kind="кафе", meal="lunch", free_slot=True)
    note, created_id = await place_requests.apply_choice(session, t, cafe(), request, 1, slot, "Добавь первый вариант")
    assert "Добавил" in note
    new = next(r for r in t.items if r.title == cafe()["title"])
    assert new.id == created_id
    assert new.data["meal"] == "lunch" and new.day == 1
    assert 720 <= new.start_time.hour * 60 + new.start_time.minute <= 780
    assert {r.id: r.start_time for r in t.items if r.id in before} == before


@pytest.mark.asyncio
async def test_meal_preview_is_read_only_and_numeric_followup_does_not_commit(monkeypatch):
    t = itinerary()
    session = persistence(monkeypatch, t)
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    state = dict(day=1)
    intent = await turn.interpret("найди кафе на обед", t, [], state)
    await place_requests.handle(session, t, intent, state, None, "найди кафе на обед")
    before = snapshot(t)
    answer, _, changed = await place_requests.handle(
        session, t, turn.Turn(actions=["preview"], number=1), state, None, "Успеем добавить первый вариант?"
    )
    assert not changed and "помещается" in answer and snapshot(t) == before
    answer, _, changed = await place_requests.handle(
        session, t, turn.Turn(actions=["choose"], number=1), state, None, "1"
    )
    assert not changed and "После проверки" in answer and snapshot(t) == before


@pytest.mark.asyncio
async def test_alternative_choice_replaces_instead_of_adding_and_retains_lunch_options(monkeypatch):
    t = itinerary()
    session = persistence(monkeypatch, t)
    replacement = {**cafe(), "id": "other", "title": "Другой ресторан", "category": "restaurant"}
    monkeypatch.setattr(visit_search, "find", AsyncMock(side_effect=[([cafe()], ""), ([replacement], "")]))
    state = dict(day=1)
    intent = await turn.interpret(FIRST, t, [], state)
    await place_requests.handle(session, t, intent, state, None, FIRST)
    answer, cards, changed = await place_requests.handle(
        session, t, turn.Turn(actions=["choose"], number=2), state, None, "2"
    )
    assert changed and "Заменил «Aile»" in answer and len(t.items) == 3
    assert len(cards) == 1 and state["option_requests"][0]["request"]["meal"] == "lunch"


@pytest.mark.asyncio
async def test_more_keeps_meal_and_day_and_excludes_shown(monkeypatch):
    t = itinerary()
    state = dict(day=1)
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    intent = await turn.interpret("найди кафе на обед", t, [], state)
    await place_requests.handle(None, t, intent, state, None, "найди кафе на обед")
    intent = await turn.interpret("Еще два", t, [], state)
    await place_requests.handle(None, t, intent, state, None, "Еще два")
    args = find.await_args.args
    assert args[2].meal == "lunch" and args[2].count == 2 and args[3] == 1 and args[4]


@pytest.mark.asyncio
async def test_selected_day_survives_question_then_search(monkeypatch):
    from app.chat_consultation import answer_question

    t = itinerary()
    await answer_question(t, [], "Что по плану?", selected_day=1)
    assert t.meta["_dialog"]["day"] == 1
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    state = deepcopy(t.meta["_dialog"])
    intent = await turn.interpret("найди кафе на обед", t, [], state)
    await place_requests.handle(None, t, intent, state, None, "найди кафе на обед")
    assert find.await_args.args[3] == 1


@pytest.mark.asyncio
async def test_invalid_gap_rolls_back_whole_dialogue_change(monkeypatch):
    from contextlib import asynccontextmanager

    from app.routers import chat as api

    t = itinerary()
    # The lunch venue is too far to reach within this short gap without shifting visits.
    t.meta["schedule"]["days"][0]["events"][1]["end"] = 750
    candidate = {**cafe(), "lat": 55.95, "lon": 37.8}
    slot, _ = place_requests.meal_slot(t, 1, "lunch", True)
    request = turn.PlaceRequest(kind="кафе", meal="lunch", free_slot=True)
    t.meta["_dialog"] = dict(
        last="places",
        day=1,
        revision="fresh",
        options=[candidate],
        option_requests=[dict(request=request.model_dump(), day=1, slot=slot)],
    )
    original = snapshot(t)
    persistence(monkeypatch, t)

    class Session(MemorySession):
        @asynccontextmanager
        async def begin_nested(self):
            saved = deepcopy(t.__dict__)
            try:
                yield
            except Exception:
                t.__dict__.clear()
                t.__dict__.update(saved)
                raise

    monkeypatch.setattr(dialogue.service, "revision", lambda _: "fresh")
    monkeypatch.setattr(api, "_lock_active_chat_trip", AsyncMock())
    monkeypatch.setattr(api, "check_revision", lambda *_: None)

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        assert not kwargs.get("changed")
        return SimpleNamespace(reply=reply)

    monkeypatch.setattr(api, "_save_consultation", save)
    body = SimpleNamespace(
        message="Добавь вариант 1",
        preview_only=False,
        option_token=None,
        parameter_update=False,
        brief=None,
        trip_id=1,
        expected_revision=None,
        selected_day=1,
    )
    response, _ = await dialogue.handle(Session(t), SimpleNamespace(id=1), t, body, [])
    assert "не сохранены" in response.reply and snapshot(t) == original


@pytest.mark.asyncio
async def test_lunch_recommendation_pronoun_and_day_questions_through_dialogue(monkeypatch):
    from contextlib import asynccontextmanager

    from app.chat_consultation import answer_question
    from app.routers import chat as api

    t = itinerary()
    t.meta["brief"]["days"] = 3
    t.meta["schedule"]["days"].append(
        dict(
            day=3,
            events=[
                dict(id="third", visit_id=4, kind="place", start=600, end=660, title="Парк третьего дня"),
            ],
            unscheduled=[],
        )
    )
    persistence(monkeypatch, t)
    t.meta["_dialog"] = dict(day=1)
    candidates = [
        {**cafe(), "id": "far", "title": "Coffee Like", "lat": 55.85},
        {**cafe(), "id": "near", "title": "Пельмения"},
        {**cafe(), "id": "farther", "title": "Numi", "lat": 55.9},
    ]
    find = AsyncMock(return_value=(candidates, ""))
    monkeypatch.setattr(visit_search, "find", find)
    monkeypatch.setattr(turn.llm, "complete_json", AsyncMock(side_effect=AssertionError("No model expected")))
    monkeypatch.setattr(dialogue.service, "revision", lambda _: "fresh")
    monkeypatch.setattr(api, "_lock_active_chat_trip", AsyncMock())
    monkeypatch.setattr(api, "check_revision", lambda *_: None)

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        return SimpleNamespace(reply=reply, changed=kwargs.get("changed", False))

    monkeypatch.setattr(api, "_save_consultation", save)

    class Session(MemorySession):
        @asynccontextmanager
        async def begin_nested(self):
            saved = deepcopy(t.__dict__)
            try:
                yield
            except Exception:
                t.__dict__.clear()
                t.__dict__.update(saved)
                raise

    session = Session(t)

    async def ask(message):
        body = SimpleNamespace(
            message=message,
            preview_only=False,
            option_token=None,
            parameter_update=False,
            brief=None,
            trip_id=1,
            expected_revision=None,
            selected_day=None,
        )
        response, _ = await dialogue.handle(session, SimpleNamespace(id=1), t, body, [])
        if response is None:
            assert dialogue.question(message)
            result, _ = await answer_question(t, [], message)
            return result.output.reply
        return response.reply

    original = {r.id: r.start_time for r in t.items}
    reply = await ask("Давай выберем заведение для обеда в свободный перерыв")
    assert "12:00–14:00" in reply and len(t.items) == 3
    reply = await ask("какое кафе самое удобное по маршруту?")
    assert "Удобнее вариант 2" in reply and "Пельмения" in reply
    assert len(t.items) == 3 and find.await_count == 1
    reply = await ask("давай добавим его в свободное время")
    assert "Добавил «Пельмения»" in reply
    added = next(r for r in t.items if r.title == "Пельмения")
    assert added.data["meal"] == "lunch" and 720 <= added.start_time.hour * 60 + added.start_time.minute < 840
    assert {r.id: r.start_time for r in t.items if r.id in original} == original
    # Reproduce a pending clarification left by an older dialogue version.
    t.meta["_dialog"]["pending_visit_question"] = dict(kind="duration", day=1)
    reply = await ask("Сколько времени на дорогу в день 1?")
    assert "День 1" in reply and ("мин в пути" in reply or "переезды не рассчитаны" in reply)
    assert "pending_visit_question" not in t.meta["_dialog"]
    reply = await ask("что в третий день?")
    assert "День 3" in reply and "Не удалось определить посещение" not in reply
    assert find.await_count == 1


@pytest.mark.asyncio
async def test_tied_options_do_not_resolve_pronoun_to_first(monkeypatch):
    t = itinerary()
    persistence(monkeypatch, t)
    candidates = [cafe(), {**cafe(), "id": "second", "title": "Другое кафе"}]
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=(candidates, "")))
    state = dict(day=1)
    message = "Давай выберем заведение для обеда в свободный перерыв"
    intent = await turn.interpret(message, t, [], state)
    await place_requests.handle(None, t, intent, state, None, message)
    intent = await turn.interpret("какое кафе самое удобное по маршруту?", t, [], state)
    reply, _, changed = await place_requests.handle(
        None, t, intent, state, None, "какое кафе самое удобное по маршруту?"
    )
    assert not changed and "нет однозначно лучшего" in reply
    intent = await turn.interpret("давай добавим его в свободное время", t, [], state)
    assert intent.number is None
    reply, _, changed = await place_requests.handle(None, t, intent, state, None, "давай добавим его в свободное время")
    assert not changed and "номер" in reply and len(t.items) == 3


def test_flat_model_meal_search_keeps_slot_constraints():
    intent = turn.Turn(actions=["places"], kind="кафе", feature="терраса", count=2)
    result = place_requests.normalize_intent(intent, "Подбери кафе на обед с террасой в свободный перерыв", {})
    request = result.place_requests[0]
    assert request.meal == "lunch" and request.free_slot and request.feature == "терраса" and request.count == 2


@pytest.mark.asyncio
async def test_unscoped_free_time_addition_does_not_append_to_evening(monkeypatch):
    t = itinerary()
    mutation = AsyncMock(side_effect=AssertionError("Must clarify the slot first"))
    monkeypatch.setattr(dialogue.route_edit, "apply_operations", mutation)
    state = dict(last="places", options=[cafe()])
    reply, changed = await dialogue.place_action(
        None,
        t,
        snapshot(t),
        turn.Turn(actions=["choose"], number=1),
        state,
        1,
        "давай добавим его в свободное время",
        [],
    )
    assert not changed and "Уточните" in reply
    mutation.assert_not_awaited()


@pytest.mark.asyncio
async def test_coffee_after_dinner_requires_explicit_request_in_real_editor(monkeypatch):
    from contextlib import asynccontextmanager

    from app.routers import chat as api

    t = itinerary()
    persistence(monkeypatch, t)
    t.meta["_dialog"] = dict(
        last="places", day=1, options=[cafe()], places=turn.Turn(kind="кафе", after="Aile").model_dump()
    )
    original = snapshot(t)
    monkeypatch.setattr(dialogue.service, "revision", lambda _: "fresh")
    monkeypatch.setattr(api, "_lock_active_chat_trip", AsyncMock())
    monkeypatch.setattr(api, "check_revision", lambda *_: None)

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        return SimpleNamespace(reply=reply, changed=kwargs.get("changed", False))

    monkeypatch.setattr(api, "_save_consultation", save)

    class Session(MemorySession):
        @asynccontextmanager
        async def begin_nested(self):
            saved = deepcopy(t.__dict__)
            try:
                yield
            except Exception:
                t.__dict__.clear()
                t.__dict__.update(saved)
                raise

    body = SimpleNamespace(
        message="Добавь вариант 1",
        preview_only=False,
        option_token=None,
        parameter_update=False,
        brief=None,
        trip_id=1,
        expected_revision=None,
        selected_day=1,
    )
    response, _ = await dialogue.handle(Session(t), SimpleNamespace(id=1), t, body, [])
    assert not response.changed and "после ужина" in response.reply
    assert snapshot(t)["items"] == original["items"]
    monkeypatch.setattr(turn, "interpret", AsyncMock(return_value=turn.Turn(actions=["choose"], number=1)))
    body.message = "Добавь вариант 1 после ужина"
    response, _ = await dialogue.handle(Session(t), SimpleNamespace(id=1), t, body, [])
    assert response.changed and "Добавил" in response.reply


def test_flat_meal_normalization_does_not_promote_read_only_actions_to_addition():
    intent = turn.Turn(actions=["compare_places", "add"], kind="кафе", meal="lunch")
    result = place_requests.normalize_intent(intent, "Сравни кафе на обед", {})
    assert result.actions == ["compare_places", "add"] and not result.place_requests
