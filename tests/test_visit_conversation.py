"""Conversational search with real scheduling and isolated provider boundaries."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_trip_assistant import cafe, item, snapshot, trip

from app import dialogue, turn, visit_search
from app import visit_conversation as conversation


@pytest.mark.parametrize(
    "message,kind",
    [
        ("Сколько времени на музей?", "duration"),
        ("Что после музея?", "after"),
        ("Что перед музеем?", "before"),
        ("Во сколько идем в музей?", "time"),
    ],
)
@pytest.mark.asyncio
async def test_saved_questions_bypass_model_and_work_without_coordinates(message, kind, monkeypatch):
    monkeypatch.setattr(turn.llm, "complete_json", AsyncMock(side_effect=AssertionError("No model needed")))
    t = trip(item())
    t.items[0].lat = t.items[0].lon = None
    state = {}
    intent = await turn.interpret(message, t, [], state)
    assert intent.actions == ["visit_question"] and intent.visit_question == kind
    before = snapshot(t)
    answer = conversation.answer_visit(t, intent, state, 1)
    assert "Музей искусства" in answer
    assert state["focus"] == 1 and snapshot(t) == before


def test_ambiguous_visit_clarification_keeps_day():
    t = trip(item(), item(2, "Музей истории"))
    for row in t.items:
        row.day = 2
    state = {}
    intent = conversation.classify("Сколько времени на музей во второй день?", state)
    assert intent.subject == "музей"
    answer = conversation.answer_visit(t, intent, state, 2)
    assert "Какое посещение" in answer and state["day"] == 2
    followup = conversation.classify("Музей истории", state)
    assert "60 мин" in conversation.answer_visit(t, followup, state, 2)
    assert "pending_visit_question" not in state


def test_two_references_need_choice_and_resume_search():
    t = trip(item(), item(2, "Галерея", 900))
    state = {}
    conversation.answer_visit(t, conversation.classify("Что после музея?", state), state, 1)
    request = turn.Turn(actions=["places"], kind="кафе", count=2, duration_minutes=45)
    _, note = conversation.prepare_search(t, request, state, 1, "Найди кафе рядом")
    assert "Музей искусства" in note and "Галерея" in note
    request = conversation.classify("с музеем", state)
    request, note = conversation.prepare_search(t, request, state, 1, "с музеем")
    assert note is None and request.near == "Музей искусства"
    assert request.count == 2 and request.duration_minutes == 45
    assert "pending_search" not in state


def search_state(**overrides):
    prior = turn.Turn(
        actions=["places"], kind="кафе", near="музея", after="музея", count=3, duration_minutes=45, feature="терраса"
    ).model_dump()
    prior.update(overrides)
    return dict(last="places", places=prior, day=1, options=[cafe()])


def test_refine_preserves_constraints_and_resets_category_specific_filters():
    t = trip(item())
    state = search_state()
    request = conversation.classify("Поближе", state)
    request, note = conversation.prepare_search(t, request, state, 1, "Поближе")
    assert note is None and request.radius_km == 1.25
    assert request.after == "музея" and request.duration_minutes == 45 and request.feature == "терраса"
    state["places"] = request.model_dump()
    request, _ = conversation.prepare_search(t, conversation.classify("Лучше парк", state), state, 1, "Лучше парк")
    assert request.kind == "парк" and request.feature == "" and request.query == ""
    assert request.near == "Музей искусства" and request.after == "музея"
    assert request.radius_km == 1.25


def test_closer_without_anchor_asks_and_retains_radius():
    t = trip(item())
    state = search_state(near="", after="")
    _, note = conversation.prepare_search(t, conversation.classify("Поближе", state), state, 1, "Поближе")
    assert "ориентир" in note
    request = conversation.classify("Музей искусства", state)
    request, note = conversation.prepare_search(t, request, state, 1, "Музей искусства")
    assert note is None and request.radius_km == 1.25


def test_radius_is_applied_to_actual_rank():
    near = cafe()
    far = {**cafe(), "id": "far", "title": "Дальняя кофейня", "lat": 55.765}
    kwargs = dict(center=(55.75, 37.61), path=[], excluded=set(), anchor=(55.75, 37.61))
    assert len(visit_search.rank([near, far], turn.Turn(kind="кафе"), **kwargs)) == 2
    assert visit_search.rank([near, far], turn.Turn(kind="кафе", radius_km=1.25), **kwargs) == [near]


@pytest.mark.asyncio
async def test_more_preserves_filters_and_requested_count(monkeypatch):
    t = trip(item())
    state = search_state()
    state["seen"] = ["прошлый вариант"]
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    _, changed = await dialogue.place_action(
        None, t, snapshot(t), conversation.classify("Еще два", state), state, 1, "Еще два", []
    )
    args = find.await_args.args
    assert not changed and args[2].count == 2 and args[2].duration_minutes == 45
    assert args[2].near == "Музей искусства" and args[4] == ["прошлый вариант"]


@pytest.mark.asyncio
async def test_comparison_real_scheduler_preserves_numbering_state_and_route():
    t = trip(item(), item(2, "Галерея", 900, locked_time="15:00"))
    state = search_state(feature="")
    state["options"] = [
        cafe(),
        {**cafe(), "id": "b", "title": "Другой вариант"},
        {**cafe(), "id": "c", "title": "Дальнее кафе", "lat": 55.76},
    ]
    before, original = snapshot(t), deepcopy(state)
    intent = conversation.classify("Сравни первый и третий", state)
    answer = await conversation.compare(t, before, intent, state, 1)
    assert "1. «Кофейня" in answer and "3. «Дальнее кафе" in answer
    assert "2. " not in answer and "по прямой" in answer and "помещается" in answer
    assert "вариант 1" in answer
    assert snapshot(t) == before and state == {**original, "recommended_option": 1}


@pytest.mark.asyncio
async def test_comparison_invalid_numbers_and_no_options():
    t = trip(item())
    state = search_state()
    answer = await conversation.compare(t, snapshot(t), turn.Turn(option_numbers=[1, 9]), state, 1)
    assert "номера из последнего" in answer
    answer = await conversation.compare(t, snapshot(t), turn.Turn(), {}, 1)
    assert "хотя бы два" in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_handle_comparison_is_read_only_even_with_model_extra_actions(monkeypatch, stale):
    from app.routers import chat as api

    t = trip(item())
    state = search_state(feature="")
    state.update(options=[cafe(), {**cafe(), "id": "b", "title": "Второе кафе"}], revision="old" if stale else "fresh")
    t.meta["_dialog"] = state
    original = snapshot(t)
    monkeypatch.setattr(
        turn,
        "interpret",
        AsyncMock(
            return_value=turn.Turn(actions=["compare_places", "add", "parameters", "hotel"], travelers=9, budget=999)
        ),
    )
    monkeypatch.setattr(dialogue.service, "revision", lambda _: "fresh")
    monkeypatch.setattr(dialogue.versions, "snapshot", snapshot)
    monkeypatch.setattr(dialogue.versions, "reload_trip", AsyncMock(return_value=t))
    monkeypatch.setattr(api, "_lock_active_chat_trip", AsyncMock())
    monkeypatch.setattr(api, "check_revision", lambda *_: None)

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        assert not kwargs.get("changed")
        return SimpleNamespace(reply=reply)

    monkeypatch.setattr(api, "_save_consultation", save)
    session = SimpleNamespace(flush=AsyncMock())
    body = SimpleNamespace(
        message="Сравни варианты",
        preview_only=False,
        option_token=None,
        parameter_update=False,
        brief=None,
        trip_id=1,
        expected_revision=None,
        selected_day=1,
    )
    response, _ = await dialogue.handle(session, SimpleNamespace(id=1), t, body, [])
    assert ("Маршрут изменился" if stale else "предварительный расчёт") in response.reply
    assert snapshot(t)["items"] == original["items"] and t.meta["brief"] == original["meta"]["brief"]


def test_ambiguous_after_reference_clarification_keeps_placement():
    t = trip(item(), item(2, "Музей истории"))
    state = {}
    request = turn.Turn(actions=["places"], kind="кафе", after="музея")
    _, note = conversation.prepare_search(t, request, state, 1, "Найди кафе после музея")
    assert "несколько" in note
    request = conversation.classify("Музей истории", state)
    request, note = conversation.prepare_search(t, request, state, 1, "Музей истории")
    assert note is None and request.after.casefold() == "музей истории"


@pytest.mark.asyncio
async def test_whole_dialogue_question_clarification_refinement_and_comparison(monkeypatch):
    from contextlib import asynccontextmanager

    from app.routers import chat as api

    t = trip(item(), item(2, "Галерея", 900, locked_time="15:00"))
    original = snapshot(t)
    interpret = turn.interpret

    async def parse(message, trip, history, state):
        if message == "Найди кафе рядом":
            return turn.Turn(actions=["places"], kind="кафе")
        return await interpret(message, trip, history, state)

    monkeypatch.setattr(turn, "interpret", parse)
    monkeypatch.setattr(dialogue.service, "revision", lambda _: "fresh")
    monkeypatch.setattr(dialogue.versions, "snapshot", snapshot)
    monkeypatch.setattr(dialogue.versions, "reload_trip", AsyncMock(return_value=t))
    monkeypatch.setattr(api, "_lock_active_chat_trip", AsyncMock())
    monkeypatch.setattr(api, "check_revision", lambda *_: None)

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        assert not kwargs.get("changed")
        return SimpleNamespace(reply=reply)

    monkeypatch.setattr(api, "_save_consultation", save)

    async def search(session, trip, intent, day, seen, message):
        assert day == 1 and intent.near == "Музей искусства"
        prefix = "Ближе" if intent.radius_km < 2.5 else "Кафе"
        return [
            {**cafe(), "id": f"{prefix}:{n}", "title": f"{prefix} {n}", "lat": 55.7501 + n * 0.001}
            for n in range(1, intent.count + 1)
        ], ""

    find = AsyncMock(side_effect=search)
    monkeypatch.setattr(visit_search, "find", find)

    class Session:
        async def flush(self):
            pass

        @asynccontextmanager
        async def begin_nested(self):
            yield

    async def ask(message):
        body = SimpleNamespace(
            message=message,
            preview_only=False,
            option_token=None,
            parameter_update=False,
            brief=None,
            trip_id=1,
            expected_revision=None,
            selected_day=1,
        )
        response, _ = await dialogue.handle(Session(), SimpleNamespace(id=1), t, body, [])
        assert snapshot(t)["items"] == original["items"]
        return response.reply

    assert "60 мин" in await ask("Сколько времени на музей?")
    assert "Галерея" in await ask("Что после музея?")
    assert "Рядом с каким" in await ask("Найди кафе рядом")
    find.assert_not_awaited()
    assert "1. Кафе 1" in await ask("с музеем")
    assert "1.25 км" in await ask("Поближе")
    assert "предварительный расчёт" in await ask("Сравни первый и второй")
    assert find.await_count == 2
    assert len(t.items) == 2


@pytest.mark.parametrize("message", ["Сколько времени на дорогу в день 1?", "что в третий день?", "Что завтра?"])
def test_schedule_questions_are_not_stolen_by_pending_clarifications(message):
    for key, pending in [
        ("pending_visit_question", dict(kind="duration", day=1)),
        ("pending_search", turn.Turn(actions=["places"], kind="кафе").model_dump()),
    ]:
        state = {key: pending}
        intent = conversation.classify(message, state)
        assert intent is None or intent.actions == ["question"]
        assert dialogue.question(message)


def test_coffee_after_dinner_permission_requires_positive_request():
    from app import visit_preview

    t = trip(item())
    assert visit_preview.explicit_after_food("Добавь кофе после ужина", t, 1)
    assert not visit_preview.explicit_after_food("Добавь кофе, но не после ужина", t, 1)
    assert not visit_preview.explicit_after_food("Добавь кафе", t, 1)
