"""Интеграционный eval броней, кэша и prefetch (набор bookings, app/eval/bookings.py, P4).

Без БД: набор и фикстуры MCP Туту (fixtures/tutu), схема steps[].mcp/concurrent/clock_advance_s и expect.{sections,
mcp_requests, cache, search_key_changed, choice_in_meta, items_added, llm_prompt_contains}; матчинг MCP-фикстур;
TutuFixtureNetwork вместе с настоящим клиентом app.tutu (сессия, structuredContent/text/SSE, isError, 500, timeout,
JSON-RPC error, незапланированный вызов); кэш-ключи, TTL 30 минут и 60 секунд для ошибок через сдвиг часов,
single-flight; статусы секций search_snapshot; проверки выбора и «невыдуманных» пунктов маршрута; канонические
tool_calls заглушки LLM; метрики и раздел «Бронирование» отчёта. С маркером `postgres`: набор bookings дважды —
pass rate 1.0, точные числа MCP-вызовов по сценариям, 0 сети и 0 ₽, детерминизм; негативные контроли проваливаются.
"""
import asyncio
import copy
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from app.eval import bookings as B  # noqa: E402
from app.eval import integration as I  # noqa: E402
from app.eval import metrics as M  # noqa: E402
from app.eval.fixtures import Fixtures  # noqa: E402
from app.eval.renderers import render  # noqa: E402

BRIEF = {"destination": "Казань", "start_date": "2030-06-14", "end_date": "2030-06-16", "origin": "Москва",
         "travelers": 2, "transport": "поезд"}


@pytest.fixture
def tutu_env(monkeypatch):
    """Туту включён, адрес MCP — по умолчанию, без заголовков .env; чистый кэш prefetch и клиент MCP."""
    from app.config import get_settings
    monkeypatch.setenv("TUTU_ENABLED", "true")
    monkeypatch.setenv("TUTU_MCP_URL", "https://mcp.tutu.ru/mcp")
    monkeypatch.setenv("TUTU_MCP_HEADERS", "{}")
    get_settings.cache_clear()
    asyncio.run(B.reset_state())
    yield
    asyncio.run(B.reset_state())
    get_settings.cache_clear()


def _scenarios():
    return I.load_scenarios("bookings")


def _scenario(sid):
    return copy.deepcopy(next(s for s in _scenarios() if s["id"] == sid))


def _rail_hotel_entries():
    return [{"tool": "search_rail", "args": {"origin": "Москва"}, "fixture": "rail_msk_kzn_0614.json"},
            {"tool": "search_rail", "args": {"origin": "Казань"}, "fixture": "rail_kzn_msk_0616.json"},
            {"tool": "search_hotels", "args": {"city_name": "Казань"}, "fixture": "hotels_kazan_0614.json"}]


# ---------- набор и фикстуры ----------

def test_bookings_suite_is_valid_and_covers_the_plan():
    scenarios = _scenarios()
    assert "bookings" in I.suites() and 10 <= len(scenarios) <= 12
    assert {s["id"] for s in scenarios} == {
        "bookings.prefetch_all_ready", "bookings.empty_section_avia", "bookings.hotels_500_partial",
        "bookings.timeout_refresh", "bookings.cache_ttl_refresh", "bookings.params_change_new_key",
        "bookings.single_flight", "bookings.choice_persisted", "bookings.choice_shapes_route",
        "bookings.unknown_ids_dropped", "bookings.checkout_links", "bookings.tutu_disabled"}
    assert {s["id"]: I.validate_scenario(s) for s in scenarios if I.validate_scenario(s)} == {}
    assert all(s.get("tutu") is True for s in scenarios)
    steps = [st for s in scenarios for st in s["steps"]]
    expect_keys = {k for st in steps for k in st.get("expect") or {}}
    assert B.EXPECT_KEYS <= expect_keys   # каждое новое поле expect используется хотя бы раз
    assert any(st.get("concurrent") for st in steps) and any(st.get("clock_advance_s") for st in steps)
    statuses = {v for st in steps for v in ((st.get("expect") or {}).get("sections") or {}).values()}
    assert {"ready", "empty", "partial", "error", "loading", "disabled"} <= statuses


def test_every_tutu_fixture_is_used_and_well_formed():
    # фикстуры Туту используются и набором bookings, и тикет-сценариями курса (набор course)
    used = {e["fixture"] for s in [*_scenarios(), *I.load_scenarios("course")]
            for st in s["steps"] for e in st.get("mcp") or []}
    files = {p.name for p in B.TUTU_DIR.glob("*.json")}
    assert used | {"empty_hotels.json"} == files   # пустые отели — в test_snapshot_statuses_…
    kinds = set()
    for name in files:
        spec = json.loads((B.TUTU_DIR / name).read_text(encoding="utf-8"))
        assert spec.get("description"), name
        shape = [k for k in ("structured", "text", "result", "rpc_error", "status", "raise") if k in spec]
        assert len(shape) == 1, (name, shape)
        kinds.add(shape[0] if shape[0] != "result" else "isError")
        assert spec.get("tool") in (None, *B.MCP_TOOLS)
    assert kinds == {"structured", "text", "isError", "rpc_error", "status", "raise"}
    assert any(json.loads((B.TUTU_DIR / n).read_text(encoding="utf-8")).get("sse") for n in files)


@pytest.mark.parametrize("expect,needle", [
    ({"sections": {"hotel": "done"}}, "expect.sections"),
    ({"sections": {"flight": "ready"}}, "expect.sections"),
    ({"mcp_requests": -1}, "mcp_requests"),
    ({"mcp_requests": {"search_bus": 1}}, "mcp_requests"),
    ({"search_key_changed": {"hotel": "yes"}}, "search_key_changed"),
    ({"choice_in_meta": {"hotel": 5}}, "choice_in_meta"),
    ({"items_added": {"count": "7"}}, "items_added"),
    ({"items_added": {"match_choice": False}}, "items_added"),
    ({"items_added": {"places": 1}}, "items_added"),
    ({"cache": {"hit": 1}}, "expect.cache"),
    ({"llm_prompt_contains": {"agent_turn": []}}, "llm_prompt_contains"),
    ({"json_len": {"a.b": "3"}}, "json_len"),
])
def test_validate_booking_expect(expect, needle):
    s = {"version": 1, "id": "x", "tutu": True, "steps": [{"request": {"method": "GET", "path": "/trips"},
                                                           "expect": expect}]}
    assert any(needle in e for e in I.validate_scenario(s)), I.validate_scenario(s)


def test_validate_booking_steps_and_tutu_flag():
    step = {"request": {"method": "POST", "path": "/trips/1/booking-search"}, "concurrent": 2, "clock_advance_s": 61,
            "mcp": [{"tool": "search_rail", "args": {"origin": "Москва"}, "fixture": "rail_msk_kzn_0614.json"}],
            "expect": {"mcp_requests": {"search_rail": 1}, "cache": {"hits": 1}}}
    ok = {"version": 1, "id": "x", "tutu": True, "env": {"TUTU_ENABLED": "false"}, "steps": [step]}
    assert I.validate_scenario(ok) == []
    errors = " | ".join(I.validate_scenario({**ok, "tutu": False}))
    assert "только в сценарии с tutu=true" in errors and "mcp" in errors and "expect.cache" in errors
    bad = copy.deepcopy(ok)
    bad["steps"][0].update(concurrent=1, clock_advance_s=-5, mcp=[
        {"tool": "search_bus", "fixture": "nope.json"},
        {"tool": "search_avia", "fixture": "rail_msk_kzn_0614.json"},
        {"tool": "search_rail", "fixture": "../x.json", "extra": 1}])
    errors = " | ".join(I.validate_scenario(bad))
    for needle in ("concurrent", "clock_advance_s", ".tool", "нет файла fixtures/tutu/nope.json",
                   "ответ search_rail, а не search_avia", "имя файла", "неизвестные поля"):
        assert needle in errors, needle
    # hybrid build после выбора билетов/отеля: sources разрешены и у tutu-сценария (каталог + фикстуры)
    assert I.validate_scenario({**ok, "sources": {"catalog": False}}) == []
    assert "TUTU_ENABLED" in I.SCENARIO_ENV_KEYS


def test_suite_env_bookings_enables_tutu_only_for_bookings():
    assert {k: I.SUITE_ENV["bookings"][k] for k in ("TUTU_ENABLED", "TUTU_MCP_HEADERS")} == {
        "TUTU_ENABLED": "true", "TUTU_MCP_HEADERS": "{}"}
    assert I.SUITE_ENV["bookings"]["POLZA_API_KEY"].startswith("eval-fixture")
    assert I.RUN_ENV["TUTU_ENABLED"] == "false"
    assert all("TUTU_ENABLED" not in I.SUITE_ENV[s] for s in ("routes", "web"))


def test_fixture_mcp_matches_tool_and_args_once_and_fills_placeholders():
    fx = Fixtures()
    fx.use_mcp([{"tool": "search_rail", "args": {"origin": "москва", "passengers": 2}, "fixture": "empty_offers.json"},
                {"tool": "create_checkout_link", "fixture": "checkout_ok.json"}])
    assert fx.mcp("search_avia", {"origin": "Москва", "passengers": 2}) is None   # другой инструмент
    assert fx.mcp("search_rail", {"origin": "Москва", "passengers": 3}) is None    # другие аргументы
    got = fx.mcp("search_rail", {"origin": "МОСКВА ", "passengers": 2})
    assert got["fixture"] == "empty_offers.json" and got["structured"] == {"offers": []}
    assert fx.mcp("search_rail", {"origin": "Москва", "passengers": 2}) is None    # запись израсходована
    assert fx.mcp_leftovers() == ["create_checkout_link:checkout_ok.json"]
    link = fx.mcp("create_checkout_link", {"product_type": "rail", "offer_id": "r-1"})
    assert link["structured"]["checkout_url"] == "https://www.tutu.ru/checkout/rail/r-1?utm_source=remanso"
    assert fx.mcp_leftovers() == [] and len(fx.mcp_unexpected) == 3
    assert fx.mcp_unexpected[0].startswith("search_avia(")


# ---------- MCP Туту: настоящий клиент app.tutu поверх фикстур ----------

async def _call(fx, entries, tool, args):
    from app.tutu import tutu
    network = B.TutuFixtureNetwork(fx)
    fx.use_mcp(entries)
    with network.active():
        try:
            return await tutu.call_tool(tool, args), network
        except Exception as exc:   # noqa: BLE001 — проверяем тип ниже
            return exc, network


@pytest.mark.parametrize("fixture,ok", [
    ("rail_msk_kzn_0614.json", True),    # structuredContent
    ("rail_kzn_msk_0616.json", True),    # только content[].text
    ("hotels_kazan_0614.json", True),    # SSE
    ("tool_error.json", False), ("http_500.json", False), ("timeout.json", False), ("rpc_error.json", False),
])
def test_tutu_client_through_fixture_network(tutu_env, fixture, ok):
    from app.tutu import TutuError
    tool = "search_hotels" if fixture.startswith("hotels") else "search_rail"
    got, network = asyncio.run(_call(Fixtures(), [{"tool": tool, "fixture": fixture}], tool, {"origin": "Москва"}))
    assert network.sessions == 1 and network.served.count("tutu_session") == 1
    assert [w["outcome"] for w in network.mcp] == ["ok" if ok else "error"]
    if ok:
        assert isinstance(got, dict) and (got.get("offers") or got.get("hotels"))
    else:
        assert isinstance(got, TutuError)
    assert network.attempts == []


def test_unplanned_mcp_call_is_blocked_and_recorded(tutu_env):
    from app.tutu import TutuError
    fx = Fixtures()
    got, network = asyncio.run(_call(fx, [], "search_rail", {"origin": "Москва"}))
    assert isinstance(got, TutuError) and "нет связи" in str(got)
    assert network.mcp == [] and network.attempts == ["mcp.tutu.ru"]
    assert fx.mcp_unexpected == ["search_rail(origin=Москва)"]


def test_normalization_of_fixture_offers(tutu_env):
    from app.tutu import search_hotels, search_tickets

    async def run():
        fx = Fixtures()
        network = B.TutuFixtureNetwork(fx)
        fx.use_mcp(_rail_hotel_entries()[::2])
        with network.active():
            tickets = await search_tickets({"origin": "Москва", "destination": "Казань", "date": "2030-06-14",
                                            "passengers": 2, "mode": "rail"})
            hotels = await search_hotels({"city": "Казань", "check_in": "2030-06-14", "check_out": "2030-06-16",
                                          "adults": 2})
        return tickets, hotels
    tickets, hotels = asyncio.run(run())
    second = tickets["items"][1]
    assert (second["id"], second["number"], second["price_total"], second["url"]) == (
        "r-out-2", "024А «Татарстан»", 8400, None)
    assert [h["id"] for h in hotels["hotels"]] == ["h-101", "h-102", "h-103"]   # без id — отброшен
    assert hotels["hotels"][0]["photos"] == ["https://img.tutu.ru/hotels/h-101/1.jpg"]
    assert hotels["nights"] == 2 and hotels["hotels"][1]["price_total"] == 15800


# ---------- кэш prefetch: ключи, TTL, ошибки, single-flight ----------

def test_cache_keys_normalize_equivalent_queries():
    from app import booking_search, prefetch
    a = prefetch._key("tickets", {"origin": " Москва", "destination": "Казань", "date": "2030-06-14"})
    b = prefetch._key("tickets", {"origin": "москва", "destination": "казань", "date": "2030-06-14",
                                  "mode": "both", "passengers": "1", "sort": "price"})
    assert a == b
    assert prefetch._key("hotels", {"city": "Казань", "adults": 2}) != prefetch._key("hotels", {"city": "Казань",
                                                                                                "adults": 3})
    q = booking_search.queries(BRIEF)
    assert set(q) == set(B.SECTIONS) and q["outbound"][1]["mode"] == "rail" and q["return"][1]["origin"] == "Казань"
    keys = {s: booking_search._query_key(k, args) for s, (k, args) in q.items()}
    assert all(B._KEY.match(k) for k in keys.values()) and len(set(keys.values())) == 3
    moved = booking_search.queries({**BRIEF, "start_date": "2030-06-21", "end_date": "2030-06-23"})
    assert all(booking_search._query_key(k, a) != keys[s] for s, (k, a) in moved.items())


async def _snapshot_flow(fx, network, probe, steps):
    """[(clock_advance, refresh, mcp-записи)] → статусы секций и число вызовов MCP на каждом опросе."""
    from app import booking_search
    out = []
    with network.active(), probe.installed():
        for advance, refresh, entries in steps:
            probe.offset += advance
            fx.use_mcp(entries)
            before = len(network.mcp)
            sections = booking_search.search_snapshot(BRIEF, refresh=refresh)
            assert await B.settle() == 0
            out.append(({s: row["status"] for s, row in sections.items()}, len(network.mcp) - before))
            assert fx.mcp_leftovers() == [] and fx.mcp_unexpected == []
    return out


def test_snapshot_cache_ttl_error_ttl_and_refresh(tutu_env):
    fx, probe = Fixtures(), B.PrefetchProbe()
    network = B.TutuFixtureNetwork(fx)
    rail_out_timeout = [{"tool": "search_rail", "args": {"origin": "Москва"}, "fixture": "timeout.json"},
                        *_rail_hotel_entries()[1:]]
    flow = asyncio.run(_snapshot_flow(fx, network, probe, [
        (0, False, rail_out_timeout),                     # первый опрос: поиски стартуют
        (0, False, []),                                   # ошибка и результаты — из кэша
        (59, False, []),                                  # ошибка ещё жива (60 с)
        (2, False, [_rail_hotel_entries()[0]]),           # 61 с: ищем заново только ошибку
        (0, False, []),
        (1700, False, []),                                # 29 мин 21 с с первого поиска — успех ещё в кэше
        (0, True, _rail_hotel_entries()),                 # refresh — все три секции заново
    ]))
    loading = {"hotel": "loading", "outbound": "loading", "return": "loading"}
    assert flow[0] == (loading, 3)
    assert flow[1] == ({"hotel": "ready", "outbound": "error", "return": "ready"}, 0)
    assert flow[2] == ({"hotel": "ready", "outbound": "error", "return": "ready"}, 0)
    assert flow[3] == ({"hotel": "ready", "outbound": "loading", "return": "ready"}, 1)
    assert flow[4] == ({"hotel": "ready", "outbound": "ready", "return": "ready"}, 0)
    assert flow[5] == ({"hotel": "ready", "outbound": "ready", "return": "ready"}, 0)
    assert flow[6] == (loading, 3)
    assert probe.misses == 3 + 1 + 3 and probe.hits == 3 * 7 - probe.misses


def test_snapshot_cache_expires_after_thirty_minutes(tutu_env):
    fx, probe = Fixtures(), B.PrefetchProbe()
    network = B.TutuFixtureNetwork(fx)
    flow = asyncio.run(_snapshot_flow(fx, network, probe, [
        (0, False, _rail_hotel_entries()), (1790, False, []), (11, False, _rail_hotel_entries()), (0, False, [])]))
    ready = {"hotel": "ready", "outbound": "ready", "return": "ready"}
    assert [n for _, n in flow] == [3, 0, 3, 0]
    assert flow[1][0] == ready and flow[2][0] == dict.fromkeys(B.SECTIONS, "loading") and flow[3][0] == ready


def test_snapshot_statuses_empty_partial_unavailable_disabled(tutu_env, monkeypatch):
    from app import booking_search
    from app.config import get_settings
    fx, probe = Fixtures(), B.PrefetchProbe()
    network = B.TutuFixtureNetwork(fx)
    both = {**BRIEF, "transport": "самолёт или поезд"}

    async def run():
        with network.active(), probe.installed():
            fx.use_mcp([{"tool": "search_avia", "args": {"origin": "Москва"}, "fixture": "tool_error.json"},
                        {"tool": "search_rail", "args": {"origin": "Москва"}, "fixture": "rail_msk_kzn_0614.json"},
                        {"tool": "search_avia", "args": {"origin": "Казань"}, "fixture": "empty_offers.json"},
                        {"tool": "search_rail", "args": {"origin": "Казань"}, "fixture": "empty_offers.json"},
                        {"tool": "search_hotels", "fixture": "empty_hotels.json"}])
            booking_search.search_snapshot(both)
            await B.settle()
            return booking_search.search_snapshot(both), booking_search.search_snapshot({**both, "origin": None})
    full, no_origin = asyncio.run(run())
    assert B.section_statuses(full) == {"hotel": "empty", "outbound": "partial", "return": "empty"}
    assert full["outbound"]["result"]["items"][0]["id"] == "r-out-1" and "errors" not in full["outbound"]["result"]
    assert B.section_statuses(no_origin)["outbound"] == "unavailable"
    assert "город отправления" in no_origin["outbound"]["message"]
    monkeypatch.setenv("TUTU_ENABLED", "false")
    get_settings.cache_clear()
    assert set(B.section_statuses(booking_search.search_snapshot(BRIEF)).values()) == {"disabled"}


def test_single_flight_concurrent_polls_share_one_task(tutu_env):
    from app import booking_search, prefetch
    fx, probe = Fixtures(), B.PrefetchProbe()
    network = B.TutuFixtureNetwork(fx)

    async def run():
        with network.active(), probe.installed():
            fx.use_mcp(_rail_hotel_entries())
            with network.hold():
                first = booking_search.search_snapshot(BRIEF)
                await asyncio.sleep(0.01)            # поиски уже ждут ответа MCP
                second = booking_search.search_snapshot(BRIEF)
                agent = asyncio.create_task(prefetch.search("hotels", prefetch.hotel_args(BRIEF)))
                await asyncio.sleep(0.01)
                assert not agent.done()              # поиск агента ждёт ту же задачу
            found = await agent
            await B.settle()
            return first, second, found, booking_search.search_snapshot(BRIEF)
    first, second, found, third = asyncio.run(run())
    assert B.section_statuses(first) == B.section_statuses(second) == dict.fromkeys(B.SECTIONS, "loading")
    assert B.section_keys(first) == B.section_keys(second) == B.section_keys(third)
    assert len(network.mcp) == 3 and probe.misses == 3 and probe.hits == 3 + 1 + 3
    assert [h["id"] for h in found["hotels"]] == ["h-101", "h-102", "h-103"]
    assert set(B.section_statuses(third).values()) == {"ready"}


def test_probe_restores_prefetch_and_settle_reports_stuck_tasks():
    from app import prefetch
    original = (prefetch._start, prefetch.search, prefetch.time)
    probe = B.PrefetchProbe()
    with probe.installed():
        assert prefetch.time is probe and prefetch._start is not original[0]
        probe.offset = 100
        assert probe.monotonic() >= __import__("time").monotonic() + 99
    assert (prefetch._start, prefetch.search, prefetch.time) == original

    async def run():
        never = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(never)
        prefetch._cache["stuck"] = (0.0, task)
        try:
            return await B.settle(timeout=0.05)
        finally:
            prefetch._cache.pop("stuck", None)
            task.cancel()
    assert asyncio.run(run()) == 1


# ---------- проверки ----------

def test_check_sections_and_mcp_requests():
    key = "a" * 64
    body = {"hotel": {"status": "ready", "key": key, "result": {"items": [{"id": "h"}]}},
            "outbound": {"status": "ready", "key": key, "result": {"items": []}},
            "return": {"status": "error", "key": "short"}}
    assert B.check_sections({"hotel": "ready", "return": "error"}, body) == []
    assert B.check_sections({"outbound": "ready"}, body) == ["sections.outbound: ready без вариантов"]
    assert B.check_sections({"return": "ready"}, body) == ["sections.return='error', ожидали 'ready'"]
    served = [{"tool": "search_rail"}, {"tool": "search_rail"}, {"tool": "create_checkout_link"}]
    assert B.check_mcp_requests(3, served) == []
    assert B.check_mcp_requests({"search_rail": 2, "create_checkout_link": 1}, served) == []
    assert B.check_mcp_requests({"search_rail": 2}, served)   # неназванный инструмент — должен быть 0
    assert B.check_mcp_requests(0, []) == [] and B.check_mcp_requests({}, []) == []


def test_check_key_changed_and_choice():
    old = {"hotel": "a" * 64, "outbound": "b" * 64}
    body = {"hotel": {"key": "a" * 64}, "outbound": {"key": "c" * 64}}
    assert B.check_key_changed({"hotel": False, "outbound": True}, old, body) == []
    assert B.check_key_changed({"hotel": True}, old, body) == ["search_key_changed.hotel: тот же, ожидали изменился"]
    assert B.check_key_changed({"hotel": True}, None, body)[0].startswith("search_key_changed: в сценарии")
    meta = {"hotel_choice": {"id": "h-1", "url": None},
            "ticket_choice": {"outbound": {"id": "r-1", "checkout_ref": {}}}}
    assert B.check_choice({"hotel": {"id": "h-1", "url": None}, "return": None}, meta) == []
    fails = B.check_choice({"outbound": "r-1", "hotel": "h-2"}, meta)
    assert "choice_in_meta.outbound: в выборе служебный checkout_ref" in fails
    assert "choice_in_meta.hotel.id='h-1', ожидали 'h-2'" in fails
    assert B.check_choice({"return": "r-9"}, meta) == ["choice_in_meta.return: выбора нет, ожидали 'r-9'"]


def test_invented_booking_facts_in_route_items():
    meta = {"ticket_choice": {"outbound": {"number": "024А «Татарстан»", "departure_at": "2030-06-14T08:10:00",
                                           "price_total": 8400}},
            "hotel_choice": {"name": "Шаляпин Палас Отель", "price_total": 15800}}
    good = [{"id": 1, "kind": "transport", "title": "Поезд 024А", "start_time": "08:10:00",
             "description": "купе — 8 400 ₽"},
            {"id": 2, "kind": "stay", "title": "Заселение", "location_name": "Шаляпин Палас Отель",
             "description": "15 800 руб. за 2 ночи"},
            {"id": 3, "kind": "place", "title": "Кремль", "description": "вход 700 ₽"}]
    assert B.invented_booking_facts(good, meta) == []
    bad = [{"id": 4, "kind": "transport", "title": "Самолёт SU 1190", "start_time": "09:05"},
           {"id": 5, "kind": "transport", "title": "Поезд 024А", "start_time": "07:00"},
           {"id": 6, "kind": "stay", "title": "Отель Ногай"},
           {"id": 7, "kind": "stay", "title": "Шаляпин Палас Отель", "description": "9 000 ₽"}]
    fails = B.invented_booking_facts(bad, meta)
    assert len(fails) == 4 and "#4 «Самолёт SU 1190»: билет не из выбора пользователя" in fails
    assert any("время 07:00 ≠ отправлению 08:10" in f for f in fails)
    assert any("цена 9000 ₽ ≠ 15800" in f for f in fails)
    before = [{"id": 1}]
    after = [{"id": 1}, {"id": 2, "kind": "place", "title": "A"}, {"id": 3, "kind": "stay", "title": "Отель Ногай"}]
    fails = B.check_items_added({"count": 2, "kinds": {"place": 1, "stay": 1}, "match_choice": True}, before, after,
                                meta)
    assert fails == ["items_added: #3 «Отель Ногай»: отель не из выбора пользователя"]
    assert B.check_items_added({"count": 1}, before, after, meta) == ["items_added=2, ожидали 1"]


def test_check_prompts_and_step_info():
    prompts = {"agent_turn": ["контекст: Выбранный билет туда 024А"]}
    assert B.check_prompts({"agent_turn": ["024А"]}, prompts) == []
    assert B.check_prompts({"agent_turn": ["741Г"], "agent_force_plan": ["x"]}, prompts) == [
        "промпт agent_turn без '741Г'", "llm_prompt_contains: вызова agent_force_plan не было"]
    body = {"hotel": {"status": "ready"}, "outbound": {"status": "loading"}}
    info = B.step_info("/trips/1/booking-search", {"refresh": True}, [body, body], [{"tool": "search_rail"}], 1)
    assert info["sections"] == {"ready": 2, "loading": 2} and info["refresh_calls"] == 1 and info["cache_repeat"] == 0
    assert B.step_info("/trips/1/booking-search", {}, [body], [], 2)["cache_repeat"] == 1
    assert B.step_info("/trips/1/choice", {}, [{}], [], 0) == {"mcp": []}


def test_canned_tool_calls_run_offered_tools_and_record_prompts():
    calls = []

    async def handler(name, args):
        calls.append((name, args))
        if name == "search_tickets":
            raise RuntimeError("инструмент упал")
        return {"hotels": []}

    fake = I.CannedLLM()
    fake.load([{"label": "agent_turn", "tool_calls": [{"name": "search_hotels", "arguments": {"city": "Казань"}},
                                                      {"name": "search_tickets", "arguments": {}}],
                "response": {"reply": "ok"}}])
    tools = [{"type": "function", "function": {"name": "search_hotels"}},
             {"type": "function", "function": {"name": "search_tickets"}}]
    out = asyncio.run(fake.complete_json([{"role": "user", "content": "привет"}], tools=tools, tool_handler=handler,
                                         label="agent_turn"))
    assert out == {"reply": "ok"} and calls == [("search_hotels", {"city": "Казань"}), ("search_tickets", {})]
    assert fake.prompts == {"agent_turn": ["привет"]} and fake.unexpected == []
    fake.load([{"label": "agent_turn", "tool_calls": [{"name": "search_hotels"}], "response": {"reply": "ok"}}])
    asyncio.run(fake.complete_json([], tools=None, tool_handler=None, label="agent_turn"))
    assert fake.unexpected == ["agent_turn: инструмент search_hotels не предложен модели"]
    bad = {"version": 1, "id": "x", "steps": [{"request": {"method": "POST", "path": "/chat"}, "llm": [
        {"label": "agent_turn", "raw": "{}", "tool_calls": [{"name": "x"}]}]}]}
    assert any("tool_calls" in e for e in I.validate_scenario(bad))


def test_json_len_check():
    body = {"tickets": {"outbound": {"items": [1, 2, 3]}}}
    assert I.check_response({"json_len": {"tickets.outbound.items": 3}}, 200, body) == []
    assert I.check_response({"json_len": {"tickets.outbound.items": 2, "hotels.items": 0}}, 200, body) == [
        "len(tickets.outbound.items)=3, ожидали 2", "len(hotels.items)=нет, ожидали 0"]


# ---------- метрики и отчёт ----------

def _booking_result(sid, **kw):
    base = {"id": sid, "operation": "integration", "repeat": 0, "pass": True, "failed": [], "outcome": "ok",
            "calls": 0, "cost_rub": 0.0, "judge_requested": False, "judge": None, "steps": 2, "db_items": 0,
            "db": {}, "llm_canned": 0, "network_blocked": 0, "network_served": {"tutu_mcp": 3}, "events": {},
            "mcp_requests": 3, "mcp_by_tool": {"search_hotels": 1, "search_rail": 2}, "mcp_errors": 0,
            "mcp_sessions": 1, "mcp_fixtures": ["a.json"], "cache_hits": 3, "cache_misses": 3, "checkout_links": 0,
            "checkout_errors": 0, "booking_sections": {"ready": 3}, "booking_refresh_calls": 0,
            "booking_cache_repeats": 0, "choice_persisted": 0, "unknown_ids_dropped": 0, **I.route_summary([])}
    return {**base, **kw}


def _report(results, suite="bookings"):
    return I.build_report(results, [], run_id="t", suite=suite, db_url="postgresql+asyncpg://u:p@h:1/d",
                          alembic_head="x")


def test_booking_metrics_and_report_section():
    results = [_booking_result("bookings.a", booking_cache_repeats=1, checkout_links=2, choice_persisted=1),
               _booking_result("bookings.b", mcp_requests=4, mcp_by_tool={"search_rail": 2, "search_hotels": 2},
                               mcp_errors=1, booking_sections={"ready": 1, "error": 1, "loading": 3},
                               booking_refresh_calls=3, unknown_ids_dropped=2)]
    report = _report(results)
    m = report["metrics"]
    assert (m["mcp_calls_total"], m["mcp_errors"], m["cache_hits"], m["cache_misses"], m["checkout_links"],
            m["choice_persisted"], m["unknown_ids_dropped"]) == (7, 1, 6, 6, 2, 1, 2)
    assert m["booking_ready_rate"] == round(4 / 5, 4)
    assert report["bookings"]["missing"] == [] and report["warnings"] == []
    assert report["bookings"]["by_tool"] == {"search_hotels": 3, "search_rail": 4}
    assert report["scenarios"]["bookings.b"]["booking_sections"]["error"] == 1
    md = render("md", report)
    assert "## Бронирование" in md and "### Метрики бронирования" in md and "### Секции и кэш" in md
    assert "`bookings.b` | 4 | search_rail×2, search_hotels×2 | 1 | ready×1, error×1, loading×3 |" in md
    assert "проверено не полностью" not in md
    assert "<h2>Бронирование</h2>" in render("html", report)


def test_report_warns_when_cache_refresh_choice_or_degradation_unchecked():
    report = _report([_booking_result("bookings.a"),
                      _booking_result("bookings.b", **{"pass": False, "booking_cache_repeats": 1,
                                                       "booking_sections": {"disabled": 3}})])
    assert len(report["bookings"]["missing"]) == 4
    assert any(w.startswith("бронирование: ни один сценарий не проверил") for w in report["warnings"])
    assert "**Бронирование проверено не полностью:**" in render("md", report)


def test_other_suites_have_no_booking_fields():
    result = {k: v for k, v in _booking_result("chat.a").items() if k not in B.RESULT_KEYS}
    report = _report([result], suite="chat")
    assert "bookings" not in report and not set(B.RESULT_KEYS) & set(report["scenarios"]["chat.a"])
    assert report["metrics"]["mcp_calls_total"] is None and report["metrics"]["booking_ready_rate"] is None
    assert "## Бронирование" not in render("md", report)


def test_booking_metrics_are_integration_only():
    ids = {"booking_ready_rate", "mcp_calls_total", "mcp_errors", "cache_hits", "cache_misses", "checkout_links",
           "choice_persisted", "unknown_ids_dropped"}
    assert ids <= {m.id for m in M.registry(group="integration")}
    assert not ids & {m.id for m in M.registry()}


def test_bookings_and_fixtures_doctests():
    import doctest

    from app.eval import fixtures
    assert doctest.testmod(B).failed == 0 and doctest.testmod(B).attempted >= 8
    assert doctest.testmod(fixtures).failed == 0


def test_cli_dry_run_includes_bookings(capsys):
    import eval_integration
    assert eval_integration.main(["--suite", "chat,routes,web,bookings", "--dry-run"]) == 0
    assert "bookings.single_flight" in capsys.readouterr().out


# ---------- Postgres ----------

def _pg_url():
    return I.resolve_db_url(None, os.environ) if os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_HOST") \
        else None


def _run_bookings(url, run_dir, scenarios):
    async def execute():
        db = I.Database(url)
        try:
            await db.ping()
            assert await db.foreign_users() == 0, "БД не тестовая"
            results = await I.IntegrationRunner(db, run_dir).run(scenarios)
            return results, await db.table_rows()
        finally:
            await db.dispose()

    with I.run_environment(url, run_dir, "bookings"):
        head = I.migrate()
        results, rows_after = asyncio.run(execute())
        report = I.build_report([r for r in results if not r["id"].startswith("bookings.negative")],
                                I.read_events(run_dir), run_id="pytest", suite="bookings", db_url=url,
                                alembic_head=head)
    return results, rows_after, report


# Точное число вызовов MCP (tools/call) по сценариям и инструментам
EXPECTED_MCP = {
    "bookings.prefetch_all_ready": {"search_hotels": 1, "search_rail": 2},
    "bookings.empty_section_avia": {"search_avia": 2, "search_hotels": 1, "search_rail": 2},
    "bookings.hotels_500_partial": {"search_avia": 2, "search_hotels": 2, "search_rail": 2},
    "bookings.timeout_refresh": {"search_hotels": 2, "search_rail": 4},
    "bookings.cache_ttl_refresh": {"search_hotels": 3, "search_rail": 6},
    "bookings.params_change_new_key": {"create_checkout_link": 1, "search_hotels": 2, "search_rail": 4},
    "bookings.single_flight": {"search_hotels": 2, "search_rail": 4},
    "bookings.choice_persisted": {"create_checkout_link": 2, "search_hotels": 1, "search_rail": 2},
    "bookings.choice_shapes_route": {"create_checkout_link": 3, "search_hotels": 1, "search_rail": 2},
    "bookings.unknown_ids_dropped": {"create_checkout_link": 2, "search_hotels": 1, "search_rail": 2},
    "bookings.checkout_links": {"create_checkout_link": 5, "search_hotels": 1, "search_rail": 2},
    "bookings.tutu_disabled": {},
}


@pytest.mark.postgres
@pytest.mark.skipif(_pg_url() is None, reason="нужен Postgres: DATABASE_URL или POSTGRES_HOST")
def test_bookings_suite_on_postgres_is_green_deterministic_and_cleans_up(tmp_path):
    url = _pg_url()
    # негативные контроли: повтор «из кэша», которого нет (ждём вызов); маршрут с выдуманным временем поезда;
    # лишняя MCP-фикстура (ждали поиск, а он из кэша)
    cache = _scenario("bookings.cache_ttl_refresh")
    cache["id"] = "bookings.negative_cache_expected_call"
    cache["steps"][2]["expect"]["mcp_requests"] = {"search_rail": 2, "search_hotels": 1}
    route = _scenario("bookings.choice_shapes_route")
    route["id"] = "bookings.negative_wrong_count"
    route["steps"][5]["expect"]["trip"]["items"] = 999   # фактический hybrid-план даёт 9 пунктов
    extra = _scenario("bookings.prefetch_all_ready")
    extra["id"] = "bookings.negative_extra_fixture"
    extra["steps"][1]["mcp"] = [{"tool": "search_hotels", "fixture": "hotels_kazan_0614.json"}]
    first = _run_bookings(url, tmp_path / f"a-{uuid.uuid4().hex[:6]}", _scenarios())
    second = _run_bookings(url, tmp_path / f"b-{uuid.uuid4().hex[:6]}", _scenarios())
    negative, *_ = _run_bookings(url, tmp_path / f"c-{uuid.uuid4().hex[:6]}", [cache, route, extra])
    results, rows_after, report = first
    assert all(r["pass"] and not r.get("known_failure") for r in results)
    assert {r["id"]: r["mcp_by_tool"] for r in results} == EXPECTED_MCP
    bad_calls = [(r["id"], r["network_blocked"], r["calls"], r["cost_rub"]) for r in results
                 if r["network_blocked"] or r["calls"] or r["cost_rub"]]
    assert not bad_calls, bad_calls
    m = report["metrics"]
    assert m["integration_pass_rate"] == 1.0 and m["integration_scenarios"] == 12
    assert (m["llm_calls_real"], m["integration_cost_rub"], m["network_blocked"]) == (0, 0, 0)
    assert m["mcp_calls_total"] == sum(sum(t.values()) for t in EXPECTED_MCP.values()) == 66
    assert (m["mcp_errors"], m["checkout_links"], m["choice_persisted"], m["unknown_ids_dropped"]) == (7, 9, 8, 3)
    assert report["bookings"]["missing"] == []
    assert not report["warnings"], report["warnings"]
    by_id = {r["id"]: r for r in results}
    assert by_id["bookings.tutu_disabled"]["mcp_sessions"] == 0
    assert by_id["bookings.single_flight"]["booking_sections"]["loading"] == 10
    assert rows_after == dict.fromkeys(I.CLEAN_TABLES, 0)
    neg = {r["id"]: " | ".join(r["failed"]) for r in negative}
    assert all(not r["pass"] for r in negative)
    assert "mcp_requests: —, ожидали search_hotels×1, search_rail×2" in neg["bookings.negative_cache_expected_call"]
    assert "trip.items=9, ожидали 999" in neg["bookings.negative_wrong_count"]
    assert "неиспользованная MCP-фикстура: search_hotels:hotels_kazan_0614.json" in neg[
        "bookings.negative_extra_fixture"]
    # детерминизм: второй прогон — те же метрики, вызовы и статусы секций
    *_, again = second
    assert again["metric_values"] == report["metric_values"]
    for sid, sc in report["scenarios"].items():
        for key in (*B.RESULT_KEYS, "events", "db"):
            assert again["scenarios"][sid][key] == sc[key], (sid, key)
