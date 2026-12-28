"""Интеграционный eval платного веб-поиска (набор web, app/eval/integration.py, P3).

Без БД: набор и записанные ответы polza (fixtures/websearch), схема steps[].web и expect.{web_requests, cost_rub,
cards, items}, env сценария; выбор web-фикстуры по модели/плагину/названию, WebFixtureNetwork (polza, titles=
Википедии, блокировка незапланированных запросов) вместе с настоящим post_chat; проверки no_invented_coords,
lat_set, cost; метрики web_* и раздел «Веб-поиск» отчёта. С маркером `postgres`: набор web дважды на Postgres —
pass rate 1.0, точное число платных запросов по сценариям, 0 сети и 0 ₽ реальных, детерминизм, таблицы пусты;
негативные контроли (выдуманная точка, лишний платный запрос) проваливаются.
"""
import asyncio
import copy
import json
import os
import sys
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from app.eval import integration as I  # noqa: E402
from app.eval import metrics as M  # noqa: E402
from app.eval.fixtures import Fixtures  # noqa: E402
from app.eval.renderers import render  # noqa: E402

WEB_DIR = I.SCENARIOS_DIR / "fixtures" / "websearch"
CHAT_MODEL = "openai/gpt-6.1-sol"
MAP_MODEL = "qwen/qwen3.8-flash"


@pytest.fixture(autouse=True)
def _web_models(monkeypatch):
    """Модели веб-поиска по умолчанию (как в config.py), даже если .env их переопределяет."""
    from app.config import get_settings
    monkeypatch.setenv("CHAT_WEB_SEARCH_MODEL", CHAT_MODEL)
    monkeypatch.setenv("PLACES_WEB_SEARCH_MODEL", MAP_MODEL)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _scenarios():
    return I.load_scenarios("web")


def _scenario(sid):
    return copy.deepcopy(next(s for s in _scenarios() if s["id"] == sid))


def _web_entries(s):
    return [e for step in s["steps"] for e in step.get("web") or []]


# ---------- набор и фикстуры ----------

def test_web_suite_is_valid_and_covers_both_surfaces():
    scenarios = _scenarios()
    assert 10 <= len(scenarios) <= 12
    assert {s["id"]: I.validate_scenario(s) for s in scenarios} == {s["id"]: [] for s in scenarios}
    assert "web" in I.suites()
    paths = {step["request"]["path"].split("?")[0] for s in scenarios for step in s["steps"]}
    assert "/chat" in paths and "/trips/{trip_id}/map-locations" in paths
    assert all(s["sources"]["web"] is True for s in scenarios)
    # каждый шаг, где ждём платный запрос, прямо говорит сколько
    for s in scenarios:
        for step in s["steps"]:
            if step.get("web"):
                assert step["expect"]["web_requests"] == len(step["web"]), s["id"]


def test_every_websearch_fixture_is_used_and_well_formed():
    used = {e["fixture"] for s in _scenarios() for e in _web_entries(s)}
    files = {p.name for p in WEB_DIR.glob("*.json")}
    assert used == files
    statuses = set()
    for name in files:
        spec = json.loads((WEB_DIR / name).read_text(encoding="utf-8"))
        assert spec.get("_comment")
        if "raise" in spec:
            assert spec["raise"] == "timeout"
            statuses.add("timeout")
            continue
        statuses.add(spec["status"])
        body = spec["body"]
        if spec["status"] >= 400:
            assert body["error"]["code"]
            continue
        usage = body["usage"]
        assert type(usage["cost_rub"]) is float and usage["prompt_tokens"] and usage["completion_tokens"]
        assert usage["server_tool_use"]["web_search_requests"] == 1
        assert isinstance(usage["plugins"]["web"]["pipeline"]["results"], list)
        json.loads(body["choices"][0]["message"]["content"])   # content — JSON, как просит промпт
        assert body["model"] in (CHAT_MODEL, MAP_MODEL)
    assert statuses == {200, 400, "timeout"}


def test_negative_fixtures_contain_model_claims_that_must_not_pass():
    """Конфликт, bbox, «только ссылки», выдуманное место в чате: модель называет координаты — проверка, что их
    не записали, имеет смысл только если они в фикстуре есть."""
    for name in ("map_ushkova_conflict.json", "map_blue_lakes_outside_bbox.json", "map_gorky_links_only.json",
                 "chat_kazan_success.json"):
        body = json.loads((WEB_DIR / name).read_text(encoding="utf-8"))["body"]
        assert I.model_claims(body), name
    lakes = json.loads((WEB_DIR / "map_blue_lakes_outside_bbox.json").read_text(encoding="utf-8"))["body"]
    (lat, lon), = [p for s in I.web_sources(lakes) for p in I.snippet_coords(s["snippet"])]
    assert lon < 40   # Москва, вне bbox Казани


# ---------- схема ----------

def _map_step(**expect):
    return {"request": {"method": "POST", "path": "/trips/1/map-locations?web_search=true"},
            "web": [{"for": "map", "name": "Музей", "fixture": "map_tukay_verified.json"}],
            "expect": {"status": 200, **expect}}


def _web_scenario(step, **extra):
    return {"version": 1, "id": "x", "sources": {"web": True}, "steps": [step], **extra}


@pytest.mark.parametrize("expect, needle", [
    ({"web_requests": -1}, "web_requests: целое ≥ 0"),
    ({"web_requests": 1.0}, "web_requests: целое ≥ 0"),
    ({"web_requests": True}, "web_requests: целое ≥ 0"),
    ({"cost_rub": "0.4"}, "cost_rub: число"),
    ({"cost_rub": {"value": 1}}, "cost_rub: число"),
    ({"cards": {"verified": 1}}, "expect.cards: поля из"),
    ({"cards": {"no_invented_coords": False}}, "no_invented_coords — true"),
    ({"items": {"lat_set": [0]}}, "lat_set: [номер пункта с 1]"),
    ({"items": {"lat_set": "1"}}, "lat_set: [номер пункта с 1]"),
    ({"items": {"source_url": {"a": "x"}}}, "source_url"),
    ({"items": {"lat": [1]}}, "expect.items: поля из"),
])
def test_validate_web_expect(expect, needle):
    errors = I.validate_scenario(_web_scenario(_map_step(**expect)))
    assert any(needle in e for e in errors), errors


def test_validate_web_expect_accepts_valid_fields():
    step = _map_step(web_requests=0, cost_rub={"value": 0.4, "tol": 0.01},
                     cards={"verified_min": 1, "max": 2, "no_invented_coords": True},
                     items={"lat_set": [], "no_invented_coords": True, "source_url": {"1": "kazan"}})
    assert I.validate_scenario(_web_scenario(step)) == []


@pytest.mark.parametrize("web, needle", [
    ([{"for": "sonar", "fixture": "map_tukay_verified.json"}], ".for: одно из"),
    ([{"for": "map", "fixture": "nope.json"}], "нет файла fixtures/websearch/nope.json"),
    ([{"for": "map", "fixture": "../osm.json"}], ".fixture: имя файла"),
    ([{"for": "map", "fixture": "map_tukay_verified.json", "times": 2}], "неизвестные поля ['times']"),
    ([{"for": "map", "name": "", "fixture": "map_tukay_verified.json"}], ".name: непустая строка"),
    ({"for": "map"}, ".web: список"),
])
def test_validate_web_entries(web, needle):
    step = {**_map_step(), "web": web}
    errors = I.validate_scenario(_web_scenario(step))
    assert any(needle in e for e in errors), errors


def test_web_step_requires_sources_web_and_env_is_whitelisted():
    s = _web_scenario(_map_step())
    s["sources"] = {"catalog": False}
    assert any("нужен sources.web=true" in e for e in I.validate_scenario(s))
    s = _web_scenario(_map_step(), env={"POLZA_API_KEY": "real"})
    assert any("env:" in e for e in I.validate_scenario(s))
    assert I.validate_scenario(_web_scenario(_map_step(), env={"PLACES_WEB_SEARCH_MAX_ITEMS": "2"})) == []
    s = _web_scenario(_map_step())
    s["sources"] = {"web": "yes", "places": ["x.txt"]}
    errors = I.validate_scenario(s)
    assert any("sources.web: bool" in e for e in errors) and any("sources.places" in e for e in errors)


def test_scenario_env_overrides_and_restores(monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("PLACES_WEB_SEARCH_MAX_ITEMS", "12")
    get_settings.cache_clear()
    with I.scenario_env({"PLACES_WEB_SEARCH_MAX_ITEMS": "2"}):
        assert get_settings().places_web_search_max_items == 2
    assert os.environ["PLACES_WEB_SEARCH_MAX_ITEMS"] == "12" and get_settings().places_web_search_max_items == 12
    with pytest.raises(I.ScenarioError):
        with I.scenario_env({"POLZA_API_KEY": "x"}):
            pass


def test_suite_env_web_uses_a_fake_key_and_keeps_chat_routes_unchanged():
    web = I.SUITE_ENV["web"]
    assert web["PLACES_WEB_SEARCH_ENABLED"] == "true" and web["POLZA_API_KEY"].startswith("eval-fixture")
    routes = I.SUITE_ENV["routes"]
    assert {k: routes[k] for k in ("PLACES_ENABLED", "OSM_ROUTES_ENABLED")} == {
        "PLACES_ENABLED": "true", "OSM_ROUTES_ENABLED": "true"}
    assert I.SUITE_ENV["chat"]["POLZA_API_KEY"].startswith("eval-fixture")
    assert I.RUN_ENV["PLACES_WEB_SEARCH_ENABLED"] == "false" and I.RUN_ENV["POLZA_API_KEY"] == ""


# ---------- выбор фикстуры и сеть ----------

def test_fixture_web_search_matches_kind_and_name_once():
    fx = Fixtures()
    fx.use_web([{"for": "map", "name": "Музей Тукая", "fixture": "map_tukay_verified.json"},
                {"for": "chat", "fixture": "chat_timeout.json"}])
    assert fx.web_search(kind="chat", text="Что посмотреть в Казани?")["raise"] == "timeout"
    assert fx.web_search(kind="map", text='{"query_name": "Музей чак-чака"}') is None   # не то место
    spec = fx.web_search(kind="map", text='{"query_name": "музей тукая"}')              # регистр не важен
    assert spec["fixture"] == "map_tukay_verified.json" and spec["status"] == 200
    assert fx.web_search(kind="map", text="Музей Тукая") is None                        # запись — один раз
    assert fx.web_leftovers() == [] and len(fx.web_unexpected) == 2
    fx.use_web([{"for": "map", "fixture": "map_tukay_verified.json"}])
    assert fx.web_unexpected == [] and fx.web_leftovers() == ["map_tukay_verified.json"]


def test_fixture_places_extend_geocode_only_for_the_scenario():
    fx = Fixtures()
    assert fx.geocode("Казань") == []
    fx.use_sources({"places": ["web_places.json"]})
    assert fx.geocode("казань")[0]["addresstype"] == "city"
    assert fx.wiki_titles(["Зилантов монастырь", "Нет такого"], "ru")[0]["pageid"] == 91001
    assert fx.wiki_titles(["Зилантов монастырь"], "en") == []
    fx.use_sources({})
    assert fx.geocode("Казань") == [] and fx.wiki_titles(["Зилантов монастырь"]) == []


def _polza(body):
    from app.config import get_settings
    return httpx.Request("POST", get_settings().llm_base_url.rstrip("/") + "/chat/completions", json=body)


def _body(model, *, web=True, text="Что посмотреть в Казани?"):
    return {"model": model, "messages": [{"role": "user", "content": text}],
            **({"plugins": [{"id": "web", "engine": "google", "search_prompt": text}]} if web else {})}


def test_web_network_serves_polza_by_model_and_plugin_and_blocks_the_rest():
    from app.config import get_settings
    fx = Fixtures()
    fx.use_sources({"places": ["web_places.json"]})
    net = I.WebFixtureNetwork(fx)
    fx.use_web([{"for": "chat", "fixture": "chat_kazan_success.json"},
                {"for": "map", "fixture": "chat_bad_request_400.json"}])
    r = net.respond(_polza(_body(CHAT_MODEL)))
    assert r.status_code == 200 and r.json()["usage"]["cost_rub"] == 2.4137
    assert (55.7987, 49.1056) in net.claims and net.trusted == []   # сниппеты чата без координат
    assert net.respond(_polza(_body(CHAT_MODEL, web=False))) is None   # LLM без плагина — не веб-поиск
    assert net.respond(_polza(_body("openai/other"))) is None          # чужая модель — незапланировано
    assert net.respond(_polza(_body(MAP_MODEL))).status_code == 400
    assert net.respond(_polza(_body(MAP_MODEL))) is None               # записи кончились
    assert [w["kind"] for w in net.web] == ["chat", "map"] and net.served == ["polza_web", "polza_web"]
    wiki = net.respond(httpx.Request("GET", "https://ru.wikipedia.org/w/api.php",
                                     params={"titles": "Зилантов монастырь|Кофейня", "prop": "coordinates"}))
    assert [p["title"] for p in wiki.json()["query"]["pages"]] == ["Зилантов монастырь"]
    assert (55.8112, 49.0998) in net.trusted
    geo = net.respond(httpx.Request("GET", get_settings().osm_nominatim_url, params={"q": "Казань"}))
    assert geo.json()[0]["name"] == "Казань" and (55.796127, 49.106414) in net.trusted
    assert net.respond(httpx.Request("GET", "https://example.com/")) is None


def test_web_network_timeout_fixture_raises_like_a_real_timeout():
    fx = Fixtures()
    net = I.WebFixtureNetwork(fx)
    fx.use_web([{"for": "chat", "fixture": "chat_timeout.json"}])
    with pytest.raises(httpx.ReadTimeout):
        net.respond(_polza(_body(CHAT_MODEL)))
    assert net.web == [{"kind": "chat", "fixture": "chat_timeout.json", "status": None, "error": "timeout"}]


def test_real_post_chat_goes_through_the_fixture_and_accounts_cost(tmp_path):
    """Настоящий app.llm_transport.post_chat: запрос уходит в транспорт httpx, отвечает фикстура, llm_call
    пишет cost_rub из usage.cost_rub; незапланированный запрос блокируется как сеть."""
    from app import perf
    from app.config import get_settings
    from app.llm_transport import post_chat
    fx = Fixtures()
    net = I.WebFixtureNetwork(fx)
    fx.use_web([{"for": "map", "name": "Дом Ушковой", "fixture": "map_ushkova_conflict.json"}])
    saved = perf._dir
    perf._dir = tmp_path
    get_settings.cache_clear()
    try:
        with net.active():
            data = asyncio.run(post_chat(_body(MAP_MODEL, text='{"query_name": "Дом Ушковой"}'),
                                         label="map_web_search", timeout=5))
            with pytest.raises(httpx.ConnectError):
                asyncio.run(post_chat(_body(MAP_MODEL, text="Другое"), label="map_web_search", timeout=5))
    finally:
        perf._dir = saved
    assert data["id"] == "gen-eval-map-ushkova-0001"
    assert len(net.attempts) == 1 and net.web[0]["fixture"] == "map_ushkova_conflict.json"
    calls = [e for e in I.read_events(tmp_path) if e.get("event") == "llm_call_completed"]
    assert [c.get("cost_rub") for c in calls] == [0.4412, None]
    assert I.web_step_summary(calls)["web_cost_rub"] == 0.4412 and I.real_llm_calls(calls) == []


def test_patched_llm_can_leave_post_chat_real():
    import app.llm
    import app.llm_transport
    import app.web_place_geocoding as wpg
    original = app.llm_transport.post_chat
    fake = I.CannedLLM()
    with I.patched_llm(fake, post_chat=False):
        assert app.llm.complete_json == fake.complete_json and wpg.post_chat is original
    with I.patched_llm(fake):
        assert wpg.post_chat == fake.post_chat
    assert wpg.post_chat is original


# ---------- проверки ----------

def test_snippet_and_payload_coords():
    assert I.snippet_coords("широта 55.776500, долгота 49.142300.") == [(55.7765, 49.1423)]
    assert I.snippet_coords("Часы работы: 10:00–18:00, дом 10") == []
    assert I.payload_coords({"query": {"pages": [{"coordinates": [{"lat": 1.25, "lon": 2.5}]}]}}) == [(1.25, 2.5)]
    assert I.payload_coords([{"lat": "x", "lon": "1"}, {"lat": True, "lon": 1}]) == []


def test_check_cards_catches_coordinates_taken_from_the_model():
    body = {"places": [{"title": "Кремль", "lat": 55.7986, "lon": 49.1063},
                       {"title": "НЛО", "lat": 55.8123, "lon": 49.1234}, {"title": "без точки"}]}
    trusted, claims = [(55.7986, 49.1063)], [(55.8123, 49.1234)]
    fails = I.check_cards({"verified_min": 2, "max": 3, "no_invented_coords": True}, body, trusted, claims)
    assert fails == ["cards: выдуманная точка НЛО (55.8123, 49.1234) — нет в источниках, совпадает с "
                     "утверждением модели"]
    assert I.check_cards({"verified_min": 3}, body, trusted, claims) == ["cards: подтверждено 2 < 3"]
    assert I.check_cards({"max": 0}, body, [], []) == ["cards: 3 карточек > 0"]
    assert I.check_cards({"max": 0}, {"reply": "x"}, [], []) == ["cards: в ответе нет places"]
    # 0.0007 по долготе (~45 м) — уже не та точка: координаты модели рядом с геокодером не засчитываются
    assert I.check_cards({"no_invented_coords": True}, {"places": [{"title": "К", "lat": 55.7986, "lon": 49.1056}]},
                         trusted, []) != []


def test_check_items_lat_set_invented_and_source_url():
    rows = [{"title": "A", "lat": 55.7856, "lon": 49.115, "data": {"coordinate_source_url": "https://g.example/a"}},
            {"title": "B", "lat": 55.791, "lon": 49.1214, "data": {}},
            {"title": "C", "lat": None, "lon": None, "data": {}}]
    trusted = [(55.7856, 49.115)]
    fails = I.check_items({"lat_set": [1], "no_invented_coords": True, "source_url": {"1": "g.example", "2": "x"}},
                          rows, trusted, [(55.791, 49.1214)])
    assert fails == ["items: координаты у пунктов [1, 2], ожидали [1]",
                     "items: выдуманная точка #2 B (55.791, 49.1214) — нет в источниках, совпадает с утверждением "
                     "модели",
                     "items: #2 coordinate_source_url='нет', ожидали с 'x'"]
    assert I.check_items({"lat_set": [1, 2]}, rows, [], []) == []


def test_check_cost_tolerance():
    assert I.check_cost(0.4183, 0.41835) == []
    assert I.check_cost(0.4183, 0.42) == ["cost_rub=0.42, ожидали 0.4183 ± 0.0001"]
    assert I.check_cost({"value": 1, "tol": 0.5}, 1.4) == []


def test_web_step_summary_counts_outcomes():
    events = [{"event": "map_web_place_result", "status": "verified"},
              {"event": "map_web_place_result", "status": "negative_cache_hit"},
              {"event": "map_web_search_error"},
              {"event": "chat_web_search_result", "status": "error", "cards_verified": 0},
              {"event": "chat_web_search_result", "status": "ok", "cards_verified": 2},
              {"event": "llm_call_completed", "operation": "chat_web_search", "cost_rub": 2.0},
              {"event": "llm_call_completed", "operation": "chat_web_search", "cost_rub": None},
              {"event": "llm_call_completed", "operation": "agent_turn", "cost_rub": 9.0},
              {"event": "map_web_lookup_skipped", "status": "web_search_disabled"},
              {"event": "map_locations_completed", "saved_count": 2}]
    s = I.web_step_summary(events)
    assert (s["web_llm_calls"], s["web_cost_rub"], s["web_verified"], s["web_errors"], s["web_cards"]) == \
        (2, 2.0, 2, 2, 2)
    assert s["web_statuses"] == {"negative_cache_hit": 1, "verified": 1}
    assert s["web_skipped"] == ["web_search_disabled"] and s["coords_persisted"] == 2


# ---------- метрики и отчёт ----------

def _web_result(sid, **kw):
    base = {"id": sid, "operation": "integration", "repeat": 0, "pass": True, "failed": [], "outcome": "ok",
            "calls": 0, "cost_rub": 0.0, "judge_requested": False, "judge": None, "steps": 1, "db_items": 0,
            "db": {}, "llm_canned": 0, "network_blocked": 0, "network_served": {"polza_web": 1}, "events": {},
            "web_requests": 1, "web_fixtures": ["f.json"], "web_llm_calls": 1, "web_cost_rub": 0.5,
            "web_verified": 0, "web_errors": 0, "web_cards": 0, "web_statuses": {}, "web_skipped": [],
            "coords_persisted": 0, **I.route_summary([])}
    return {**base, **kw}


def _report(results, events=()):
    return I.build_report(results, list(events), run_id="t", suite="web", db_url="postgresql+asyncpg://u:p@h:1/d",
                          alembic_head="x")


def test_web_metrics_and_report_section():
    results = [_web_result("web.a", web_verified=1, coords_persisted=1, web_statuses={"verified": 1}),
               _web_result("web.b", web_errors=1, web_cost_rub=0.0),
               _web_result("web.c", web_requests=2, web_statuses={"negative_cache_hit": 1,
                                                                  "conflicting_coordinates": 1})]
    events = [{"event": "llm_call_completed", "operation": "map_web_search", "cost_rub": 0.5}]
    report = _report(results, events)
    m = report["metrics"]
    assert (m["web_requests_total"], m["web_verified_ratio"], m["web_error_rate"], m["web_negative_cache_hits"],
            m["web_cost_rub"], m["coords_persisted"]) == (4, 0.25, 0.25, 1, 1.0, 1)
    # фикстурный веб-поиск — не «реальный» вызов и не стоимость прогона
    assert (m["llm_calls_real"], m["integration_cost_rub"]) == (0, 0)
    assert report["web"]["missing"] == [] and report["warnings"] == []
    assert report["scenarios"]["web.c"]["web_statuses"]["negative_cache_hit"] == 1
    md = render("md", report)
    assert "## Веб-поиск" in md and "### Метрики веб-поиска" in md and "Веб-поиск не проверен" not in md
    assert "`web.c` | 2 |" in md and "конфликт" not in md.split("## Веб-поиск")[1].split("##")[0]
    assert "<h2>Веб-поиск</h2>" in render("html", report)


def test_report_warns_when_negative_cache_or_conflict_is_not_checked():
    report = _report([_web_result("web.a", web_statuses={"verified": 1}),
                      _web_result("web.b", **{"pass": False, "web_statuses": {"negative_cache_hit": 1}})])
    assert len(report["web"]["missing"]) == 2
    assert any("ни один сценарий не проверил" in w for w in report["warnings"])
    md = render("md", report)
    assert "**Веб-поиск не проверен полностью:**" in md and "conflicting_coordinates" in md


def test_chat_and_routes_reports_have_no_web_fields():
    result = {k: v for k, v in _web_result("chat.a").items() if not k.startswith(("web_", "coords_"))}
    report = I.build_report([result], [], run_id="t", suite="chat", db_url="postgresql+asyncpg://u:p@h:1/d",
                            alembic_head="x")
    assert "web" not in report and not any(k.startswith("web_") for k in report["scenarios"]["chat.a"])
    assert report["metrics"]["web_requests_total"] is None
    assert "## Веб-поиск" not in render("md", report)


def test_web_metrics_are_integration_only():
    ids = {"web_verified_ratio", "web_error_rate", "web_requests_total", "web_negative_cache_hits", "web_cost_rub",
           "coords_persisted"}
    assert ids <= {m.id for m in M.registry(group="integration")}
    assert not ids & {m.id for m in M.registry()}


def test_integration_module_doctests():
    import doctest
    result = doctest.testmod(I)
    assert result.failed == 0 and result.attempted >= 10


def test_cli_dry_run_includes_web(capsys):
    import eval_integration
    assert eval_integration.main(["--suite", "chat,routes,web", "--dry-run"]) == 0
    assert "web.map_budget" in capsys.readouterr().out


# ---------- Postgres ----------

def _pg_url():
    return I.resolve_db_url(None, os.environ) if os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_HOST") \
        else None


def _run_web(url, run_dir, scenarios):
    async def execute():
        db = I.Database(url)
        try:
            await db.ping()
            assert await db.foreign_users() == 0, "БД не тестовая"
            results = await I.IntegrationRunner(db, run_dir).run(scenarios)
            return results, await db.table_rows(), await db.catalog_state()
        finally:
            await db.dispose()

    with I.run_environment(url, run_dir, "web"):
        head = I.migrate()
        results, rows_after, catalog = asyncio.run(execute())
        report = I.build_report([r for r in results if not r["id"].startswith("web.negative")],
                                I.read_events(run_dir), run_id="pytest", suite="web", db_url=url, alembic_head=head)
    return results, rows_after, catalog, report


# Точное число платных запросов (ответов фикстур polza) по сценариям
EXPECTED_REQUESTS = {"web.chat_kazan_verified": 1, "web.chat_bad_request_400": 1, "web.chat_timeout": 2,
                     "web.chat_empty_citations": 1, "web.map_ordinary_catalog_wiki": 0, "web.map_web_verified": 1,
                     "web.map_conflict": 1, "web.map_outside_bbox": 1, "web.map_duplicates_cache_hit": 1,
                     "web.map_negative_cache": 1, "web.map_disabled": 0, "web.map_budget": 2}


@pytest.mark.postgres
@pytest.mark.skipif(_pg_url() is None, reason="нужен Postgres: DATABASE_URL или POSTGRES_HOST")
def test_web_suite_on_postgres_is_green_deterministic_and_cleans_up(tmp_path):
    url = _pg_url()
    # негативные контроли: ждём, что конфликт записал точку; лишний платный запрос; выдуманная точка модели
    conflict = _scenario("web.map_conflict")
    conflict["id"] = "web.negative_conflict_written"
    conflict["steps"][2]["expect"]["items"] = {"lat_set": [1]}
    extra = _scenario("web.map_negative_cache")
    extra["id"] = "web.negative_extra_request"
    extra["steps"][3]["web"] = [{"for": "map", "name": "Музей Горького", "fixture": "map_gorky_links_only.json"}]
    first = _run_web(url, tmp_path / f"a-{uuid.uuid4().hex[:6]}", _scenarios())
    second = _run_web(url, tmp_path / f"b-{uuid.uuid4().hex[:6]}", _scenarios())
    negative, *_ = _run_web(url, tmp_path / f"c-{uuid.uuid4().hex[:6]}", [conflict, extra])
    results, rows_after, catalog, report = first
    assert [(r["id"], r["failed"]) for r in results if not r["pass"]] == []
    assert {r["id"]: r["web_requests"] for r in results} == EXPECTED_REQUESTS
    assert all(r["network_blocked"] == 0 and r["calls"] == 0 and r["cost_rub"] == 0 for r in results)
    m = report["metrics"]
    assert m["integration_pass_rate"] == 1.0 and m["integration_scenarios"] == len(EXPECTED_REQUESTS)
    assert (m["llm_calls_real"], m["integration_cost_rub"], m["network_blocked"]) == (0, 0, 0)
    assert m["web_requests_total"] == sum(EXPECTED_REQUESTS.values())
    assert m["web_cost_rub"] == round(2.4137 + 2.4137 + 1.9021 + 0.4183 + 0.4412 + 0.3858 + 0.3967 + 0.3712
                                      + 0.4183 + 0.3967, 6)
    assert m["web_negative_cache_hits"] == 1 and m["coords_persisted"] == 9
    assert report["web"]["missing"] == [] and report["warnings"] == []
    assert rows_after == dict.fromkeys(I.CLEAN_TABLES, 0) and catalog == "absent"
    by_id = {r["id"]: r for r in negative}
    assert not by_id["web.negative_conflict_written"]["pass"]
    assert "items: координаты у пунктов [], ожидали [1]" in " | ".join(by_id["web.negative_conflict_written"]["failed"])
    reasons = " | ".join(by_id["web.negative_extra_request"]["failed"])
    assert not by_id["web.negative_extra_request"]["pass"] and "неиспользованная web-фикстура" in reasons
    # детерминизм: второй прогон — те же метрики и исходы веб-поиска
    *_, again = second
    assert again["metric_values"] == report["metric_values"]
    for sid, sc in report["scenarios"].items():
        for key in ("web_requests", "web_fixtures", "web_statuses", "coords_persisted", "web_cost_rub", "events"):
            assert again["scenarios"][sid][key] == sc[key], (sid, key)


# ---------- WEBFIX: порядок ответов параллельных поисков ----------

def test_declared_order_follows_step_entries_not_arrival():
    """Параллельные поиски map-locations приходят в транспорт в случайном порядке — отчёт канонизирует его по
    записям шага; число и состав ответов не меняются (неиспользованная запись остаётся провалом)."""
    entries = [{"for": "map", "name": "Музей чак-чака", "fixture": "map_chak_chak_verified.json"},
               {"for": "map", "name": "Музей Тукая", "fixture": "map_tukay_verified.json"}]
    arrived = [{"kind": "map", "fixture": "map_tukay_verified.json"},
               {"kind": "map", "fixture": "map_chak_chak_verified.json"}]
    assert [w["fixture"] for w in I.declared_order(arrived, entries)] == [
        "map_chak_chak_verified.json", "map_tukay_verified.json"]
    assert I.declared_order(list(reversed(arrived)), entries) == I.declared_order(arrived, entries)
    # не из записей шага — в конце, по имени; ничего не теряется
    odd = [{"fixture": "z.json"}, {"fixture": "y.json"}, *arrived]
    assert [w["fixture"] for w in I.declared_order(odd, entries)] == [
        "map_chak_chak_verified.json", "map_tukay_verified.json", "y.json", "z.json"]
    assert I.declared_order([], entries) == []


@pytest.mark.postgres
@pytest.mark.skipif(_pg_url() is None, reason="нужен Postgres: DATABASE_URL или POSTGRES_HOST")
def test_web_suite_runs_are_isolated_within_one_process(tmp_path):
    """Два прогона набора web подряд в одном процессе: те же метрики, 12 платных запросов, те же фикстуры
    по сценариям; web.map_budget (два параллельных поиска) — стабильный порядок фикстур в серии прогонов."""
    url = _pg_url()
    reports = []
    for tag in ("x", "y"):
        results, rows_after, catalog, report = _run_web(url, tmp_path / f"{tag}-{uuid.uuid4().hex[:6]}", _scenarios())
        assert [(r["id"], r["failed"]) for r in results if not r["pass"]] == []
        assert report["metrics"]["web_requests_total"] == 12
        assert rows_after == dict.fromkeys(I.CLEAN_TABLES, 0) and catalog == "absent"
        reports.append(report)
    first, second = reports
    assert first["metric_values"] == second["metric_values"]
    assert {sid: sc["web_fixtures"] for sid, sc in first["scenarios"].items()} == \
           {sid: sc["web_fixtures"] for sid, sc in second["scenarios"].items()}
    budget = _scenario("web.map_budget")
    for i in range(5):
        results, *_ = _run_web(url, tmp_path / f"budget{i}-{uuid.uuid4().hex[:6]}", [budget])
        (r,) = results
        assert r["pass"], r["failed"]
        assert r["web_fixtures"] == ["map_chak_chak_verified.json", "map_tukay_verified.json"]
