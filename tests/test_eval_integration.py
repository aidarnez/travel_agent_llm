"""Интеграционный eval /chat (app/eval/integration.py, scripts/eval_integration.py).

Без БД: схема и набор сценариев, шаблоны, проверки expect, заглушка LLM и её подмена, сетевой guard,
порядок очистки таблиц, URL БД, метрики группы integration и рендер отчёта, коды выхода CLI.
С маркером `postgres` (pytest -m postgres): весь набор chat на настоящем Postgres — пропускается,
если не заданы DATABASE_URL или POSTGRES_HOST.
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
import eval_integration  # noqa: E402

from app.eval import integration as I  # noqa: E402
from app.eval import metrics as M  # noqa: E402
from app.eval.renderers import render  # noqa: E402


def _scenarios():
    return I.load_scenarios("chat")


def _scenario(sid):
    return copy.deepcopy(next(s for s in _scenarios() if s["id"] == sid))


# ---------- сценарии ----------

def test_chat_suite_is_valid_and_complete():
    scenarios = _scenarios()
    # 8–10 сценариев P1 + регрессии из инцидентов (P5: regression=R<n>)
    assert 8 <= len([s for s in scenarios if not s.get("regression")]) <= 10
    assert len({s["id"] for s in scenarios}) == len(scenarios)
    for s in scenarios:
        assert I.validate_scenario(s) == [], s["id"]
    assert "chat" in I.suites()


@pytest.mark.parametrize("mutate, needle", [
    (lambda s: s.update(version=2), "version"),
    (lambda s: s.update(steps=[]), "steps"),
    (lambda s: s["steps"][0]["expect"].update(bogus=1), "bogus"),
    (lambda s: s["steps"][0]["expect"].update(trip={"colour": "red"}), "expect.trip"),
    (lambda s: s["steps"][0]["expect"].update(db={"users": 1}), "expect.db"),
    (lambda s: s["steps"][0]["llm"][0].update(raw="x"), "ровно одно"),
    (lambda s: s["steps"][0]["llm"][0].pop("label"), "label или operation"),
    (lambda s: s["steps"][0]["request"].update(method="TRACE"), "request"),
    (lambda s: s.update(expect_checks=["X1"]), "expect_checks"),
    (lambda s: s.update(expect_events=[1]), "expect_events"),
    (lambda s: s.update(extra=True), "неизвестные поля"),
])
def test_validate_scenario_reports_errors(mutate, needle):
    s = _scenario("chat.discovery_to_plan_kazan")
    mutate(s)
    errors = I.validate_scenario(s)
    assert any(needle in e for e in errors), errors


def test_render_template_and_lookup():
    assert I.render_template({"id": "{trip_id}", "p": "/trips/{trip_id}/undo", "n": [None, 1]}, {"trip_id": 5}) == \
        {"id": 5, "p": "/trips/5/undo", "n": [None, 1]}
    with pytest.raises(I.ScenarioError):
        I.render_template("/trips/{nope}", {})
    body = {"trip": {"items": [{"lat": None}, {"lat": 1.5}]}}
    assert I.lookup(body, "trip.items.1.lat") == 1.5
    assert I.lookup(body, "trip.items.0.lat") is None
    with pytest.raises(KeyError):
        I.lookup(body, "trip.items.5.lat")


# ---------- проверки ----------

TRIP = {"id": 1, "status": "planned", "destination": "Казань", "title": "К",
        "items": [{"day": 2, "position": 0, "id": 3, "title": "c", "lat": 1, "lon": 1},
                  {"day": 1, "position": 1, "id": 2, "title": "b", "lat": None, "lon": None},
                  {"day": 1, "position": 0, "id": 1, "title": "a", "lat": 1, "lon": 1}]}


def test_check_response_trip_and_chat_shapes():
    chat = {"reply": "Готово?", "stage": "planned", "plan_ready": True, "trip": TRIP}
    ok = {"status": 200, "stage": "planned", "plan_ready": True, "reply_contains": "Готово",
          "trip": {"status": "planned", "items": 3, "days": [1, 2], "titles": ["a", "b", "c"], "geo_min": 0.6}}
    assert I.check_response(ok, 200, chat) == []
    # TripDetail (GET /trips/{id}) — сама поездка: те же проверки и сокращения items_days/titles
    assert I.check_response({"items_days": [1, 2], "titles": ["a", "b", "c"]}, 200, TRIP) == []
    fails = I.check_response({"trip": {"items_min": 4, "days": [1], "geo_min": 0.9}, "plan_ready": False}, 200, chat)
    assert len(fails) == 4, fails
    assert I.check_response({"status": 200}, 502, {"detail": "boom"}) == ["status=502, ожидали 200 (boom)"]
    assert I.check_response({"detail_contains": "boom"}, 502, {"detail": "boom!"}) == []


def test_check_response_lists_and_json_paths():
    rows = [{"role": "user"}, {"role": "assistant"}]
    assert I.check_response({"roles": ["user", "assistant"], "len": 2, "len_min": 1, "json": {"1.role": "assistant"}},
                            200, rows) == []
    fails = I.check_response({"roles": ["assistant"], "len_min": 3, "json": {"5.role": "x"}}, 200, rows)
    assert len(fails) == 3, fails
    assert I.check_response({"len": 0}, 200, {"not": "list"}) == ["ответ — не список"]


def test_check_db_events_flags_planned():
    assert I.check_db({"trips": 1, "trip_items_min": 4}, {"trips": 1, "trip_items": 6}) == []
    assert I.check_db({"trips": 2, "trip_items_min": 7}, {"trips": 1, "trip_items": 6}) == \
        ["db.trips=1, ожидали 2", "db.trip_items=6 < 7"]
    events = [{"event": "trip_created", "trip_id": 1},
              {"event": "trip_planned", "trip_id": 1, "first": True, "geo_coverage": 0.75,
               "checks": {"V1": True, "V6": False}}]
    assert I.check_events(["trip_created", "trip_planned"], events) == []
    assert I.check_events(["agent_postcheck"], events) == ["нет события agent_postcheck"]
    assert I.check_events({"trip_created": 1, "trip_planned": 0}, events) == ["событие trip_planned: 1, ожидали 0"]
    assert I.check_flags(["V1"], events) == []
    assert I.check_flags(["V6"], events) == ["trip_planned#1: V6=False"]
    assert I.check_flags(["V1"], events[:1]) == ["нет trip_planned для expect_checks"]
    assert I.check_planned([{"first": True, "geo_coverage_min": 0.7, "geo_coverage_max": 0.8}], events) == []
    assert I.check_planned([{"first": False}], events) == ["trip_planned#1.first=True, ожидали first=False"]
    assert I.check_planned([{}, {}], events) == ["trip_planned: 1 событий, ожидали 2"]


# ---------- заглушка LLM ----------

def test_canned_llm_matches_by_label_then_operation_in_order():
    from app.llm import LLMError
    fake = I.CannedLLM()
    fake.load([{"label": "agent_turn", "response": {"reply": "1"}},
               {"operation": "agent_turn", "response": {"reply": "2"}},
               {"label": "chat_intent", "raw": "```json\n{\"intent\": \"plan\"}\n```"},
               {"label": "route_intent", "error": "upstream timeout"},
               {"label": "agent_force_plan", "raw": "not json"},
               {"label": "never_called", "response": {}}])

    async def go():
        out = [await fake.complete_json([], label="agent_turn"), await fake.complete_json([], label="agent_turn"),
               await fake.complete_json([], label="chat_intent")]
        for label, text in (("route_intent", "upstream timeout"), ("agent_force_plan", "invalid JSON"),
                            ("chat_answer", "нет канонического ответа")):
            with pytest.raises(LLMError, match=text):
                await fake.complete_json([], label=label)
        return out

    assert asyncio.run(go()) == [{"reply": "1"}, {"reply": "2"}, {"intent": "plan"}]
    assert fake.leftovers() == ["never_called"]
    assert fake.unexpected == ["chat_answer"]
    assert fake.used == 5


def test_canned_post_chat():
    fake = I.CannedLLM()
    fake.load([{"label": "chat_web_search", "raw": "{\"reply\": \"ok\"}"}])
    payload = asyncio.run(fake.post_chat({}, label="chat_web_search", timeout=1))
    assert payload["choices"][0]["message"]["content"] == "{\"reply\": \"ok\"}"
    with pytest.raises(httpx.HTTPError):
        asyncio.run(fake.post_chat({}, label="chat_web_search", timeout=1))
    assert fake.unexpected == ["chat_web_search"]


def test_patched_llm_replaces_by_name_imports_and_restores():
    import app.agent
    import app.chat_consultation
    import app.llm
    import app.llm_transport
    original_cj, original_pc = app.llm.complete_json, app.llm_transport.post_chat
    fake = I.CannedLLM()
    with I.patched_llm(fake) as n:
        assert n >= 4
        assert app.agent.complete_json == fake.complete_json          # from app.llm import complete_json
        assert app.chat_consultation.post_chat == fake.post_chat      # from app.llm_transport import post_chat
        assert app.llm.complete_json == fake.complete_json
    assert app.agent.complete_json is original_cj and app.llm.complete_json is original_cj
    assert app.chat_consultation.post_chat is original_pc


def test_network_guard_blocks_real_transport_but_not_asgi():
    async def asgi(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def go(guard):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="http://test") as client:
            assert (await client.get("/")).text == "ok"
        async with httpx.AsyncClient() as client:
            with pytest.raises(httpx.ConnectError):
                await client.get("http://example.invalid/x")
        with pytest.raises(httpx.ConnectError):
            httpx.get("http://example.invalid/y")

    guard = I.NetworkGuard()
    with guard.active():
        asyncio.run(go(guard))
    assert guard.attempts == ["example.invalid", "example.invalid"]
    assert httpx.AsyncHTTPTransport.handle_async_request.__name__ == "handle_async_request"


# ---------- БД (без подключения) ----------

def test_clean_tables_children_before_parents():
    from app import models  # noqa: F401 — регистрирует таблицы
    from app.db import Base
    order = {t: i for i, t in enumerate(I.CLEAN_TABLES)}
    for name in I.CLEAN_TABLES:
        for fk in Base.metadata.tables[name].foreign_keys:
            parent = fk.column.table.name
            if parent in order and parent != name:
                assert order[name] < order[parent], f"{name} → {parent}"


class _Conn:
    def __init__(self, log):
        self.log = log

    async def execute(self, stmt, params=None):
        self.log.append(str(stmt))

    async def scalar(self, stmt, params=None):
        self.log.append(str(stmt))
        return 0


class _Ctx:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        return _Conn(self.log)

    async def __aexit__(self, *exc):
        return False


class _Engine:
    def __init__(self):
        self.log = []

    def begin(self):
        return _Ctx(self.log)

    def connect(self):
        return _Ctx(self.log)

    async def dispose(self):
        pass


def test_clean_deletes_only_touched_tables_without_drop():
    db = I.Database("postgresql+asyncpg://u:p@127.0.0.1:1/x")
    db.engine = _Engine()
    left = asyncio.run(db.clean())
    deletes = [s for s in db.engine.log if s.startswith("DELETE")]
    assert deletes == [f"DELETE FROM {t}" for t in I.CLEAN_TABLES]
    assert not any("DROP" in s or "TRUNCATE" in s for s in db.engine.log)
    assert left == dict.fromkeys(I.CLEAN_TABLES, 0)


def test_db_url_resolution():
    assert I.resolve_db_url(None, {}) is None
    assert I.resolve_db_url("postgres://u:p@h:1/d", {"DATABASE_URL": "postgresql://x@y/z"}) == \
        "postgresql+asyncpg://u:p@h:1/d"
    assert I.resolve_db_url(None, {"DATABASE_URL": "postgresql://a:b@c:2/e"}) == "postgresql+asyncpg://a:b@c:2/e"
    assert I.resolve_db_url(None, {"POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "55432",
                                   "POSTGRES_PASSWORD": "test"}) == \
        "postgresql+asyncpg://remanso:test@127.0.0.1:55432/remanso"
    with pytest.raises(I.ConfigError):
        I.normalize_db_url("sqlite:///x.db")
    assert "test" not in I.redact("postgresql+asyncpg://remanso:test@h:1/d")
    assert I.postgres_env("postgresql+asyncpg://u:p@h:7/d") == {
        "POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_HOST": "h", "POSTGRES_PORT": "7",
        "POSTGRES_DB": "d"}


# ---------- метрики и отчёт ----------

def _result(sid, ok, **kw):
    base = {"id": sid, "operation": "integration", "repeat": 0, "pass": ok, "failed": [] if ok else ["шаг 1: x"],
            "outcome": "ok", "calls": 0, "cost_rub": 0.0, "judge_requested": False, "judge": None, "steps": 2,
            "db_items": 4, "db": {"trips": 1}, "llm_canned": 3, "network_blocked": 0,
            "events": {"trip_created": 1}, "description": None, "regression": None}
    return {**base, **kw}


EVENTS = [{"event": "trip_created", "trip_id": 1}, {"event": "trip_created", "trip_id": 2},
          {"event": "trip_planned", "trip_id": 1, "first": True, "geo_coverage": 1.0},
          {"event": "trip_planned", "trip_id": 1, "first": False, "geo_coverage": 0.5},
          {"event": "trip_planned", "trip_id": 2, "first": False, "geo_coverage": None},
          {"event": "agent_postcheck"}, {"event": "request_completed"}]


def test_integration_metrics_are_a_separate_registry_group():
    golden = {m.id for m in M.registry()}
    integ = {m.id for m in M.registry(group="integration")}
    # общие — только метрики группы all (регрессии из инцидентов, P5)
    assert golden & integ == {m.id for m in M.METRICS if m.group == "all"}
    assert {"regressions_pass_rate", "regressions_count", "regressions_known"} <= golden & integ
    assert {"integration_pass_rate", "integration_scenarios", "db_items_persisted", "events_emitted_total",
            "geo_coverage_p50", "funnel_reach_rate"} <= integ
    # метрики сравнения A/B (P6) — своя группа comparison, ни в один отчёт прогона не входят
    comparison = {m.id for m in M.registry(group="comparison")}
    assert not comparison & (golden | integ)
    assert {m.id for m in M.METRICS} == golden | integ | comparison


def test_integration_metric_values():
    report = I.build_report([_result("a", True), _result("b", False, db_items=2)], EVENTS, run_id="r",
                            suite="chat", db_url="postgresql+asyncpg://u:secret@h:1/d", alembic_head="0015")
    m = report["metrics"]
    assert (m["integration_pass_rate"], m["integration_scenarios"], m["db_items_persisted"]) == (0.5, 2, 6)
    assert (m["events_emitted_total"], m["geo_coverage_p50"], m["funnel_reach_rate"]) == (6, 0.75, 0.5)
    assert (m["integration_cost_rub"], m["llm_calls_real"], m["llm_canned_used"], m["network_blocked"]) == (0, 0, 6, 0)
    assert report["schema"] == "eval_integration/1"
    assert "secret" not in json.dumps(report, ensure_ascii=False)
    assert report["events"]["trip_planned"] == 3
    assert report["warnings"] == ["не прошли 1 сценариев: b"]
    assert M.funnel_reach_rate([]) is None and M.median([]) is None


def test_integration_report_renders_md_html_json():
    report = I.build_report([_result("chat.a", True), _result("chat.b", False)], EVENTS, run_id="r1",
                            suite="chat", db_url="postgresql+asyncpg://u:p@h:1/d", alembic_head="0015")
    md, html, js = (render(fmt, report) for fmt in ("md", "html", "json"))
    assert md.startswith("# Интеграционный прогон r1")
    assert "> **Предупреждения:** не прошли 1 сценариев: chat.b" in md
    assert "| `chat.b` | **FAIL** | 2 | 4 | шаг 1: x |" in md
    assert "| `trip_planned` | 3 | продукт |" in md
    for m in M.registry(group="integration"):
        assert m.title in md and m.title in html
    assert "| доход до маршрута (P1) | 0.500 |" in md
    assert "**comparison**" not in md and "G1 pass rate" not in md
    assert "<title>Интеграционный прогон r1</title>" in html and "eval_integration · eval_integration/1" in html
    assert json.loads(js)["metric_values"]["integration_pass_rate"]["value"] == 0.5


# ---------- CLI без БД ----------

def test_cli_dry_run_needs_no_db(capsys):
    assert eval_integration.main(["--suite", "chat", "--dry-run"]) == 0
    out = capsys.readouterr()
    assert "chat.discovery_to_plan_kazan: шагов 4" in out.out


def test_cli_without_db_is_config_error(monkeypatch, capsys):
    for key in ("DATABASE_URL", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER"):
        monkeypatch.delenv(key, raising=False)
    assert eval_integration.main(["--suite", "chat"]) == 2
    assert "БД не задана" in capsys.readouterr().err


def test_cli_unreachable_db_is_config_error(tmp_path, capsys):
    code = eval_integration.main(["--suite", "chat", "--out-dir", str(tmp_path),
                                  "--db-url", "postgresql://u:p@127.0.0.1:1/none"])
    err = capsys.readouterr().err
    assert code == 2
    assert "БД недоступна" in err and "Traceback" not in err and ":p@" not in err


def test_cli_only_without_match_is_config_error(capsys):
    assert eval_integration.main(["--suite", "chat", "--dry-run", "--only", "no-such-scenario"]) == 2


# ---------- Postgres ----------

def _pg_url():
    return I.resolve_db_url(None, os.environ) if os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_HOST") \
        else None


@pytest.mark.postgres
@pytest.mark.skipif(_pg_url() is None, reason="нужен Postgres: DATABASE_URL или POSTGRES_HOST")
def test_chat_suite_on_postgres(tmp_path):
    """Весь набор chat: pass rate 1.0, 0 вызовов LLM и сети, таблицы пусты после прогона; плюс негативный
    контроль — испорченный сценарий проваливается с понятными причинами (harness не «зелёный всегда»)."""
    url = _pg_url()
    broken = _scenario("chat.geo_coverage_partial")
    broken["id"] = "chat.negative_control"
    broken["expect_planned"] = [{"geo_coverage": 0.5}]
    broken["steps"][0]["expect"]["db"] = {"trip_items": 7}
    broken["steps"][0]["llm"].append({"label": "chat_intent", "response": {"intent": "plan"}})
    broken["steps"][0]["llm"] = [e for e in broken["steps"][0]["llm"] if e["label"] != "route_intent"]
    run_dir = tmp_path / f"run-{uuid.uuid4().hex[:6]}"

    async def execute():
        db = I.Database(url)
        try:
            await db.ping()
            assert await db.foreign_users() == 0, "БД не тестовая"
            results = await I.IntegrationRunner(db, run_dir).run([*_scenarios(), broken])
            return results, await db.table_rows()
        finally:
            await db.dispose()

    with I.run_environment(url, run_dir, "chat"):
        head = I.migrate()
        results, rows_after = asyncio.run(execute())
        report = I.build_report(results[:-1], I.read_events(run_dir), run_id="pytest", suite="chat", db_url=url,
                                alembic_head=head)
    failed = {r["id"]: r["failed"] for r in results if not r["pass"] and not r.get("known_failure")}
    assert list(failed) == ["chat.negative_control"], failed
    # регрессии R6/R8/R9 исправлены в P7: known_failure сняты, все сценарии chat проходят
    assert not any(r.get("known_failure") for r in results)
    assert all(r["pass"] for r in results[:-1]), [r["id"] for r in results[:-1] if not r["pass"]]
    for sid in ("chat.empty_trip_keeps_route", "chat.plan_without_dates_keeps_dates", "chat.patch_dates_updates_brief"):
        assert any(r["id"] == sid for r in results[:-1]), sid
    reasons = " | ".join(failed["chat.negative_control"])
    for needle in ("db.trip_items=12, ожидали 7", "неиспользованный ответ LLM: chat_intent",
                   "geo_coverage=1.0, ожидали geo_coverage=0.5"):
        assert needle in reasons, reasons
    m = report["metrics"]
    assert m["integration_pass_rate"] == 1.0 and m["integration_scenarios"] == len(_scenarios())
    assert (m["llm_calls_real"], m["integration_cost_rub"], m["network_blocked"]) == (0, 0, 0)
    assert m["db_items_persisted"] > 0 and m["events_emitted_total"] > 0
    assert 0 < m["geo_coverage_p50"] <= 1 and 0 < m["funnel_reach_rate"] <= 1
    assert rows_after == dict.fromkeys(I.CLEAN_TABLES, 0)
