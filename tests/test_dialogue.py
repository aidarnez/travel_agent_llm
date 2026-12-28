"""Offline contracts, plus optional live interpretation with a synthetic trip only."""

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import dialogue_booking as offers
from app import turn, visit_search
from app.booking_filters import hotel_match, ticket_match

CASES = json.loads(Path(__file__).with_name("dialogue_cases.json").read_text("utf8"))
EXPECTED = [
    ["plan", "add", "more", "choose", "pace"],
    ["plan", "outbound", "hotel", "parameters"],
    ["plan", "places", "add", "move", "choose", "question"],
    ["check", "repair", "extend", "repair"],
    ["plan"],
    ["plan", "hotel", "hotel", "hotel", "choose", "plan"],
    ["plan", "add"],
    ["plan", "pace"],
    ["plan", "hotel", "outbound", "outbound", "outbound"],
    ["add"],
    ["question"] * 4,
    ["check", "repair"],
]


@pytest.mark.parametrize("scenario", CASES, ids=lambda c: str(c["id"]))
@pytest.mark.parametrize("style", ["messages", "variant"])
@pytest.mark.asyncio
async def test_turn_sequence(scenario, style, monkeypatch):
    """Replay typed model decisions; check isolation, context, and short-circuit behaviour."""
    trip = SimpleNamespace(destination=None, meta={}, items=[])
    previous = []
    state = {}
    expected = EXPECTED[scenario["id"] - 1]
    assert len(expected) == len(scenario[style])
    monkeypatch.setattr(turn, "get_settings", lambda: SimpleNamespace(polza_api_key=True))
    for index, (text, action) in enumerate(zip(scenario[style], expected, strict=False)):

        async def decode(messages, _text=text, _action=action, _index=index, **kwargs):
            context = json.loads(messages[-1]["content"])
            assert context["previous"] == [[m.role, turn.clean(m.content)[:200]] for m in previous[-4:]]
            assert context["last"] == state.get("last")
            assert context["message"] == turn.clean(_text)
            assert kwargs["retries"] == 0
            return {"actions": [{"type": _action} if _index % 2 else _action]}

        monkeypatch.setattr(turn.llm, "complete_json", decode)
        result = await turn.interpret(text, trip, previous, state)
        assert result.actions == [action]
        previous.append(SimpleNamespace(role="user", content=text))
        if action in ("places", "add", "hotel", "outbound", "repair"):
            state["last"] = "places" if action in ("places", "add") else action


def test_grounded_dates_and_numbers():
    b = turn.interval("с 5 по 10 декабря 2032, бюджет 30 тысяч", None)
    assert (
        b["days"] == 6 and (date.fromisoformat(b["end_date"]) - date.fromisoformat(b["start_date"])).days == 5
    )
    assert turn.interval("своим ходом, на неделю", 7) is None
    assert turn.interval("вылет 2032-01-31", 3)["end_date"] == "2032-02-02"
    with pytest.raises(ValueError):
        turn.interval("с 1 февраля", 7)
    assert turn.clean("Напиши user@example.com +7 900 123 45 67").count("[скрыто]") == 2


def test_multi_leg_filters_survive_refinement():
    t = SimpleNamespace(meta={})
    state = {}
    intent = turn.Turn(
        actions=["outbound", "return", "hotel", "repair"],
        mode="rail",
        hotel="Дом",
        times={"outbound": {"departure": ">18:00"}, "return": {"departure": ">=16:00"}},
    )
    offers.constraints(t, intent, state)
    settings = offers.constraints(t, turn.Turn(actions=["hotel"], night=4000), state)
    assert state["hotel"] == "Дом"
    assert hotel_match(dict(price_total=20000, nights=5), settings["hotel"]) == []
    assert hotel_match(dict(price_total=20001, nights=5), settings["hotel"]) is None
    f = settings["tickets"]
    assert ticket_match({"departure_at": "2032-12-05T18:00"}, f, f["outbound"]) is None
    assert ticket_match({"departure_at": "2032-12-10T16:00"}, f, f["return"]) == []
    assert ticket_match({"departure_at": "2032-12-10T15:59"}, f, f["return"]) is None


def test_rank_by_route_and_reject_unsafe_rows():
    def row(id, title, lat=55.81):
        return dict(id=id, title=title, lat=lat, lon=49.0, category="кафе")

    rows = [
        row(1, "Вдали"),
        row(2, "У тропы", 55.8001),
        row(3, "У тропы", 55.8001),
        row(4, "За границей", 60),
        row(5, "История города"),
        row(6, "Без адреса", None),
        row(7, "Ужин с видом"),
        row(8, "Отклонено"),
    ]
    found = visit_search.rank(rows, turn.Turn(kind="кофейня"), (55.8, 49), [(55.8, 49)], ["отклонено"])
    assert [r["id"] for r in found] == [2, 1]


@pytest.mark.asyncio
async def test_realism_named_hotel_and_both_legs(monkeypatch):
    brief = dict(
        destination="Самара", origin="Казань", start_date="2032-01-05", end_date="2032-01-07", travelers=2
    )
    settings = offers.constraints(SimpleNamespace(meta={}), turn.Turn(mode="rail", night=4000), {})

    async def tool(kind, args):
        if kind == "hotels":
            return {
                **args,
                "nights": 2,
                "hotels": [
                    dict(id=str(i), name=n, nights=2, price_total=p)
                    for i, (n, p) in enumerate([("Другой", 4500), ("Дом", 9000), ("Дом у реки", 7000)])
                ],
            }
        return {
            **args,
            "items": [dict(id="r", mode="rail", departure_at=args["date"] + "T19:00", price_total=3000)],
        }

    async def no_link(item):
        return None

    monkeypatch.setattr(offers.prefetch, "search", tool)
    monkeypatch.setattr("app.agent.checkout_link", no_link)
    hotel, _ = await offers.search(brief, "hotel", settings, "Дом")
    assert [r["name"] for r in hotel["items"]] == ["Дом у реки"]
    for kind in ("outbound", "return"):
        result, _ = await offers.search(brief, kind, settings, "")
        assert result["items"][0]["id"] == "r" and result["passengers"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msg,n", [("Выбираю первый", 1), ("Оставь 2", 2), ("Третью", 3), ("Давай второй вариант", 2)]
)
async def test_selection_is_bound_to_displayed_results(msg, n):
    result = await turn.interpret(msg, None, [], {"last": "hotel", "shown": {"hotel": ["a", "b", "c"]}})
    assert result.actions == ["choose"] and result.number == n


def test_nested_turn_and_missing_evidence():
    intent = turn.decode({"actions": [{"type": "hotel", "night": 4100}], "hotel": {"name": "Река"}})
    assert intent.night == 4100 and intent.hotel == "Река"
    assert turn.interval("https://example.com/2032-01-01", 4) is None


def test_visit_cannot_run_after_close():
    from datetime import date

    from app.scheduling import build_schedule, service

    trip = SimpleNamespace(
        destination="Самара",
        meta={"timezone": "Europe/Samara"},
        start_date=date(2032, 1, 5),
        end_date=date(2032, 1, 5),
        items=[
            SimpleNamespace(
                id=1,
                day=1,
                position=0,
                kind="place",
                title="Музей",
                data={"opens_min": 660, "closes_min": 720, "duration_min": 80},
                lat=53.2,
                lon=50.1,
                start_time=None,
                location_name=None,
            )
        ],
    )
    result = build_schedule(service.input_for(trip)[0])
    assert result.days[0].unscheduled == [1]
    assert any(w.code == "OUTSIDE_OPENING_HOURS" for w in result.warnings)
