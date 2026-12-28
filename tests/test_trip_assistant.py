"""Offline scenarios: real context resolution and scheduling, mocked provider/DB boundaries."""

from copy import deepcopy
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import dialogue, trip_context, turn, visit_preview, visit_search
from app.chat_consultation import answer_question


def item(number=1, title="Музей искусства", start=600, **data):
    return SimpleNamespace(
        id=number,
        title=title,
        day=1,
        position=number,
        start_time=time(*divmod(start, 60)),
        kind="place",
        lat=55.75,
        lon=37.61,
        location_name=title,
        description=None,
        url=None,
        data=dict(duration_min=60, category="sight", hybrid_role="walk", **data),
    )


def trip(*items):
    return SimpleNamespace(
        id=1,
        destination="Москва",
        route_revision=None,
        start_date=None,
        end_date=None,
        items=list(items),
        meta=dict(brief=dict(days=2), timezone="Europe/Moscow", hybrid=dict(timezone="Europe/Moscow")),
    )


def snapshot(t):
    fields = (
        "id",
        "title",
        "day",
        "position",
        "start_time",
        "kind",
        "lat",
        "lon",
        "location_name",
        "description",
        "url",
        "data",
    )
    rows = deepcopy([{k: getattr(x, k) for k in fields} for x in t.items])
    for r in rows:
        r["start_time"] = r["start_time"].isoformat() if r["start_time"] else None
    return dict(items=rows, meta=deepcopy(t.meta))


def cafe(**fields):
    return dict(
        id="cafe:1", title="Кофейня у музея", category="кафе", lat=55.7501, lon=37.6101, visit_minutes=30, **fields
    )


@pytest.mark.parametrize(
    "message,expected", [("на второй день", 2), ("день 1", 1), ("во второй день", 2), ("на 2-й день", 2)]
)
def test_explicit_day_wins(message, expected):
    assert trip_context.day_number(trip(), message, 1) == expected


def test_relative_day_uses_trip_dates_and_rejects_missing_dates():
    t = trip()
    with pytest.raises(trip_context.ContextError, match="Даты"):
        trip_context.day_number(t, "а завтра?")
    t.start_date = date(2030, 5, 1)
    assert trip_context.day_number(t, "завтра", today=date(2030, 5, 1)) == 2
    with pytest.raises(trip_context.ContextError, match="нет дня"):
        trip_context.day_number(t, "послезавтра", today=date(2030, 5, 1))


def test_landmark_never_guesses_between_museums():
    t = trip(item(), item(2, "Музей истории"))
    with pytest.raises(trip_context.ContextError, match="несколько"):
        trip_context.landmark(t, "музея", 1)
    assert trip_context.landmark(t, "Музей истории", 1)["id"] == 2
    t.meta["_dialog"] = dict(focus=2)
    assert trip_context.landmark(t, "него", 1)["id"] == 2
    with pytest.raises(trip_context.ContextError):
        trip_context.landmark(t, "него", 2)


def test_missing_hotel_coordinates_are_not_guessed():
    with pytest.raises(trip_context.ContextError, match="координат"):
        trip_context.landmark(trip(), "отелем", 1)


def test_preview_is_read_only_and_respects_after_anchor():
    t = trip(item(), item(2, "Галерея", 900, locked_time="15:00"))
    before = snapshot(t)
    result = visit_preview.check(t, before, cafe(), 1, "музея")
    assert result["feasible"], result
    assert "11:00" <= result["start"] < result["end"] <= "15:00"
    assert "часы работы" in result["reply"]
    assert snapshot(t) == before
    assert t.items[1].start_time == time(15)


def test_impossible_after_anchor_is_rejected_without_writes():
    t = trip(item(start=1200, locked_time="20:00"))
    before = snapshot(t)
    place = cafe()
    place["visit_minutes"] = 240
    result = visit_preview.check(t, before, place, 1, "музея")
    assert not result["feasible"]
    assert snapshot(t) == before


def test_preview_rejects_unknown_anchor_and_invalid_day():
    t = trip(item())
    for day, after in ((1, "Несуществующий музей"), (9, "")):
        assert not visit_preview.check(t, snapshot(t), cafe(), day, after)["feasible"]


def test_same_named_branches_survive_deduplication():
    first = cafe()
    second = {**first, "id": "branch:2", "lon": 37.63}
    duplicate = {**first, "id": "provider:duplicate"}
    result = visit_search.rank([first, second, duplicate], turn.Turn(kind="кафе"), (55.75, 37.61), [], set())
    assert len(result) == 2


@pytest.mark.asyncio
async def test_search_uses_saved_landmark_without_external_resolution(monkeypatch):
    from app.hybrid import world

    t = trip(item())
    monkeypatch.setattr(world, "city_info", AsyncMock(return_value=dict(lat=55.75, lon=37.61)))
    monkeypatch.setattr(visit_search.route_edit, "_candidates", AsyncMock(return_value=[cafe()]))
    lookup = AsyncMock(side_effect=AssertionError("Saved landmark must not be geocoded again"))
    monkeypatch.setattr(visit_search.nearby_places, "resolve_address", lookup)
    result, _ = await visit_search.find(None, t, turn.Turn(kind="кафе", near="музея", count=1), 1, [], "Найди кафе")
    assert len(result) == 1
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_preview_keeps_duration_and_never_calls_mutator(monkeypatch):
    t = trip(item())
    state, cards = {}, []
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    mutate = AsyncMock(side_effect=AssertionError("Preview cannot mutate"))
    monkeypatch.setattr(dialogue.route_edit, "apply_operations", mutate)
    note, changed = await dialogue.place_action(
        None,
        t,
        snapshot(t),
        turn.Turn(actions=["places"], kind="кафе", after="музея", duration_minutes=45),
        state,
        1,
        "Найди кафе после музея на 45 минут",
        cards,
    )
    assert not changed and len(cards) == 1
    note, changed = await dialogue.place_action(
        None, t, snapshot(t), turn.Turn(actions=["preview"], number=1), state, 1, "Успеем добавить первый вариант?", []
    )
    assert not changed and "помещается" in note
    assert state["options"][0]["visit_minutes"] == 45
    assert state["places"]["after"] == "музея"
    mutate.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_without_candidate_only_clarifies(monkeypatch):
    t = trip(item())
    mutate = AsyncMock(side_effect=AssertionError("No selection"))
    monkeypatch.setattr(dialogue.route_edit, "apply_operations", mutate)
    note, changed = await dialogue.place_action(
        None, t, snapshot(t), turn.Turn(actions=["preview"]), dict(focus=1), 1, "Успеем добавить?", []
    )
    assert not changed and "Какое место" in note
    mutate.assert_not_awaited()


@pytest.mark.parametrize("message", ["Успеем добавить музей?", "Можно ли зайти в кафе?", "Поместится второй вариант?"])
def test_feasibility_questions_reach_read_only_handler(message):
    body = SimpleNamespace(message=message, preview_only=False, option_token=None, parameter_update=False, brief=None)
    assert dialogue.feasibility_question(message)
    assert dialogue.applicable(body, trip(item()), {})


@pytest.mark.asyncio
async def test_selected_day_question_reads_saved_schedule_without_llm(monkeypatch):
    from app import chat_consultation

    t = trip(item())
    t.meta["schedule"] = dict(
        days=[
            dict(day=n, events=[dict(kind="place", visit_id=n, title=f"Место {n}", start=600, end=660)], unscheduled=[])
            for n in (1, 2)
        ]
    )
    llm = AsyncMock(side_effect=AssertionError("Saved facts require no model"))
    monkeypatch.setattr(chat_consultation, "complete_json", llm)
    answer, _ = await answer_question(t, [], "Что по плану?", selected_day=2)
    assert "Место 2" in answer.output.reply and "Место 1" not in answer.output.reply
    llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_short_confirmation_is_parsed_without_llm():
    result = await turn.interpret("Добавь этот вариант", trip(item()), [], dict(last="places"))
    assert result.actions == ["choose"]


@pytest.mark.asyncio
async def test_numeric_choice_after_preview_remains_read_only(monkeypatch):
    t = trip(item())
    state = dict(last="places", options=[cafe()], places=dict(after="музея"), preview_pending=True)
    mutate = AsyncMock(side_effect=AssertionError("Numeric choice does not authorize preview application"))
    monkeypatch.setattr(dialogue.route_edit, "apply_operations", mutate)
    note, changed = await dialogue.place_action(
        None, t, snapshot(t), turn.Turn(actions=["choose"], number=1), state, 1, "1", []
    )
    assert not changed and "предварительный" in note
    mutate.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_then_explicit_add_uses_real_mutator_and_scheduler(monkeypatch):
    """Only persistence/history IO is replaced; edits, scheduler and verification are real."""
    from app import route_history

    t = trip(item(), item(2, "Галерея", 900, locked_time="15:00"))
    state = dict(last="places", options=[cafe()], places=dict(after="музея", duration_minutes=45))
    before = snapshot(t)
    note, changed = await dialogue.place_action(
        None, t, before, turn.Turn(actions=["preview"], number=1), state, 1, "Успеем добавить первый вариант?", []
    )
    assert not changed and snapshot(t) == before

    class MemorySession:
        def add(self, row):
            row.id = max(x.id for x in t.items) + 1
            t.items.append(row)

        async def flush(self):
            pass

        async def delete(self, row):
            t.items.remove(row)

    monkeypatch.setattr(dialogue.versions, "reload_trip", AsyncMock(return_value=t))
    monkeypatch.setattr(dialogue.versions, "snapshot", snapshot)
    monkeypatch.setattr(dialogue.versions, "remember", lambda *_: None)
    monkeypatch.setattr(route_history, "record", AsyncMock())
    note, changed = await dialogue.place_action(
        MemorySession(), t, before, turn.Turn(actions=["choose"]), state, 1, "Добавь этот вариант", []
    )
    assert changed, note
    added = next(x for x in t.items if x.title == cafe()["title"])
    assert added.data["duration_min"] == 45
    assert t.items[0].start_time < added.start_time < t.items[1].start_time
    assert t.items[1].start_time == time(15)
    assert state["last"] == "focus"
    assert len(t.items) == 3


def test_after_id_is_validated_by_edit_engine():
    from app.route_edit import _snapshot
    from app.route_edit_data import EditError, apply_edits

    t = trip(item(), item(2, "Галерея", 900))
    op = dict(action="add", name=cafe()["title"], day=1, after_id=999)
    with pytest.raises(EditError):
        apply_edits(_snapshot(t), [op], [cafe()], server_schedule=True)


def test_whole_trip_request_overrides_selected_day():
    assert trip_context.day_number(trip(), "Покажи весь маршрут", 2) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_dialogue_preview_suppresses_model_mutations_and_rejects_stale_options(monkeypatch, stale):
    from contextlib import asynccontextmanager

    from app.routers import chat as api

    t = trip(item())
    t.meta["_dialog"] = dict(
        last="places", options=[cafe()], places=dict(after="музея"), revision="old" if stale else "fresh"
    )
    original = deepcopy(t.meta["brief"])
    before_items = snapshot(t)["items"]
    monkeypatch.setattr(
        dialogue.turn,
        "interpret",
        AsyncMock(
            return_value=turn.Turn(actions=["preview", "parameters", "hotel"], number=1, budget=999, travelers=9)
        ),
    )
    monkeypatch.setattr(dialogue.service, "revision", lambda _: "fresh")
    monkeypatch.setattr(dialogue.versions, "snapshot", snapshot)
    monkeypatch.setattr(dialogue.versions, "reload_trip", AsyncMock(return_value=t))
    monkeypatch.setattr(api, "_lock_active_chat_trip", AsyncMock())
    monkeypatch.setattr(api, "check_revision", lambda *_: None)

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        return SimpleNamespace(reply=reply)

    monkeypatch.setattr(api, "_save_consultation", save)
    search = AsyncMock(side_effect=AssertionError("A preview must not search bookings"))
    monkeypatch.setattr(dialogue.offers, "search", search)

    class Session:
        async def flush(self):
            pass

        @asynccontextmanager
        async def begin_nested(self):
            yield

    body = SimpleNamespace(
        message="Успеем добавить первый вариант?",
        preview_only=False,
        option_token=None,
        parameter_update=False,
        brief=None,
        trip_id=1,
        expected_revision=None,
        selected_day=1,
    )
    response, form = await dialogue.handle(Session(), SimpleNamespace(id=1), t, body, [])
    assert form is None
    assert ("Маршрут изменился" if stale else "предварительный расчёт") in response.reply
    assert t.meta["brief"] == original
    assert snapshot(t)["items"] == before_items
    search.assert_not_awaited()
