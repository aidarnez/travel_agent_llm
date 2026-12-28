"""Cross-turn regressions for the assistant, without live providers."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_place_requests import itinerary, persistence
from test_trip_assistant import cafe, snapshot
from test_trip_assistant_ux import search

from app import dialogue, place_requests, trip_advice, trip_answers, turn, visit_conversation, visit_search


@pytest.mark.parametrize("command", ["Не предлагай музеи и парки", "Я не люблю музеи, парки и кафе"])
def test_shared_exclusion_verb(command):
    result = trip_advice.preference_command(command)
    assert result["exclude"] == (["музеи", "парки", "кафе"] if "кафе" in command else ["музеи", "парки"])


def test_exclusion_does_not_consume_unrelated_phrases():
    assert trip_advice.preference_command("Исключи парки и добавь музей") is None
    assert trip_advice.preference_command("Исключи парки, люблю гулять 60 минут и кафе") is None
    assert trip_advice.preference_command("Исключи парки и кофейни") == {"exclude": ["парки"], "skip_coffee": True}


@pytest.mark.parametrize("kind", ["аквапарк", "зоопарк", "water park", "water_park"])
def test_skip_parks_keeps_distinct_categories(kind):
    rows = [{**cafe(), "category": cat, "id": cat} for cat in ("парк", "городской парк", "park", kind)]
    found = visit_search.rank(rows, turn.Turn(), (55.75, 37.61), [], set(), prefs={"exclude": ["парки"]})
    assert [r["category"] for r in found] == [kind]


def test_distance_never_relaxes_zero_and_handles_missing_hotel():
    t = itinerary()
    state = {"options": [cafe()]}
    limit, note = visit_conversation.distance_limit(t, state, {"near": "Музей искусства", "max_distance_km": 0}, 1)
    assert limit == 0 and not note
    limit, note = visit_conversation.distance_limit(t, state, {"near": "отель"}, 1)
    assert limit is None and "координат" in note


@pytest.mark.asyncio
async def test_preview_discards_old_recommendation():
    t = itinerary()
    state = dict(last="places", options=[cafe(), {**cafe(), "id": "second"}], recommended_option=2, places={})
    _, changed = await dialogue.place_action(
        None, t, snapshot(t), turn.Turn(actions=["preview"], number=1), state, 1, "Проверь первый", []
    )
    assert not changed and len(state["options"]) == 1 and "recommended_option" not in state


@pytest.mark.asyncio
async def test_explicit_free_slot_consumes_original_task(monkeypatch):
    t, state = itinerary(), {"day": 1}
    session = persistence(monkeypatch, t)
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    await search(t, state, "Найди кафе на обед", session)
    assert not state["option_requests"][0]["request"]["free_slot"]
    _, _, changed = await search(t, state, "Добавь его в свободный перерыв", session)
    assert changed and not state["option_requests"] and not state["place_tasks"] and not state["options"]


async def ask(monkeypatch, t, msg):
    from app.routers import chat

    monkeypatch.setattr(chat, "_save_consultation", AsyncMock(return_value=SimpleNamespace(reply="saved")))
    monkeypatch.setattr(dialogue.service, "revision", lambda trip: "rev")
    session = persistence(monkeypatch, t)
    session.begin_nested = nullcontext
    body = SimpleNamespace(
        message=msg, preview_only=False, option_token=None, brief=None, parameter_update=False,
        selected_day=1, trip_id=None,
    )
    return await dialogue.handle(session, SimpleNamespace(id=1), t, body, [])


@pytest.mark.asyncio
async def test_distance_command_reaches_search(monkeypatch):
    t = itinerary()
    state = t.meta["_dialog"] = {"day": 1}
    find = AsyncMock(return_value=([cafe()], ""))
    monkeypatch.setattr(visit_search, "find", find)
    await search(t, state, "Найди кафе на обед")
    assert (await ask(monkeypatch, t, "Не дальше варианта 1"))[0].reply == "saved"
    assert find.await_count == 2 and find.await_args.args[2].max_distance_km is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["visit_question", "compare_places", "refine_places"])
async def test_read_only_intents_ignore_nested_write(monkeypatch, action):
    t = itinerary()
    msg = "Найди варианты"
    intent = turn.Turn(actions=[action], place_requests=[turn.PlaceRequest(action="add", query=cafe()["title"])])
    monkeypatch.setattr(turn, "interpret", AsyncMock(return_value=intent))
    apply = AsyncMock(side_effect=AssertionError("Unexpected write"))
    monkeypatch.setattr(place_requests, "apply_choice", apply)
    monkeypatch.setattr(visit_search, "find", AsyncMock(return_value=([cafe()], "")))
    before = snapshot(t)
    await ask(monkeypatch, t, msg)
    assert snapshot(t)["items"] == before["items"]
    apply.assert_not_awaited()


def test_explanation_does_not_claim_longer_distance_is_shorter():
    row = dict(feasible=True, start="12:00", end="13:00", shifted=[])
    reply, best = trip_answers.comparison([
        dict(row, title="А", number=1, distance_m=500, travel_minutes=40),
        dict(row, title="Б", number=2, distance_m=100, travel_minutes=None),
    ])
    assert best == 1 and "ближе к ориентиру" not in reply


@pytest.mark.parametrize("phrase", ["Сравни варианты 1 и 2 в день 3", "Сравни первый и второй на третий день"])
def test_day_number_is_not_an_option(phrase):
    assert visit_conversation.classify(phrase, {}).option_numbers == [1, 2]


def test_long_replacement_does_not_raise_in_local_parser():
    assert place_requests.classify_requests("Замени музей на " + "а" * 151) is None


def test_advice_avoids_ambiguous_lunch():
    t = itinerary()
    t.meta["_dialog"] = {"preferences": {"lunch_minutes": 60}}
    t.meta["schedule"]["days"][0]["events"].append(dict(kind="free_time", start=880, end=915))
    assert "На обед" not in trip_advice.suggest(t, t.meta["schedule"])
