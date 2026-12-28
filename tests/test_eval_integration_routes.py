"""Интеграционный eval детерминированных путей маршрута (набор routes, app/eval/integration.py).

Без БД: набор и новые поля схемы (sources, expect.route_source/no_llm/events/protected_preserved/touched_days),
проверки пути маршрута, снимков и событий, фикстуры каталога/OSM/Википедии и FixtureNetwork, регрессия V5 на
фикстуре Владимира, метрики путей и раздел отчёта, CLI с несколькими наборами, восстановление ленивых импортов
после подмены LLM. С маркером `postgres`: набор routes дважды на настоящем Postgres — pass rate 1.0, 0 вызовов
LLM, одинаковые метрики и маршруты, каталог attractions удалён; негативный контроль проваливается.
"""
import asyncio
import copy
import os
import sys
import types
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_integration  # noqa: E402

from app.eval import integration as I  # noqa: E402
from app.eval import metrics as M  # noqa: E402
from app.eval.fixtures import Fixtures  # noqa: E402
from app.eval.renderers import render  # noqa: E402


def _scenarios():
    return I.load_scenarios("routes")


def _scenario(sid):
    return copy.deepcopy(next(s for s in _scenarios() if s["id"] == sid))


def _expects(s):
    return [step.get("expect") or {} for step in s["steps"]]


# ---------- набор и схема ----------

def test_routes_suite_is_valid_and_covers_every_route_source():
    scenarios = _scenarios()
    # 10–12 сценариев P2 + регрессии из инцидентов (P5: regression=R<n>, кроме R1 — он сценарий P2)
    assert 10 <= len([s for s in scenarios if s.get("regression") in (None, "R1")]) <= 13
    assert len({s["id"] for s in scenarios}) == len(scenarios)
    for s in scenarios:
        assert I.validate_scenario(s) == [], s["id"]
        assert "sources" in s, s["id"]   # каталог и источники мест сценария — явно
    expected = {e["route_source"] for s in scenarios for e in _expects(s) if "route_source" in e}
    # initial/rebuild → hybrid_agent; route_edit — правка; template_manual — ручной шаблон;
    # llm — run_agent-fallback, когда поездка есть, но в ней только note/transport/stay
    assert expected == {"hybrid_agent", "route_edit", "template_manual", "llm"}
    assert "llm" in I.ROUTE_SOURCES and "llm" not in I.DETERMINISTIC_SOURCES
    assert "hybrid_agent" in I.ROUTE_SOURCES and "hybrid_agent" in I.DETERMINISTIC_SOURCES
    intents = {ev["method"] for s in scenarios for e in _expects(s) for ev in e.get("events") or []
               if isinstance(ev, dict) and ev["event"] == "route_intent"}
    assert intents == set(I.ROUTE_INTENT_METHODS)


def test_suites_skip_fixture_directory():
    assert "routes" in I.suites() and "chat" in I.suites()
    assert "fixtures" not in I.suites()


def test_deterministic_steps_are_marked_no_llm_and_llm_fallback_is_not():
    for s in _scenarios():
        for e in _expects(s):
            if e.get("route_source") in I.DETERMINISTIC_SOURCES:
                assert e.get("no_llm") is True, s["id"]
            if e.get("route_source") == "llm":
                assert "no_llm" not in e, s["id"]


def test_empty_catalog_scenario_is_502_without_llm():
    s = _scenario("routes.empty_catalog_502")
    assert s["sources"] == {"catalog": False}
    step = s["steps"][0]
    assert step["expect"]["status"] == 502
    assert "route_source" not in step["expect"] and not step.get("llm")
    assert [h["label"] for h in step["hybrid"]] == ["concept"]
    assert s["expect_events"] == {"trip_created": 0, "trip_planned": 0}


def test_llm_fallback_scenario_uses_agent_turn_on_note_only_trip():
    s = _scenario("routes.llm_fallback_note_trip")
    assert s["steps"][0]["request"]["method"] == "POST" and s["steps"][0]["request"]["path"] == "/trips"
    assert s["steps"][1]["request"]["json"]["kind"] == "note"
    assert [e["label"] for e in s["steps"][2]["llm"]] == ["agent_turn"]
    assert s["steps"][2]["expect"]["route_source"] == "llm"
    assert "no_llm" not in s["steps"][2]["expect"]
    assert s["expect_checks"] == ["V1", "V2", "V3", "V4", "V5", "V6"]
    assert s["expect_planned"][0]["route_source"] == "llm"


@pytest.mark.parametrize("mutate, needle", [
    (lambda s: s["steps"][0]["expect"].update(route_source="magic"), "expect.route_source"),
    (lambda s: s["steps"][0]["expect"].update(no_llm=False), "expect.no_llm"),
    (lambda s: s["steps"][0]["expect"].update(protected_preserved="yes"), "expect.protected_preserved"),
    (lambda s: s["steps"][0]["expect"].update(touched_days=[2]), "touched_days"),
    (lambda s: s["steps"][0]["expect"].update(events=[{"method": "rules"}]), "expect.events"),
    (lambda s: s.update(sources=[]), "sources:"),
    (lambda s: s.update(sources={"catalog": "yes"}), "sources.catalog"),
    (lambda s: s.update(sources={"osm": "Калуга"}), "sources.osm"),
    (lambda s: s.update(sources={"gis": []}), "неизвестное поле 'gis'"),
])
def test_validate_route_fields(mutate, needle):
    s = _scenario("routes.template_kazan")
    mutate(s)
    errors = I.validate_scenario(s)
    assert any(needle in e for e in errors), errors


# ---------- проверки пути маршрута ----------

def test_step_route_source_prefers_trip_planned_then_request_completed():
    planned = {"event": "trip_planned", "route_source": "osm"}
    done = {"event": "request_completed", "route_source": "route_edit"}
    assert I.step_route_source([done, planned]) == "osm"
    assert I.step_route_source([done]) == "route_edit"
    assert I.step_route_source([{"event": "request_completed", "route_source": None}]) is None
    assert I.step_route_source([]) is None


def test_check_route_source_no_llm_and_events():
    events = [{"event": "route_intent", "method": "rules"},
              {"event": "trip_planned", "route_source": "template"}]
    ok = {"route_source": "template", "no_llm": True, "events": ["trip_planned", {"event": "route_intent",
                                                                                  "method": "rules"}]}
    assert I.check_route(ok, events, ["chat_intent", "route_description"]) == []
    fails = I.check_route({"route_source": "osm", "no_llm": True,
                           "events": [{"event": "route_intent", "method": "rules_osm"}, "route_template_selected"]},
                          events, ["route_intent", "agent_turn", "route_description"])
    text = " | ".join(fails)
    assert "route_source='template', ожидали 'osm'" in text
    assert "no_llm: маршрут строила LLM (agent_turn, route_intent)" in text
    assert "нет события route_intent с {'method': 'rules_osm'} (были: [{'method': 'rules'}])" in text
    assert "нет события route_template_selected" in text


def test_aux_llm_operations_do_not_build_the_route():
    assert I.AUX_LLM_OPERATIONS == {"chat_intent", "route_description", "regional_hubs", "route_edit_intent",
                                    "multicity_intent", "dialogue_actions"}
    assert not {"agent_turn", "agent_force_plan", "route_intent"} & I.AUX_LLM_OPERATIONS


def _row(i, day, pos, title, **kw):
    return {"id": i, "day": day, "position": pos, "title": title, "start_time": "10:00", "locked": False,
            "manual": False, **kw}


def test_check_preserved_untouched_days_and_locked_items():
    before = [_row(1, 1, 0, "A"), _row(2, 1, 1, "B", locked=True), _row(3, 2, 0, "C")]
    assert I.check_preserved(before, copy.deepcopy(before)) == []
    edited = [before[0], before[1], _row(3, 2, 1, "C"), _row(9, 2, 0, "D")]
    assert I.check_preserved(before, edited, touched_days=[2]) == []
    fails = I.check_preserved(before, edited)
    assert fails == ["день 2 изменился: ['C'] → ['D', 'C']"]
    moved_locked = [before[0], _row(2, 2, 1, "B", locked=True), before[2]]
    text = " | ".join(I.check_preserved(before, moved_locked, touched_days=[1, 2]))
    assert "закреплённое/ручное место #2 «B» изменилось" in text


def test_check_trip_numbered_and_unique_titles():
    trip = {"items": [{"id": 1, "day": 1, "position": 0, "title": "A", "kind": "place"},
                      {"id": 2, "day": 1, "position": 2, "title": "B", "kind": "place"},
                      {"id": 3, "day": 2, "position": 0, "title": "a", "kind": "place"},
                      {"id": 4, "day": 2, "position": 1, "title": "Обед", "kind": "note"}]}
    fails = I.check_trip(trip, {"numbered": True, "unique_titles": True})
    assert fails == ["trip: день 1 — позиции [0, 2], ожидали 0…1", "trip: места повторяются между днями: ['a']"]
    trip["items"][1]["position"] = 1
    trip["items"][2]["title"] = "C"
    assert I.check_trip(trip, {"numbered": True, "unique_titles": True}) == []


def test_route_summary_deterministic_and_llm_fallback():
    template = {"route_source": "template", "expected": "template", "route_ok": True,
                "llm_operations": ["route_description"], "intents": ["rules"], "trip_days": {"1": ["A"]}}
    edit = {"route_source": "route_edit", "expected": "route_edit", "route_ok": True,
            "llm_operations": ["route_edit_intent"], "intents": [], "trip_days": {"1": ["A", "B"]}}
    s = I.route_summary([template, {"route_source": None, "llm_operations": []}, edit])
    assert (s["route_source"], s["deterministic"]) == ("route_edit", True)
    assert s["route_sources"] == ["template", "route_edit"]
    assert (s["route_checks"], s["route_ok"], s["route_intents"]) == (2, 2, ["rules"])
    assert s["trip_days"] == {"1": ["A", "B"]}
    fallback = I.route_summary([{"route_source": "llm", "expected": "llm", "route_ok": True,
                                 "llm_operations": ["agent_turn"], "intents": [], "trip_days": None}])
    assert (fallback["deterministic"], fallback["route_llm"]) == (False, ["agent_turn"])
    assert I.route_summary([])["deterministic"] is None


# ---------- фикстуры и сеть ----------

def test_fixture_catalog_rows_match_the_attractions_schema():
    rows = Fixtures().attractions()
    assert 30 <= len(rows) <= 60
    assert len({r["id"] for r in rows}) == len(rows)
    assert {r["location"] for r in rows} == {"Казань", "Елабуга", "Санкт-Петербург", "Выборг"}  # Выборг — R7
    assert {r["country"] for r in rows} == {"Россия"}
    # схема продовой public.attractions (location/country/photo_path), а не старая city/source_url
    columns = {"id", "location", "country", "rank", "name", "category", "description", "latitude", "longitude",
               "photo_path"}
    for r in rows:
        assert set(r) == columns
        assert -90 <= r["latitude"] <= 90 and -180 <= r["longitude"] <= 180 and r["rank"] >= 1
    assert next(r for r in rows if r["name"] == "Казанский кремль")["id"] == "kazan_001"


def test_fixture_sources_are_gated_by_scenario():
    fx = Fixtures()
    assert fx.osm_places("Калуга") == [] and fx.wiki_places("Псков") == []
    fx.use_sources({"osm": ["Калуга"], "wikipedia": ["Псков"]})
    assert fx.osm_places("калуга") and fx.wiki_places("Псков") and fx.wiki_places("Псков", "en") == []
    assert fx.osm_places("Тверь") == [] and fx.wiki_places("Тверь") == []
    assert fx.geocode("Калуга")[0]["addresstype"] == "city" and fx.geocode("Кострома") == []
    assert fx.city_at(54.51, 36.26) == "Калуга" and fx.city_at(0, 0) is None
    assert fx.city_in_box(55.70, 49.00, 55.90, 49.20) == "Казань"


def test_fixture_network_serves_places_apis_and_blocks_the_rest():
    from app.config import get_settings
    settings = get_settings()
    fx = Fixtures()
    fx.use_sources({"osm": ["Калуга"], "wikipedia": ["Псков"]})
    guard = I.FixtureNetwork(fx)

    async def go():
        async with httpx.AsyncClient() as client:
            geo = (await client.get(settings.osm_nominatim_url, params={"q": "Калуга", "format": "jsonv2"})).json()
            over = (await client.post(settings.osm_overpass_url,
                                      data={"data": "[out:json];nwr(54.42,36.11,54.60,36.41);out;"})).json()
            wiki = (await client.get("https://ru.wikipedia.org/w/api.php",
                                     params={"ggscoord": "57.8136|28.3496"})).json()
            popular = (await client.get("https://ru.wikipedia.org/w/api.php",
                                        params={"gsrsearch": "nearcoord:10km,57.8136,28.3496"})).json()
            with pytest.raises(httpx.ConnectError):
                await client.get("https://api.tutu.ru/x")
            return geo, over, wiki, popular

    with guard.active():
        geo, over, wiki, popular = asyncio.run(go())
    assert geo[0]["name"] == "Калуга"
    assert len(over["elements"]) == len(fx.osm_places("Калуга")) > 0
    assert wiki == popular and len(wiki["query"]["pages"]) == len(fx.wiki_places("Псков"))
    assert guard.served == ["nominatim", "overpass", "wikipedia", "wikipedia"]
    assert guard.attempts == ["api.tutu.ru"]


def test_v5_fixture_really_has_cross_day_duplicates_before_dedupe():
    """Регрессия V5 не пустая: без dedupe_plan_days план из фикстуры Владимира повторяет места между днями."""
    from app.agent import TripPlan
    from app.destination_bounds import city_bounds
    from app.eval.validators import _v5
    from app.osm_routes import normalize_places
    from app.route_dedupe import dedupe_plan_days
    from app.route_template_data import assemble_data
    from app.wiki_routes import merge_places, normalize_wiki
    fx = Fixtures()
    fx.use_sources({"osm": ["Владимир"], "wikipedia": ["Владимир"]})
    box, center = city_bounds(fx.geocode("Владимир"))
    osm = normalize_places(fx.osm_places("Владимир"), center, box)
    assert len(osm) < len(fx.osm_places("Владимир"))   # узел/контур и регистр/«ё» склеены
    pages = fx.wiki_places("Владимир")
    rows = merge_places(osm, merge_places(normalize_wiki(pages, "ru", center, box, True),
                                          normalize_wiki(pages, "ru", center, box, False)))
    plan = TripPlan.model_validate(assemble_data(rows, 2, (), "Владимир"))
    assert _v5(plan.days).passed is False
    assert _v5(dedupe_plan_days(plan, [{**r, "catalog_id": r.get("id")} for r in rows]).days).passed is True


def test_patched_llm_restores_modules_imported_during_patch():
    import app.llm
    original = app.llm.complete_json
    with I.patched_llm(I.CannedLLM()):
        lazy = types.ModuleType("app._lazy_eval_probe")
        lazy.complete_json = app.llm.complete_json   # как `from app.llm import complete_json` внутри функции
        sys.modules["app._lazy_eval_probe"] = lazy
    try:
        assert lazy.complete_json is original
    finally:
        sys.modules.pop("app._lazy_eval_probe", None)


# ---------- метрики и отчёт ----------

def _result(sid, source, *, det=True, ok=True, cost=0.0, intents=()):
    return {"id": sid, "operation": "integration", "repeat": 0, "pass": ok, "failed": [] if ok else ["x"],
            "outcome": "ok", "calls": 0, "cost_rub": cost, "judge_requested": False, "judge": None, "steps": 1,
            "db_items": 4, "db": {}, "llm_canned": 1, "network_blocked": 0, "network_served": {"nominatim": 1},
            "events": {}, "route_source": source, "route_sources": [source] if source else [],
            "route_expected": [source] if source else [], "route_checks": 1 if source else 0,
            "route_ok": 1 if source and ok else 0, "route_llm": [] if det else ["agent_turn"],
            "llm_operations": [], "route_intents": list(intents), "deterministic": det if source else None,
            "trip_days": None, "description": None, "regression": None}


def _planned(items, days, v5=True):
    return {"event": "trip_planned", "items": items, "days": days, "checks": {"V5": v5}}


def test_route_metrics():
    results = [_result("a", "template", intents=["rules"]), _result("b", "osm", ok=False),
               _result("c", "llm", det=False, cost=0.5), _result("d", None)]
    events = [_planned(6, 2), _planned(8, 2, v5=False), _planned(9, 3)]
    report = I.build_report(results, events, run_id="t", suite="routes", db_url="postgresql+asyncpg://u:p@h:1/d",
                            alembic_head="x")
    m = report["metrics"]
    assert m["route_source_share"] == {"llm": 0.3333, "osm": 0.3333, "template": 0.3333}
    assert m["route_source_pass_rate"] == round(2 / 3, 4)
    assert m["deterministic_route_share"] == round(2 / 3, 4)
    assert m["route_cost_rub"] == 0.0   # стоимость llm-сценария в детерминированную не входит
    assert m["items_per_day_p50"] == 3.0 and m["v5_pass_rate"] == round(2 / 3, 4)
    assert m["network_fixture_served"] == 4
    routes = report["routes"]
    assert routes["share"]["osm"] == {"scenarios": 1, "share": 0.3333}
    assert routes["intents"] == {"rules": 1}
    assert "route_edit" in routes["missing"] and "route_intent=rules_osm" in routes["missing"]
    assert any("не встретились пути маршрута" in w for w in report["warnings"])
    md = render("md", report)
    assert "## Пути маршрута" in md and "### Доля путей" in md and "**Не встретились пути маршрута:**" in md
    assert "| `osm` | 1 | 0.333 |" in md and "llm 0.333; osm 0.333; template 0.333" in md
    html = render("html", report)
    assert "Пути маршрута" in html


def test_report_without_route_expectations_has_no_routes_block():
    results = [_result("a", "llm", det=False)]
    results[0]["route_checks"] = 0
    report = I.build_report(results, [], run_id="t", suite="chat", db_url="postgresql+asyncpg://u:p@h:1/d",
                            alembic_head="x")
    assert "routes" not in report
    assert not any("пути маршрута" in w for w in report["warnings"])
    assert "## Пути маршрута" not in render("md", report)


def test_route_metrics_are_integration_only():
    ids = {"route_source_share", "route_source_pass_rate", "deterministic_route_share", "route_cost_rub",
           "items_per_day_p50", "v5_pass_rate", "network_fixture_served"}
    assert ids <= {m.id for m in M.registry(group="integration")}
    assert not ids & {m.id for m in M.registry()}   # golden (eval_run/2) не меняется


# ---------- CLI ----------

def test_cli_dry_run_several_suites(capsys):
    assert eval_integration.main(["--suite", "chat,routes", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "chat.discovery_to_plan_kazan" in out and "routes.template_kazan" in out


@pytest.mark.parametrize("value", ["nope", "chat,chat", "chat,fixtures", ""])
def test_cli_rejects_unknown_or_repeated_suites(value, capsys):
    with pytest.raises(SystemExit) as exc:
        eval_integration.main(["--suite", value, "--dry-run"])
    assert exc.value.code == 2


def test_suite_env_enables_places_only_for_routes():
    assert {k: I.SUITE_ENV["routes"][k] for k in ("PLACES_ENABLED", "OSM_ROUTES_ENABLED")} == {
        "PLACES_ENABLED": "true", "OSM_ROUTES_ENABLED": "true"}
    # hybrid planner требует непустой (фиктивный) ключ во всех наборах, где возможен планировщик
    for suite in ("chat", "routes", "web", "bookings"):
        assert I.SUITE_ENV[suite]["POLZA_API_KEY"].startswith("eval-fixture"), suite
    assert I.RUN_ENV["PLACES_ENABLED"] == "false"   # набор chat (P1) — без слоя мест


# ---------- Postgres ----------

def _pg_url():
    return I.resolve_db_url(None, os.environ) if os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_HOST") \
        else None


def _run_routes(url, run_dir, scenarios):
    async def execute():
        db = I.Database(url)
        try:
            await db.ping()
            assert await db.foreign_users() == 0, "БД не тестовая"
            results = await I.IntegrationRunner(db, run_dir).run(scenarios)
            return results, await db.table_rows(), await db.catalog_state()
        finally:
            await db.dispose()

    with I.run_environment(url, run_dir, "routes"):
        head = I.migrate()
        results, rows_after, catalog = asyncio.run(execute())
        report = I.build_report([r for r in results if not r["id"].startswith("routes.negative")],
                                I.read_events(run_dir), run_id="pytest", suite="routes", db_url=url,
                                alembic_head=head)
    return results, rows_after, catalog, report


@pytest.mark.postgres
@pytest.mark.skipif(_pg_url() is None, reason="нужен Postgres: DATABASE_URL или POSTGRES_HOST")
def test_routes_suite_on_postgres_is_green_deterministic_and_cleans_up(tmp_path):
    url = _pg_url()
    broken = _scenario("routes.route_edit_add")
    broken["id"] = "routes.negative_control"
    broken["steps"][1]["expect"]["touched_days"] = [1]                  # день 2 менялся — снимок должен поймать
    broken["steps"][1]["expect"]["route_source"] = "template"           # а путь — route_edit
    broken["steps"][0]["expect"]["events"] = [{"event": "route_template_selected", "route_source": "osm"}]
    first = _run_routes(url, tmp_path / f"a-{uuid.uuid4().hex[:6]}", _scenarios())
    second = _run_routes(url, tmp_path / f"b-{uuid.uuid4().hex[:6]}", _scenarios())
    negative, *_ = _run_routes(url, tmp_path / f"c-{uuid.uuid4().hex[:6]}", [broken])
    results, rows_after, catalog, report = first
    # R13 проверяет повторное сохранение реальной точки того же дня.
    assert [r["id"] for r in results if not r["pass"]] == []
    assert {r["id"] for r in results if r.get("known_failure")} == set()
    assert next(r for r in results if r["id"] == "routes.isolated_place_vyborg")["pass"]
    assert [r["id"] for r in second[0] if not r["pass"]] == []
    assert I.passed(results)
    assert not negative[0]["pass"]
    reasons = " | ".join(negative[0]["failed"])
    for needle in ("день 2 изменился", "route_source='route_edit', ожидали 'template'",
                   "нет события route_template_selected с {'route_source': 'osm'}"):
        assert needle in reasons, reasons
    m = report["metrics"]
    assert m["integration_pass_rate"] == 1.0 and m["integration_scenarios"] == len(_scenarios())
    assert (m["llm_calls_real"], m["integration_cost_rub"], m["route_cost_rub"], m["network_blocked"]) == (0, 0, 0, 0)
    assert m["route_source_pass_rate"] == 1.0 and m["v5_pass_rate"] == 1.0
    # после merge initial/rebuild собирает hybrid planner; старые стратегии через /chat недостижимы
    assert set(m["route_source_share"]) == {"hybrid_agent", "route_edit", "template_manual", "llm"}
    llm_sc = report["scenarios"]["routes.llm_fallback_note_trip"]
    assert llm_sc["route_source"] == "llm" and llm_sc["route_llm"] == ["agent_turn"]
    assert llm_sc["deterministic"] is False
    assert report["routes"]["missing"] == []   # ROUTE_SOURCES = только достижимые через /chat пути
    assert not any("known_failure" in w and "R13" in w for w in report["warnings"]), report["warnings"]
    assert rows_after == dict.fromkeys(I.CLEAN_TABLES, 0) and catalog == "absent"
    # детерминизм: второй прогон — те же метрики, пути и маршруты по дням
    *_, again = second
    assert again["metric_values"] == report["metric_values"]
    for sid, sc in report["scenarios"].items():
        for key in ("route_sources", "trip_days", "llm_operations", "network_served", "db_items"):
            assert again["scenarios"][sid][key] == sc[key], (sid, key)
    assert second[2] == "absent"
