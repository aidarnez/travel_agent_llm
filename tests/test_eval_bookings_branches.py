"""Ветки набора bookings (app/eval/bookings.py), не покрытые test_eval_integration_bookings.py: схема steps[].mcp,
JSON-RPC фикстурной сети MCP Туту без настоящего клиента, сброс состояния, чистые проверки и итог сценария.
Без сети и БД."""
import asyncio
import json

import httpx
import pytest

from app.eval import bookings as B

MCP_URL = "https://mcp.tutu.ru/mcp"
KEY_A, KEY_B = "a" * 64, "b" * 64


@pytest.fixture
def mcp_url(monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("TUTU_MCP_URL", MCP_URL)
    get_settings.cache_clear()
    yield MCP_URL
    get_settings.cache_clear()


class _Specs:
    """Fixtures.mcp-заглушка: отдаёт заданную спецификацию ответа (или None — вызов не запланирован)."""

    def __init__(self, spec):
        self.spec = spec
        self.calls = []

    def mcp(self, tool, args):
        self.calls.append((tool, args))
        return None if self.spec is None else {"fixture": "stub.json", **self.spec}


def _request(body, url=MCP_URL, method="POST"):
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return httpx.Request(method, url, content=content)


def _call(name="search_rail", arguments=None, rid=3):
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": name, "arguments": arguments if arguments is not None else {"origin": "Москва"}}}


# ---------- схема steps[].mcp ----------

def test_validate_mcp_shapes():
    assert B.validate_mcp({"tool": "search_rail"}, "steps[0]") == ["steps[0].mcp: список"]
    assert B.validate_mcp(["search_rail"], "steps[0]") == ["steps[0].mcp[0]: объект"]
    errors = B.validate_mcp([{"tool": "search_rail", "args": ["origin"], "fixture": "rail_msk_kzn_0614.json"}], "s")
    assert errors == ["s.mcp[0].args: {поле: значение} — подмножество аргументов вызова"]
    assert B.validate_mcp([{"tool": "search_rail", "fixture": "rail_msk_kzn_0614.json", "note": "ok"}], "s") == []


# ---------- ответы MCP по фикстуре ----------

def test_mcp_result_shapes():
    assert B.mcp_result({}) == {}
    assert B.mcp_result({"result": {"isError": True}}) == {"isError": True}
    assert B.mcp_result({"text": {"a": "б"}}) == {"content": [{"type": "text", "text": '{"a": "б"}'}]}
    structured = B.mcp_result({"structured": {"offers": []}})
    assert structured["structuredContent"] == {"offers": []}
    assert B.mcp_outcome({"raise": "connect"}) == "error"
    assert B.mcp_outcome({"rpc_error": {"code": -1}}) == "error"


def test_rpc_unknown_method_is_blocked():
    network = B.TutuFixtureNetwork(_Specs({"structured": {}}))
    assert network.rpc(_request({}), {"method": "resources/list", "id": 1}) is None
    assert network.rpc(_request({}), {}) is None
    assert network.mcp == [] and network.served == []


def test_rpc_unplanned_tools_call_is_blocked():
    specs = _Specs(None)
    network = B.TutuFixtureNetwork(specs)
    assert network.rpc(_request({}), _call(arguments="не объект")) is None
    assert specs.calls == [("search_rail", {})]       # аргументы-не-объект → {}
    assert network.mcp == []


def test_rpc_recorded_connect_failure_raises_connect_error():
    network = B.TutuFixtureNetwork(_Specs({"raise": "connection reset"}))
    with pytest.raises(httpx.ConnectError, match="connection reset"):
        network.rpc(_request({}), _call())
    assert network.mcp == [{"tool": "search_rail", "fixture": "stub.json", "outcome": "error"}]
    assert network.served == ["tutu_mcp"]


def test_rpc_success_and_http_error():
    ok = B.TutuFixtureNetwork(_Specs({"structured": {"offers": [1]}}))
    response = ok.rpc(_request({}), _call(rid=9))
    assert response.status_code == 200
    assert response.json()["id"] == 9 and response.json()["result"]["structuredContent"] == {"offers": [1]}
    failed = B.TutuFixtureNetwork(_Specs({"status": 503, "body": {"error": "down"}}))
    assert failed.rpc(_request({}), _call()).status_code == 503
    assert failed.mcp[0]["outcome"] == "error"


def test_respond_async_other_hosts_and_bad_json(mcp_url):
    network = B.TutuFixtureNetwork(_Specs({"structured": {}}))
    # чужой адрес или не POST — обычная блокировка NetworkGuard (respond → None)
    assert asyncio.run(network.respond_async(_request(_call(), url="https://example.test/mcp"))) is None
    assert asyncio.run(network.respond_async(_request(b"", method="GET"))) is None
    # битое тело JSON-RPC — запрос блокируется, фикстуры не спрашиваются
    assert asyncio.run(network.respond_async(_request(b"{not json"))) is None
    assert network.fixtures.calls == []
    # тело-не-объект — как пустой запрос (метода нет → блок)
    assert asyncio.run(network.respond_async(_request(b"[1, 2]"))) is None
    # нормальный tools/call на адрес MCP — ответ фикстурой
    response = asyncio.run(network.respond_async(_request(_call())))
    assert response.status_code == 200 and network.served == ["tutu_mcp"]


def test_reset_state_tolerates_client_of_closed_loop():
    from app.tutu import tutu

    class _OldClient:
        closed = False

        async def aclose(self):
            raise RuntimeError("Event loop is closed")

    original = tutu._client
    tutu._client, tutu._session_id = _OldClient(), "old-session"
    try:
        asyncio.run(B.reset_state())
        assert tutu._client is None and tutu._session_id is None
        assert next(tutu._ids) == 1
    finally:
        tutu._client = original


# ---------- чистые проверки ----------

def test_path_helpers_and_non_dict_bodies():
    assert B.is_choice("/trips/5/choice?x=1") and not B.is_choice("/trips/5/booking-search")
    assert B.is_booking_search("/trips/5/booking-search?refresh=1")
    assert B.section_statuses(None) == {} and B.section_statuses([1]) == {}
    assert B.section_keys("text") == {}
    assert B.section_keys({"hotel": {"key": KEY_A}, "outbound": "x"}) == {"hotel": KEY_A}


def test_check_sections_ready_without_key_or_items():
    body = {"hotel": {"status": "ready", "key": "short", "result": {"items": []}}}
    assert B.check_sections({"hotel": "ready"}, body) == ["sections.hotel: ready без вариантов",
                                                           "sections.hotel: нет search_key"]
    assert B.check_sections({"outbound": "error"}, body) == ["sections.outbound=None, ожидали 'error'"]


def test_check_mcp_requests_total_and_zero():
    served = [{"tool": "search_rail"}]
    assert B.check_mcp_requests(1, served) == []
    assert B.check_mcp_requests(0, served) == ["mcp_requests=1 (search_rail×1), ожидали 0"]
    assert B.check_mcp_requests({"search_rail": 0}, served) == ["mcp_requests: search_rail×1, ожидали 0"]
    assert B.check_mcp_requests({}, []) == []


def test_check_key_changed():
    before = {"hotel": KEY_A, "outbound": KEY_A}
    assert B.check_key_changed({"hotel": True}, None, {}) == [
        "search_key_changed: в сценарии не было предыдущего booking-search"]
    body = {"hotel": {"key": KEY_B}, "outbound": {"key": KEY_A}}
    assert B.check_key_changed({"hotel": True, "outbound": False}, before, body) == []
    assert B.check_key_changed({"hotel": False, "outbound": True}, before, body) == [
        "search_key_changed.hotel: изменился, ожидали тот же",
        "search_key_changed.outbound: тот же, ожидали изменился"]
    assert B.check_key_changed({"return": True}, before, body) == [
        "search_key_changed.return: нет ключа (было None, стало None)"]


def test_check_choice_unexpected_missing_and_service_field():
    meta = {"hotel_choice": {"id": "h-1", "checkout_ref": "x"}, "ticket_choice": {"outbound": {"id": "t-1"}}}
    assert B.check_choice({"hotel": None}, meta) == ["choice_in_meta.hotel: есть выбор 'h-1', ожидали без выбора"]
    assert B.check_choice({"return": "t-2"}, meta) == ["choice_in_meta.return: выбора нет, ожидали 't-2'"]
    assert B.check_choice({"hotel": {"id": "h-1", "price_total": 10}}, meta) == [
        "choice_in_meta.hotel.price_total=None, ожидали 10", "choice_in_meta.hotel: в выборе служебный checkout_ref"]
    assert B.check_choice({"outbound": "t-1", "return": None}, meta) == []


def test_check_items_added_count_and_kinds():
    before = [{"id": 1, "kind": "place"}]
    after = before + [{"id": 2, "kind": "stay", "title": "Отель"}, {"id": 3, "kind": "place", "title": "Кремль"}]
    assert B.check_items_added({"count": 2, "kinds": {"stay": 1, "place": 1}}, before, after, {}) == []
    assert B.check_items_added({"count": 1, "kinds": {"transport": 1, "stay": 1}}, before, after, {}) == [
        "items_added=2, ожидали 1", "items_added.transport=0, ожидали 1"]
    assert B.check_items_added({"match_choice": True}, before, after, {}) == [
        "items_added: #2 «Отель»: отель не из выбора пользователя"]


def test_check_prompts():
    prompts = {"agent_turn": ["бриф: Казань, поезд"]}
    assert B.check_prompts({"agent_turn": ["Казань"]}, prompts) == []
    assert B.check_prompts({"agent_turn": ["Сочи"], "judge": ["x"]}, prompts) == [
        "промпт agent_turn без 'Сочи'", "llm_prompt_contains: вызова judge не было"]


# ---------- итоги ----------

def test_booking_summary():
    network = B.TutuFixtureNetwork(_Specs(None))
    network.sessions = 2
    probe = B.PrefetchProbe()
    probe.hits, probe.misses = 3, 4
    infos = [
        {"mcp": [{"tool": "search_rail", "fixture": "r.json", "outcome": "ok"},
                 {"tool": "search_hotels", "fixture": "h.json", "outcome": "error"}],
         "sections": {"ready": 1, "error": 1}, "refresh_calls": 0, "cache_repeat": 0},
        {"mcp": [{"tool": B.CHECKOUT_TOOL, "fixture": "c.json", "outcome": "ok"},
                 {"tool": B.CHECKOUT_TOOL, "fixture": "c.json", "outcome": "error"}],
         "sections": {"ready": 2}, "refresh_calls": 2, "cache_repeat": 1, "choice_ok": 1},
        {"mcp": []},
    ]
    events = [{"event": "agent_postcheck", "unknown_ids": 2}, {"event": "other", "unknown_ids": 9},
              {"event": "agent_postcheck"}]
    summary = B.booking_summary(infos, network, probe, events)
    assert set(summary) == set(B.RESULT_KEYS)
    assert summary == {
        "mcp_requests": 4, "mcp_by_tool": {B.CHECKOUT_TOOL: 2, "search_hotels": 1, "search_rail": 1},
        "mcp_errors": 2, "mcp_sessions": 2, "mcp_fixtures": ["r.json", "h.json", "c.json", "c.json"],
        "cache_hits": 3, "cache_misses": 4, "checkout_links": 1, "checkout_errors": 1,
        "booking_sections": {"error": 1, "ready": 3}, "booking_refresh_calls": 2, "booking_cache_repeats": 1,
        "choice_persisted": 1, "unknown_ids_dropped": 2}


def test_ready_rate_without_final_sections():
    assert B.ready_rate({"loading": 3, "disabled": 1}) is None
    assert B.ready_rate({"ready": 1, "empty": 1}) == 0.5
