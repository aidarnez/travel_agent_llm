"""Cross-PR invariants for the planner, chat and supplier results. No external calls."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import chat_consultation, orchestrator
from app.agent import AgentOutput, AgentResult
from app.hybrid import planner
from app.route_edit_data import same_place


def test_planner_instructions_include_output_contracts():
    assert 'JSON {"issues":' in planner.REVIEW
    assert "rewrite" in planner.REVIEW and "replace" in planner.REVIEW
    assert "Не рассуждай вслух." in planner.REVIEW
    assert "id|UNKNOWN|[0]" in planner.WEB
    assert "YYYY-MM-DD|CLOSED|" in planner.WEB


def test_branch_identity_uses_id_and_position():
    visit = dict(title="Кофейня", lat=55.79, lon=49.12, data={"attraction_id": "a"})
    other = dict(title="Кофейня", lat=55.82, lon=49.12, id="b")
    assert not same_place(visit, other)
    assert same_place(visit, {**other, "lat": 55.7901})
    assert same_place(visit, {**other, "id": "a", "title": "Другое написание"})


@pytest.mark.parametrize("change", [{}, {"destination": "Самара"}, {"start_date": "2099-06-15"}, {"travelers": 3}])
def test_hybrid_carries_only_matching_offers(change):
    brief = dict(origin="Москва", destination="Казань", start_date="2099-06-14", end_date="2099-06-16", travelers=2)
    ticket = dict(
        direction="outbound",
        date=brief["start_date"],
        passengers=2,
        origin="Москва",
        destination="Казань",
        items=[{"id": "t1"}],
    )
    hotel = dict(
        city="Казань", check_in=brief["start_date"], check_out=brief["end_date"], adults=2, hotels=[{"id": "h1"}]
    )
    agent = AgentResult(
        output=AgentOutput(reply="поиск", ticket_ids=["t1", "fake"], hotel_ids=["fake", "h1"]),
        ticket_searches={"outbound": ticket},
        hotel_search=hotel,
    )
    built = AgentResult(output=AgentOutput(reply="план", brief={**brief, **change}), route_source="hybrid_agent")
    result = orchestrator._carry_offers(agent, built, SimpleNamespace(meta={}))
    assert result is built and result.output.reply == "план"
    assert result.output.ticket_ids == (None if change else ["t1"])
    assert result.output.hotel_ids == (None if change else ["h1"])
    assert result.ticket_searches == ({} if change else {"outbound": ticket})
    assert result.hotel_search == (None if change else hotel)


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_native_search_missing_sources_retries_once_without_trusting_text(monkeypatch, verified):
    trip = SimpleNamespace(meta={"stage": "planned"}, destination="Казань", items=[])
    settings = SimpleNamespace(
        polza_api_key="test",
        places_web_search_enabled=True,
        chat_web_search_model="perplexity/sonar",
        chat_web_search_fallback_model="openai/gpt-6.1-sol",
    )
    url = "https://example.org/museum"

    def response(reply, urls):
        return {"choices": [{"message": {"content": json.dumps({"reply": reply})}}], "citations": urls}

    post = AsyncMock(side_effect=[response("выдумка " + url, []), response("Проверено", [url] if verified else [])])
    monkeypatch.setattr(chat_consultation, "get_settings", lambda: settings)
    monkeypatch.setattr(chat_consultation, "post_chat", post)
    result, cards = await chat_consultation.answer_question(trip, [], "Какие часы работы у Кремля?")
    assert post.await_count == 2
    assert "plugins" not in post.await_args_list[0].args[0]
    fallback = post.await_args_list[1].args[0]
    assert fallback["model"] == settings.chat_web_search_fallback_model
    assert fallback["plugins"][0]["id"] == "web"
    assert not cards and "выдумка" not in result.output.reply
    assert ("Проверено" in result.output.reply) is verified
    assert [row["url"] for row in result.sources] == ([url] if verified else [])
