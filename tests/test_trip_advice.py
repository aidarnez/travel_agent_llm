from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_place_requests import itinerary
from test_trip_assistant import cafe, snapshot
from test_trip_assistant_ux import search

from app import dialogue, trip_advice, turn, visit_search
from app.chat_consultation import answer_question


@pytest.mark.asyncio
async def test_plan_hint_to_search_without_mutation(monkeypatch):
    t = itinerary()
    answer, _ = await answer_question(t, [], "Что по плану в день 1?")
    text = answer.output.reply
    assert "12:00–14:00" in text
    prompt = text.split("«")[-1].split("»")[0]
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    before = snapshot(t)
    state = {}
    reply, _, changed = await search(t, state, prompt)
    assert not changed and snapshot(t) == before
    assert "без сдвигов" in reply and "рекомендую" in reply and "дорога за день" in reply
    assert state["recommended_option"] == 1 and state["day"] == 1
    assert state["option_requests"][0]["request"]["free_slot"]
    find.assert_awaited_once()


@pytest.mark.asyncio
async def test_preferences_chat_persistence_and_clear(monkeypatch):
    from app.routers import chat

    t = itinerary()

    async def save(session, trip, uid, message, reply, cards, **kwargs):
        return reply

    monkeypatch.setattr(chat, "_save_consultation", save)
    monkeypatch.setattr(dialogue.service, "revision", lambda t: "rev")

    async def ask(msg):
        body = SimpleNamespace(
            message=msg,
            preview_only=False,
            option_token=None,
            brief=None,
            parameter_update=False,
            selected_day=1,
            trip_id=None,
        )
        return (await dialogue.handle(SimpleNamespace(flush=AsyncMock()), SimpleNamespace(id=1), t, body, []))[0]

    await ask("Я не люблю кофейни, предпочитаю местную кухню")
    await ask("На обед оставляй 45 минут")
    assert "без кофеен" in await ask("Мои предпочтения")
    assert not trip_advice.preferences(itinerary())
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    reply, _, _ = await search(t, t.meta["_dialog"], "Найди кафе на обед")
    assert "12:00–12:45" in reply
    await ask("Сбрось предпочтения")
    assert not trip_advice.preferences(t) and not t.meta["_dialog"].get("options")


def test_preferences_use_known_metadata_only():
    rows = [
        {**cafe(), "title": "Coffee Like"},
        {**cafe(), "id": "2", "title": "Бистро"},
        {**cafe(), "id": "3", "title": "Трактир", "description": "Татарская кухня", "lat": 55.752},
    ]
    result = visit_search.rank(
        rows, turn.Turn(kind="еда"), (55.75, 37.61), [], set(), prefs=dict(skip_coffee=True, cuisine="татарскую")
    )
    assert [r["title"] for r in result] == ["Трактир", "Бистро"]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [True, False])
async def test_retry_once_with_same_constraints_and_new_numbering(monkeypatch, empty):
    t = itinerary()
    state = dict(day=1)
    first = ([], "Новых совпадений нет") if empty else ([{**cafe(), "lat": 56.3, "title": "Далеко"}], "")
    find = AsyncMock(side_effect=[first, ([cafe()], "")])
    monkeypatch.setattr(visit_search, "find", find)
    reply, cards, changed = await search(t, state, "Найди кафе на обед в свободный перерыв")
    assert not changed and find.await_count == 2 and cards == [cafe()]
    assert "Повторный поиск" in reply and "1. Кофейня" in reply
    a, b = find.await_args_list
    assert a.args[2] == b.args[2] and b.kwargs["retry"]
    assert state["option_requests"][0]["slot"]["start"] == 720
    assert empty or "далеко" in b.args[4]


def test_saved_categories_and_start_advice_do_not_change_schedule():
    t = itinerary()
    state = {}
    trip_advice.update(state, trip_advice.preference_command("Не предлагай музеи и исключи парки"))
    trip_advice.update(state, trip_advice.preference_command("Начинай день с 11:00"))
    t.meta["_dialog"] = state
    original = snapshot(t)
    prefs = trip_advice.preferences(t)
    assert "раньше желаемого" in trip_advice.suggest(t, t.meta["schedule"])
    museum = {**cafe(), "category": "museum"}
    assert not visit_search.rank([museum], turn.Turn(), (55.75, 37.61), [], set(), prefs=prefs)
    assert snapshot(t) == original


@pytest.mark.asyncio
async def test_no_retry_for_missing_anchor(monkeypatch):
    t = itinerary()
    find = AsyncMock(return_value=([], "Не удалось однозначно найти ориентир."))
    monkeypatch.setattr(visit_search, "find", find)
    await search(t, dict(day=1), "Найди кафе на обед")
    find.assert_awaited_once()
