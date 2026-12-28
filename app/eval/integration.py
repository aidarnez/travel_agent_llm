"""Интеграционный eval `/chat` на Postgres: HTTP-сценарии против настоящего FastAPI-приложения.

Golden-набор (`eval_run`) проверяет ответы модели; этот прогон — путь сохранения:
`/chat` → БД → события → история → undo. LLM подменён каноническими ответами из сценария, сеть закрыта.

Части модуля:

- **сценарии** (`eval/integration/<suite>/*.json`, схема — docs/eval.md): `load_scenarios`, `validate_scenario`;
- **заглушка LLM** `CannedLLM`: подменяет `app.llm.complete_json` и `app.llm_transport.post_chat` во всех
  модулях `app.*` (`patched_llm`); ответы выдаются по `label` (или `operation`) в порядке шага;
  вызов без ответа и неизрасходованный ответ — провал сценария;
- **гибридный планировщик**: `app.orchestrator.plan` для initial/rebuild/parameter_update идёт в
  `app.hybrid.chat_plan.build` → `app.hybrid.provider.Client.request` (свой httpx POST на polza.ai).
  Его ответы — `steps[].hybrid` (`Fixtures.hybrid_answer`): по label (`concept`, `days_N`, `repair`,
  `enrich`, `review`, `web`) и `contains` (контекст). Отвечает тот же транспорт httpx (`FixtureNetwork`),
  поэтому `provider` разбирает ответ, считает usage и пишет `stats` как в проде; Photon и OSRM гибрида
  отвечают пустой выдачей и матрицей расстояний по координатам — сеть остаётся закрытой;
- **сетевой guard** `NetworkGuard`: любой httpx-запрос в сеть (не ASGI) падает и считается;
  `FixtureNetwork` (набор routes) отвечает на Nominatim/Overpass/Википедию из `app.eval.fixtures.Fixtures`;
- **пути маршрута** (набор routes): `sources` сценария — каталог `public.attractions` в тестовой БД
  (`Database.seed_catalog`, удаляется после прогона) и города с OSM/Википедией; проверки `check_route`
  (route_source, no_llm, события шага) и `check_preserved` (снимок пунктов до/после правки);
- **брони** (набор bookings, сценарий `tutu: true`): MCP Туту на фикстурах, часы и счётчики кэша prefetch,
  проверки секций/выбора/маршрута — модуль `app.eval.bookings`; здесь — только вызовы из раннера;
- **проверки** `check_response`, `check_db`, `check_events`, `check_flags` — чистые функции;
- **БД** `Database`: пинг, `alembic upgrade head`, очистка только таблиц `CLEAN_TABLES` (без DROP SCHEMA),
  пользователь + web-сессия сценария;
- **прогон** `IntegrationRunner` и отчёт `build_report` (метрики — общий реестр `app.eval.metrics`,
  группа `integration`; рендереры — `app.eval.renderers`).

Модуль импортирует `app.*` только внутри функций: окружение прогона (`run_environment`) должно быть выставлено
до первого `get_settings()`.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import secrets
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS_DIR = ROOT / "eval" / "integration"
SCENARIO_VERSION = 1
REPORT_SCHEMA = "eval_integration/1"
# Таблицы, которые трогают сценарии; порядок — дети раньше родителей (DELETE, не TRUNCATE и не DROP SCHEMA)
CLEAN_TABLES = ("chat_messages", "trip_items", "favorites", "web_sessions", "trips", "users")
# Пользователи прогона узнаются по домену почты: чужие строки в users — отказ от запуска (это не тестовая БД)
EMAIL_DOMAIN = "integration.invalid"
# Окружение прогона: никакой сети и денег (LLM — заглушка, Туту/OSM/геокодинг/веб-поиск выключены)
RUN_ENV = {
    "TUTU_ENABLED": "false", "PLACES_WEB_SEARCH_ENABLED": "false", "PLACES_ENABLED": "false",
    "OSM_ROUTES_ENABLED": "false", "ILLUSTRATIONS_ENABLED": "false", "POLZA_API_KEY": "",
    "TELEGRAM_BOT_TOKEN": "", "SMTP_HOST": "", "MAIL_RELAY_URL": "",
}
# Окружение по наборам поверх RUN_ENV: routes включает слой мест (Nominatim/Overpass/Википедия отвечают
# фикстурами через FixtureNetwork, сеть по-прежнему закрыта)
SUITE_ENV: dict[str, dict[str, str]] = {
    # chat: гибридный планировщик требует непустой ключ (иначе 502 «Агент планирования временно
    # недоступен»); ключ заведомо не настоящий — транспорт httpx подменён, запрос никуда не уходит
    "chat": {"POLZA_API_KEY": "eval-fixture-not-a-key"},
    "routes": {"PLACES_ENABLED": "true", "OSM_ROUTES_ENABLED": "true",
               "POLZA_API_KEY": "eval-fixture-not-a-key"},
    # web: платный веб-поиск включён, но polza отвечает записанными payload'ами (WebFixtureNetwork); ключ —
    # заведомо не настоящий: запрос с ним никуда не уходит, транспорт httpx подменён
    "web": {"PLACES_ENABLED": "true", "OSM_ROUTES_ENABLED": "false", "PLACES_WEB_SEARCH_ENABLED": "true",
            "POLZA_API_KEY": "eval-fixture-not-a-key", "PLACES_WEB_SEARCH_MAX_ITEMS": "12"},
    # bookings: Туту включён, но MCP отвечает записанными ответами (app.eval.bookings.TutuFixtureNetwork);
    # заголовки авторизации из .env не нужны и не используются
    "bookings": {"TUTU_ENABLED": "true", "TUTU_MCP_HEADERS": "{}",
                 "POLZA_API_KEY": "eval-fixture-not-a-key"},
    # course: сценарии курса (план поездки: обязательные места, окна приезда/отъезда). Гибрид отвечает
    # каноническими подсказками; Туту по умолчанию выключен, сценарии с билетами включают его сами.
    "course": {"POLZA_API_KEY": "eval-fixture-not-a-key"},
}
# Переменные, которые сценарий может переопределить полем `env` (на время сценария)
SCENARIO_ENV_KEYS = frozenset({"PLACES_WEB_SEARCH_ENABLED", "PLACES_WEB_SEARCH_MAX_ITEMS", "TUTU_ENABLED"})
# LLM-операции платного веб-поиска (post_chat с плагином web): в наборе web на них отвечают фикстуры polza
WEB_OPERATIONS = frozenset({"chat_web_search", "map_web_search"})
WEB_KINDS = ("chat", "map")
# Каталог мест создаётся прогоном только в тестовой БД и помечается комментарием: чужую таблицу не трогаем
CATALOG_MARK = "eval-integration fixture"
METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")
EXPECT_KEYS = frozenset({"status", "stage", "plan_ready", "reply_contains", "detail_contains", "trip", "items_days",
                         "titles", "roles", "len", "len_min", "json", "db", "route_source", "no_llm", "events",
                         "protected_preserved", "touched_days", "cards", "items", "web_requests", "cost_rub",
                         "json_len", "db_trip", "must_include", "arrival_departure"})
TRIP_KEYS = frozenset({"status", "destination", "title", "items", "items_min", "items_max", "days", "titles",
                       "geo_min", "numbered", "unique_titles", "min_items_per_day"})
CARDS_KEYS = frozenset({"verified_min", "max", "no_invented_coords"})
ITEMS_KEYS = frozenset({"lat_set", "no_invented_coords", "source_url"})
SOURCE_KEYS = frozenset({"catalog", "osm", "wikipedia", "places", "web"})
COST_TOLERANCE = 1e-4   # expect.cost_rub числом — сравнение ± эта величина
# route_source, достижимые через /chat (Фаза 1):
#   hybrid_agent — initial/rebuild/parameter_update (app.hybrid.chat_plan.build);
#   route_edit — правка готового плана (try_route_edit);
#   template_manual — ручной выбор шаблона в редакторе (POST /trips/{id}/templates).
#   llm — fallback run_agent: поездка уже есть, но в ней нет place/activity (first_route != initial),
#         например только note/transport/stay → orchestrator.plan идёт в run_agent, а не в build.
# Это НЕ детерминированный путь, поэтому llm входит в ROUTE_SOURCES, но не в DETERMINISTIC_SOURCES.
# Старые template/wikipedia/osm/hybrid/regional через /chat недостижимы — убраны, см. docs/eval.md.
DETERMINISTIC_SOURCES = ("hybrid_agent", "route_edit", "template_manual")
ROUTE_SOURCES = (*DETERMINISTIC_SOURCES, "llm")
# Способы распознать бриф (событие route_intent.method), которые набор routes должен покрыть
ROUTE_INTENT_METHODS = ("rules", "rules_osm")
# LLM-операции «обвязки», допустимые при expect.no_llm: они не выбирают места и дни — классифицируют запрос,
# называют хабы региона, разбирают правку в операции или пересказывают уже собранный план.
# multicity_intent (из main) решает, про цепочку ли городов запрос: при action=none ничего не меняет, а при
# action=stops /chat отвечает раньше, без trip_planned/route_edit, — expect.route_source такой шаг не пропустит
# dialogue_actions — типизированный разбор хода диалога (`app.dialogue`/`app.turn`): он не выбирает места и дни
AUX_LLM_OPERATIONS = frozenset({"chat_intent", "route_description", "regional_hubs", "route_edit_intent",
                                "multicity_intent", "dialogue_actions"})
DB_KEYS = frozenset({"trips", "trip_items", "chat_messages", "favorites", "web_sessions"})
LLM_KINDS = ("response", "raw", "error")
# Метки запросов app.hybrid.provider.Client (`stage = <код города>-<label>`): task-промпты guide/planner.
# days_N — батч дней, начинающийся с N (`requested[0]` из payload).
HYBRID_LABEL = re.compile(r"^(?:concept|days_[1-9][0-9]*|repair|enrich|review|web)$")
HYBRID_KINDS = ("response", "raw", "error")
HYBRID_URL = "https://polza.ai/api/v1/chat/completions"
_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_CHECK_ID = re.compile(r"^V\d{1,2}[a-c]?$")   # V1…V9, V10, V11 (курс)


class ScenarioError(ValueError):
    """Сценарий невалиден или ссылается на неизвестную переменную."""


class ConfigError(Exception):
    """БД недоступна, миграции не применились, БД не тестовая: CLI печатает и выходит с кодом 2."""


# ---------- сценарии ----------

def suites(root: Path = SCENARIOS_DIR) -> list[str]:
    """Наборы — подкаталоги eval/integration с *.json (кроме fixtures — это данные, а не сценарии)."""
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and p.name != "fixtures" and any(p.glob("*.json")))


def load_scenarios(suite: str, root: Path = SCENARIOS_DIR) -> list[dict]:
    """Сценарии набора по имени файла; у каждого `_path`. Битый JSON — ScenarioError."""
    out = []
    for path in sorted((root / suite).glob("*.json")):
        try:
            scenario = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ScenarioError(f"{path.name}: не JSON: {exc}") from exc
        if not isinstance(scenario, dict):
            raise ScenarioError(f"{path.name}: сценарий — не объект")
        scenario["_path"] = str(path)
        out.append(scenario)
    return out


def _validate_llm(entries: Any, where: str) -> list[str]:
    if not isinstance(entries, list):
        return [f"{where}.llm: список"]
    errors = []
    for j, entry in enumerate(entries):
        at = f"{where}.llm[{j}]"
        if not isinstance(entry, dict):
            errors.append(f"{at}: объект")
            continue
        if not isinstance(entry.get("label") or entry.get("operation"), str):
            errors.append(f"{at}: нужен label или operation")
        kinds = [k for k in LLM_KINDS if k in entry]
        if len(kinds) != 1:
            errors.append(f"{at}: ровно одно из {', '.join(LLM_KINDS)}")
        elif kinds[0] == "response" and not isinstance(entry["response"], dict):
            errors.append(f"{at}.response: объект (JSON ответа модели)")
        elif kinds[0] in ("raw", "error") and not isinstance(entry[kinds[0]], str):
            errors.append(f"{at}.{kinds[0]}: строка")
        calls = entry.get("tool_calls")
        if "tool_calls" in entry and not (kinds == ["response"] and isinstance(calls, list) and calls and all(
                isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("arguments", {}), dict)
                and not set(c) - {"name", "arguments"} for c in calls)):
            errors.append(f"{at}.tool_calls: [{{name, arguments: {{}}}}] вместе с response")
        unknown = set(entry) - {"label", "operation", "note", "tool_calls", *LLM_KINDS}
        if unknown:
            errors.append(f"{at}: неизвестные поля {sorted(unknown)}")
    return errors


def _validate_expect(expect: Any, where: str) -> list[str]:
    from app.eval import bookings
    if not isinstance(expect, dict):
        return [f"{where}.expect: объект"]
    errors = [f"{where}.expect: неизвестное поле {k!r}"
              for k in sorted(set(expect) - EXPECT_KEYS - bookings.EXPECT_KEYS)]
    errors += bookings.validate_expect(expect, where)
    trip = expect.get("trip")
    if trip is not None and (not isinstance(trip, dict) or set(trip) - TRIP_KEYS):
        errors.append(f"{where}.expect.trip: поля из {sorted(TRIP_KEYS)}")
    db = expect.get("db")
    if db is not None:
        bad = [k for k in (db if isinstance(db, dict) else {"?": 0}) if k.removesuffix("_min") not in DB_KEYS]
        if bad or not isinstance(db, dict) or not all(type(v) is int for v in db.values()):
            errors.append(f"{where}.expect.db: {{таблица[_min]: int}}, таблицы {sorted(DB_KEYS)}")
    if "json" in expect and not isinstance(expect["json"], dict):
        errors.append(f"{where}.expect.json: {{путь.через.точки: значение}}")
    if "db_trip" in expect and not (isinstance(expect["db_trip"], dict) and expect["db_trip"]):
        errors.append(f"{where}.expect.db_trip: {{поле строки trips (meta.путь): значение}}")
    if "json_len" in expect and not (isinstance(expect["json_len"], dict) and all(
            type(v) is int and v >= 0 for v in expect["json_len"].values())):
        errors.append(f"{where}.expect.json_len: {{путь.через.точки: длина списка}}")
    if "route_source" in expect and expect["route_source"] not in ROUTE_SOURCES:
        errors.append(f"{where}.expect.route_source: одно из {list(ROUTE_SOURCES)}")
    for key in ("no_llm", "protected_preserved"):
        if key in expect and expect[key] is not True:
            errors.append(f"{where}.expect.{key}: true")
    touched = expect.get("touched_days")
    if touched is not None and (not isinstance(touched, list) or not all(type(d) is int for d in touched)
                                or not expect.get("protected_preserved")):
        errors.append(f"{where}.expect.touched_days: [номер дня] вместе с protected_preserved")
    events = expect.get("events")
    if events is not None and not (isinstance(events, list) and all(
            isinstance(e, str) or isinstance(e, dict) and isinstance(e.get("event"), str) for e in events)):
        errors.append(f"{where}.expect.events: [имя | {{event: имя, поле: значение}}]")
    errors += _validate_web_expect(expect, where)
    if "must_include" in expect:
        from app.eval import course
        errors += [f"{where}.expect.{e}" for e in course.validate_must_include(expect["must_include"])]
    if "arrival_departure" in expect:
        from app.eval import course
        errors += [f"{where}.expect.{e}" for e in course.validate_arrival_departure(expect["arrival_departure"])]
    return errors


def _int_list(value: Any) -> bool:
    return isinstance(value, list) and all(type(v) is int and v >= 1 for v in value)


def _number(value: Any) -> bool:
    return type(value) in (int, float)


def _validate_web_expect(expect: Mapping[str, Any], where: str) -> list[str]:
    """expect.cards, expect.items, expect.web_requests, expect.cost_rub (набор web)."""
    errors = []
    if "web_requests" in expect and not (type(expect["web_requests"]) is int and expect["web_requests"] >= 0):
        errors.append(f"{where}.expect.web_requests: целое ≥ 0 (точное число платных вызовов шага)")
    cost = expect.get("cost_rub")
    if "cost_rub" in expect and not (_number(cost) or isinstance(cost, dict) and set(cost) == {"value", "tol"}
                                     and _number(cost["value"]) and _number(cost["tol"])):
        errors.append(f"{where}.expect.cost_rub: число (± {COST_TOLERANCE}) или {{value, tol}}")
    cards = expect.get("cards")
    if cards is not None:
        if not isinstance(cards, dict) or set(cards) - CARDS_KEYS:
            errors.append(f"{where}.expect.cards: поля из {sorted(CARDS_KEYS)}")
        elif not all(type(cards.get(k, 0)) is int for k in ("verified_min", "max")) or \
                cards.get("no_invented_coords", True) is not True:
            errors.append(f"{where}.expect.cards: verified_min/max — int, no_invented_coords — true")
    items = expect.get("items")
    if items is not None:
        if not isinstance(items, dict) or set(items) - ITEMS_KEYS:
            errors.append(f"{where}.expect.items: поля из {sorted(ITEMS_KEYS)}")
        elif "lat_set" in items and not (isinstance(items["lat_set"], list)
                                         and (not items["lat_set"] or _int_list(items["lat_set"]))):
            errors.append(f"{where}.expect.items.lat_set: [номер пункта с 1]")
        elif items.get("no_invented_coords", True) is not True:
            errors.append(f"{where}.expect.items.no_invented_coords: true")
        elif not isinstance(items.get("source_url", {}), dict) or not all(
                str(k).isdigit() and isinstance(v, str) for k, v in items.get("source_url", {}).items()):
            errors.append(f"{where}.expect.items.source_url: {{номер: подстрока URL}}")
    return errors


def _validate_web(entries: Any, where: str) -> list[str]:
    """steps[].web: записанные ответы polza шага, [{for: chat|map, name?: подстрока, fixture: файл}]."""
    if not isinstance(entries, list):
        return [f"{where}.web: список"]
    errors = []
    for j, entry in enumerate(entries):
        at = f"{where}.web[{j}]"
        if not isinstance(entry, dict):
            errors.append(f"{at}: объект")
            continue
        if entry.get("for") not in WEB_KINDS:
            errors.append(f"{at}.for: одно из {list(WEB_KINDS)}")
        fixture = entry.get("fixture")
        if not isinstance(fixture, str) or not fixture.endswith(".json") or "/" in fixture or "\\" in fixture:
            errors.append(f"{at}.fixture: имя файла в fixtures/websearch/")
        elif not (SCENARIOS_DIR / "fixtures" / "websearch" / fixture).is_file():
            errors.append(f"{at}.fixture: нет файла fixtures/websearch/{fixture}")
        if "name" in entry and not (isinstance(entry["name"], str) and entry["name"]):
            errors.append(f"{at}.name: непустая строка")
        unknown = set(entry) - {"for", "name", "fixture", "note"}
        if unknown:
            errors.append(f"{at}: неизвестные поля {sorted(unknown)}")
    return errors


def _validate_hybrid(entries: Any, where: str) -> list[str]:
    """steps[].hybrid: канонические ответы гибридного планировщика
    [{label: concept|days_N|repair|enrich|review|web, contains?: подстрока, response|raw|error}]."""
    if not isinstance(entries, list):
        return [f"{where}.hybrid: список"]
    errors = []
    for j, entry in enumerate(entries):
        at = f"{where}.hybrid[{j}]"
        if not isinstance(entry, dict):
            errors.append(f"{at}: объект")
            continue
        if not isinstance(entry.get("label"), str) or not HYBRID_LABEL.match(entry["label"]):
            errors.append(f"{at}.label: одно из concept|days_N|repair|enrich|review|web")
        kinds = [k for k in HYBRID_KINDS if k in entry]
        if len(kinds) != 1:
            errors.append(f"{at}: ровно одно из {', '.join(HYBRID_KINDS)}")
        elif kinds[0] == "response" and not isinstance(entry["response"], dict | list):
            errors.append(f"{at}.response: JSON-объект или массив (текст — в raw)")
        elif kinds[0] in ("raw", "error") and not isinstance(entry[kinds[0]], str):
            errors.append(f"{at}.{kinds[0]}: строка")
        if "contains" in entry and not (isinstance(entry["contains"], str) and entry["contains"]):
            errors.append(f"{at}.contains: непустая строка")
        unknown = set(entry) - {"label", "contains", "note", *HYBRID_KINDS}
        if unknown:
            errors.append(f"{at}: неизвестные поля {sorted(unknown)}")
    return errors


def _validate_sources(sources: Any) -> list[str]:
    if not isinstance(sources, dict):
        return ["sources: {catalog: bool, osm: [город], wikipedia: [город]}"]
    errors = [f"sources: неизвестное поле {k!r}" for k in sorted(set(sources) - SOURCE_KEYS)]
    for key in ("catalog", "web"):
        if key in sources and not isinstance(sources[key], bool):
            errors.append(f"sources.{key}: bool")
    places = sources.get("places", [])
    if not isinstance(places, list) or not all(isinstance(p, str) and p.endswith(".json") for p in places):
        errors.append("sources.places: [файл.json в fixtures/] — доп. ответы Nominatim/Википедии")
    for key in ("osm", "wikipedia"):
        value = sources.get(key, [])
        if not isinstance(value, list) or not all(isinstance(c, str) and c for c in value):
            errors.append(f"sources.{key}: [город]")
    return errors


def validate_scenario(s: Mapping[str, Any]) -> list[str]:
    """Ошибки схемы сценария (пусто — валиден). Схема — docs/eval.md «Интеграционный прогон»."""
    from app.eval import bookings
    errors = []
    tutu = s.get("tutu", False)
    if not isinstance(tutu, bool):
        errors.append("tutu: bool (MCP Туту отвечает фикстурами fixtures/tutu)")
    if not isinstance(s.get("course", False), bool):
        errors.append("course: bool — метка сценария курса (селектор --label course)")
    if s.get("version") != SCENARIO_VERSION:
        errors.append(f"version: {SCENARIO_VERSION}")
    if not isinstance(s.get("id"), str) or not s.get("id"):
        errors.append("id: непустая строка")
    steps = s.get("steps")
    if not isinstance(steps, list) or not steps:
        return errors + ["steps: непустой список"]
    for i, step in enumerate(steps):
        where = f"steps[{i}]"
        if not isinstance(step, dict):
            errors.append(f"{where}: объект")
            continue
        req = step.get("request")
        path = str(req.get("path", "")) if isinstance(req, dict) else ""
        if not isinstance(req, dict) or req.get("method") not in METHODS or not path.startswith("/"):
            errors.append(f"{where}.request: {{method: {'|'.join(METHODS)}, path: /…, json?}}")
        elif "json" in req and not isinstance(req["json"], dict | list | None):
            errors.append(f"{where}.request.json: объект")
        errors += _validate_llm(step.get("llm", []), where)
        errors += _validate_hybrid(step.get("hybrid", []), where)
        errors += _validate_expect(step.get("expect", {}), where)
        if "web" in step:
            errors += _validate_web(step["web"], where)
            if not (isinstance(s.get("sources"), dict) and s["sources"].get("web")):
                errors.append(f"{where}.web: нужен sources.web=true (иначе polza не подменяется фикстурами)")
        errors += bookings.validate_step(step, where, tutu is True)
        save = step.get("save", {})
        if not isinstance(save, dict) or not all(isinstance(v, str) for v in save.values()):
            errors.append(f"{where}.save: {{переменная: путь.в.ответе}}")
        unknown = set(step) - {"request", "llm", "hybrid", "web", "expect", "save", "note", *bookings.STEP_KEYS}
        if unknown:
            errors.append(f"{where}: неизвестные поля {sorted(unknown)}")
    if s.get("course") is not True and any(
            isinstance(step, dict) and isinstance(step.get("expect"), dict)
            and ({"must_include", "arrival_departure"} & set(step["expect"])) for step in steps):
        errors.append("expect.must_include/arrival_departure: только в сценарии с \"course\": true")
    events = s.get("expect_events", [])
    if not (isinstance(events, list) and all(isinstance(e, str) for e in events)
            or isinstance(events, dict) and all(type(v) is int for v in events.values())):
        errors.append("expect_events: [имя] или {имя: точное число}")
    flags = s.get("expect_checks", [])
    if not isinstance(flags, list) or not all(isinstance(c, str) and _CHECK_ID.match(c) for c in flags):
        errors.append("expect_checks: [V1, V2, …]")
    planned = s.get("expect_planned", [])
    if not isinstance(planned, list) or not all(isinstance(p, dict) for p in planned):
        errors.append("expect_planned: [{поле события trip_planned[_min|_max]: значение}, …]")
    from app.eval import regressions
    errors += regressions.validate(s, known_failure=True)
    if "sources" in s:
        errors += _validate_sources(s["sources"])
    env = s.get("env", {})
    if not isinstance(env, dict) or set(env) - SCENARIO_ENV_KEYS or not all(isinstance(v, str) for v in env.values()):
        errors.append(f"env: {{переменная: строка}}, переменные из {sorted(SCENARIO_ENV_KEYS)}")
    unknown = set(s) - {"version", "id", "description", "steps", "expect_events", "expect_checks",
                        "expect_planned", "regression", "known_failure", "sources", "env", "tutu", "course", "_path"}
    if unknown:
        errors.append(f"неизвестные поля {sorted(unknown)}")
    return errors


# ---------- шаблоны и пути ----------

def render_template(value: Any, variables: Mapping[str, Any]) -> Any:
    """Подставляет {переменные} в строки (рекурсивно). Строка ровно "{x}" → значение как есть (int остаётся int).

    >>> render_template({"trip_id": "{trip_id}", "path": "/trips/{trip_id}"}, {"trip_id": 7})
    {'trip_id': 7, 'path': '/trips/7'}
    """
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            if m.group(1) not in variables:
                raise ScenarioError(f"неизвестная переменная {{{m.group(1)}}}")
            return str(variables[m.group(1)])
        whole = _VAR.fullmatch(value)
        if whole:
            if whole.group(1) not in variables:
                raise ScenarioError(f"неизвестная переменная {value}")
            return variables[whole.group(1)]
        return _VAR.sub(sub, value)
    if isinstance(value, list):
        return [render_template(v, variables) for v in value]
    if isinstance(value, dict):
        return {k: render_template(v, variables) for k, v in value.items()}
    return value


_MISSING = object()


def lookup(data: Any, path: str) -> Any:
    """Значение по пути «a.b.0.c» (индексы списков — числа); нет пути — исключение KeyError."""
    node = data
    for part in path.split(".") if path else []:
        if isinstance(node, list) and part.lstrip("-").isdigit():
            try:
                node = node[int(part)]
            except IndexError:
                raise KeyError(path) from None
        elif isinstance(node, dict) and part in node:
            node = node[part]
        else:
            raise KeyError(path)
    return node


# ---------- проверки (чистые) ----------

def _items(trip: Mapping[str, Any]) -> list[dict]:
    return sorted(trip.get("items") or [], key=lambda x: (x.get("day", 0), x.get("position", 0), x.get("id", 0)))


def check_trip(trip: Any, spec: Mapping[str, Any], prefix: str = "trip") -> list[str]:
    """expect.trip: статус, город, число пунктов, набор дней, названия по порядку, доля пунктов с координатами."""
    if not isinstance(trip, dict):
        return [f"{prefix}: нет поездки в ответе"]
    fails = []
    items = _items(trip)
    for key in ("status", "destination", "title"):
        if key in spec and trip.get(key) != spec[key]:
            fails.append(f"{prefix}.{key}={trip.get(key)!r}, ожидали {spec[key]!r}")
    if "items" in spec and len(items) != spec["items"]:
        fails.append(f"{prefix}.items={len(items)}, ожидали {spec['items']}")
    if "items_min" in spec and len(items) < spec["items_min"]:
        fails.append(f"{prefix}.items={len(items)} < {spec['items_min']}")
    if "items_max" in spec and len(items) > spec["items_max"]:
        fails.append(f"{prefix}.items={len(items)} > {spec['items_max']}")
    days = sorted({int(x.get("day") or 0) for x in items})
    if "days" in spec and days != list(spec["days"]):
        fails.append(f"{prefix}.days={days}, ожидали {spec['days']}")
    titles = [x.get("title") for x in items]
    if "titles" in spec and titles != list(spec["titles"]):
        fails.append(f"{prefix}.titles={titles}, ожидали {spec['titles']}")
    if "geo_min" in spec:
        located = sum(1 for x in items if x.get("lat") is not None and x.get("lon") is not None)
        share = located / len(items) if items else 0.0
        if share < spec["geo_min"]:
            fails.append(f"{prefix}.geo={share:.2f} < {spec['geo_min']}")
    if spec.get("numbered"):
        for day in days:
            positions = [x.get("position") for x in items if int(x.get("day") or 0) == day]
            if positions != list(range(len(positions))):
                fails.append(f"{prefix}: день {day} — позиции {positions}, ожидали 0…{len(positions) - 1}")
    if "min_items_per_day" in spec:
        short = {day: n for day in days
                 if (n := sum(1 for x in items if int(x.get("day") or 0) == day)) < spec["min_items_per_day"]}
        if short:
            fails.append(f"{prefix}: в днях меньше {spec['min_items_per_day']} пунктов: {short}")
    if spec.get("unique_titles"):
        first: dict[str, int] = {}
        repeats = sorted({str(x.get("title")) for x in items if x.get("kind") in ("place", "activity")
                          and first.setdefault(str(x.get("title")).casefold(), int(x.get("day") or 0))
                          != int(x.get("day") or 0)})
        if repeats:
            fails.append(f"{prefix}: места повторяются между днями: {repeats}")
    return fails


def check_response(expect: Mapping[str, Any], status: int, body: Any) -> list[str]:
    """Проверка HTTP-ответа шага по expect (кроме expect.db — его проверяет `check_db`)."""
    fails = []
    if "status" in expect and status != expect["status"]:
        detail = body.get("detail") if isinstance(body, dict) else None
        fails.append(f"status={status}, ожидали {expect['status']}" + (f" ({detail})" if detail else ""))
        return fails   # тело другого статуса проверять бессмысленно
    obj = body if isinstance(body, dict) else {}
    for key in ("stage", "plan_ready"):
        if key in expect and obj.get(key) != expect[key]:
            fails.append(f"{key}={obj.get(key)!r}, ожидали {expect[key]!r}")
    if "reply_contains" in expect and expect["reply_contains"] not in str(obj.get("reply") or ""):
        fails.append(f"reply без {expect['reply_contains']!r}")
    if "detail_contains" in expect and expect["detail_contains"] not in str(obj.get("detail") or ""):
        fails.append(f"detail={obj.get('detail')!r} без {expect['detail_contains']!r}")
    # Ответ /chat несёт поездку в поле trip; TripDetail (/trips/{id}, undo) — сам поездка
    trip = obj.get("trip") if "trip" in obj else obj
    if "trip" in expect:
        fails += check_trip(trip, expect["trip"])
    if "items_days" in expect:
        fails += check_trip(trip, {"days": expect["items_days"]})
    if "titles" in expect:
        fails += check_trip(trip, {"titles": expect["titles"]})
    if "roles" in expect or "len" in expect or "len_min" in expect:
        rows = body if isinstance(body, list) else None
        if rows is None:
            fails.append("ответ — не список")
        else:
            if "roles" in expect and [r.get("role") for r in rows] != list(expect["roles"]):
                fails.append(f"roles={[r.get('role') for r in rows]}, ожидали {expect['roles']}")
            if "len" in expect and len(rows) != expect["len"]:
                fails.append(f"len={len(rows)}, ожидали {expect['len']}")
            if "len_min" in expect and len(rows) < expect["len_min"]:
                fails.append(f"len={len(rows)} < {expect['len_min']}")
    for path, want in (expect.get("json") or {}).items():
        try:
            got = lookup(body, path)
        except KeyError:
            got = _MISSING
        if got is _MISSING or got != want:
            fails.append(f"{path}={'нет' if got is _MISSING else repr(got)}, ожидали {want!r}")
    for path, size in (expect.get("json_len") or {}).items():
        try:
            got = lookup(body, path)
        except KeyError:
            got = _MISSING
        if not isinstance(got, list | dict) or len(got) != size:
            fails.append(f"len({path})={len(got) if isinstance(got, list | dict) else 'нет'}, ожидали {size}")
    return fails


def check_db(spec: Mapping[str, int], counts: Mapping[str, int]) -> list[str]:
    """expect.db: {таблица: точное число строк пользователя сценария, таблица_min: не меньше}."""
    fails = []
    for key, want in spec.items():
        table = key.removesuffix("_min")
        got = counts.get(table, 0)
        if key.endswith("_min") and got < want:
            fails.append(f"db.{table}={got} < {want}")
        elif not key.endswith("_min") and got != want:
            fails.append(f"db.{table}={got}, ожидали {want}")
    return fails


def check_db_trip(spec: Mapping[str, Any], row: Mapping[str, Any]) -> list[str]:
    """expect.db_trip: поля строки trips (start_date, end_date, status, meta.brief.start_date…) прямо из БД.

    >>> check_db_trip({"start_date": "2027-06-14"}, {"start_date": None})
    ["db.trips.start_date=None, ожидали '2027-06-14'"]
    """
    fails = []
    for path, want in spec.items():
        try:
            got = lookup(row, path)
        except KeyError:
            got = _MISSING
        if got is _MISSING or got != want:
            fails.append(f"db.trips.{path}={'нет' if got is _MISSING else repr(got)}, ожидали {want!r}")
    return fails


def check_events(expect: list[str] | Mapping[str, int], events: list[dict]) -> list[str]:
    """expect_events: список — каждое событие хотя бы раз; словарь — точное число."""
    counts = Counter(e.get("event") for e in events)
    if isinstance(expect, Mapping):
        return [f"событие {name}: {counts.get(name, 0)}, ожидали {n}" for name, n in expect.items()
                if counts.get(name, 0) != n]
    return [f"нет события {name}" for name in expect if not counts.get(name)]


def check_flags(expect: list[str], events: list[dict]) -> list[str]:
    """expect_checks: флаги V* истинны в каждом trip_planned сценария (и хотя бы один trip_planned есть)."""
    if not expect:
        return []
    planned = [e for e in events if e.get("event") == "trip_planned"]
    if not planned:
        return ["нет trip_planned для expect_checks"]
    fails = []
    for e in planned:
        flags = e.get("checks") or {}
        for cid in expect:
            if flags.get(cid) is not True:
                fails.append(f"trip_planned#{e.get('trip_id')}: {cid}={flags.get(cid)}")
    return fails


def trip_from_body(body: Any) -> dict | None:
    """TripDetail из ответа /chat (body.trip) или сам TripDetail (GET /trips/{id}); иначе None."""
    if not isinstance(body, Mapping):
        return None
    trip = body.get("trip")
    if isinstance(trip, Mapping):
        return dict(trip)
    if isinstance(body.get("items"), list) and isinstance(body.get("meta"), Mapping):
        return dict(body)
    return None


def check_course_step(expect: Mapping[str, Any], body: Any) -> tuple[list[str], dict[str, Any]]:
    """expect.must_include / expect.arrival_departure шага → (провалы, инфо для отчёта и флагов V10/V11).

    V10/V11 считаются по итоговому плану ответа (items[].data/hybrid_uid, start_time, duration_min,
    meta.hybrid). Нет плана (502 с отказом «уберите часть мест или добавьте дни») — V10 проходит только
    при явном отказе; V11 без плана не проходит. Возвращаемое инфо копится в info["course"] шага, затем
    `course_summary` сводит его по сценарию, а `annotate_course_events` кладёт флаги в trip_planned.checks.
    """
    from app.eval import course
    fails: list[str] = []
    info: dict[str, Any] = {"flags": {}}
    if "must_include" not in expect and "arrival_departure" not in expect:
        return fails, info
    trip = trip_from_body(body)
    items = (trip or {}).get("items") or []
    meta = (trip or {}).get("meta") or {}
    if "must_include" in expect:
        spec = expect["must_include"]
        refusals: list[Any] = []
        if not items and isinstance(body, Mapping) and body.get("detail") is not None:
            refusals.append(body.get("detail"))
        result = course.must_include(spec.get("place_ids") or [], items, meta=meta, refusals=refusals,
                                     titles=spec.get("titles") or {})
        info["flags"]["V10"] = result.check.passed
        info["must_include"] = result.as_dict()
        if not result.check.passed:
            fails.append(f"V10 must_include: {result.check.detail}")
    if "arrival_departure" in expect:
        spec = expect["arrival_departure"]
        brief = meta.get("brief") if isinstance(meta, Mapping) else {}
        days = (spec.get("days") if isinstance(spec, Mapping) else None) or (brief or {}).get("days")
        windows, source = course.resolve_windows(spec, meta, days=days)
        if not windows:
            info["flags"]["V11"] = False
            info["arrival_departure"] = {"violations": [{"day": 0, "item": "—", "start": None, "end": None,
                                                         "window": None}], "checked": len(items),
                                         "source": "нет окна (bounds/tickets не заданы)"}
            fails.append("V11 arrival_departure: нет окна — bounds/tickets не заданы ни в expect, ни в trip.meta")
        else:
            window_result = course.arrival_departure(items, bounds=windows, days=days)
            info["flags"]["V11"] = window_result.check.passed
            info["arrival_departure"] = {**window_result.as_dict(), "source": source}
            if not window_result.check.passed:
                fails.append(f"V11 arrival_departure: {window_result.check.detail}")
    return fails, info


def course_summary(infos: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Свод по шагам с expect.must_include/arrival_departure → поля сценария отчёта и метрик.

    must_include: для каждого uid — последний наблюдавшийся статус (included/excused/missing);
    required/included/excused/missing — количества, rate = (included + excused)/required (удовлетворены).
    arrival_departure —
    последняя проверка сценария: violations, checked, days. checks — флаги V10/V11 (все шаги истинны).
    """
    steps = [info["course"] for info in infos
             if isinstance(info, Mapping) and isinstance(info.get("course"), Mapping)]
    if not steps:
        return None
    status: dict[str, str] = {}
    flags: dict[str, bool] = {}
    arrival: Mapping[str, Any] | None = None
    for step in steps:
        must = step.get("must_include")
        if isinstance(must, Mapping):
            for key in ("included", "excused", "missing"):
                for uid in must.get(key) or []:
                    status[str(uid)] = key
        for cid, ok in (step.get("flags") or {}).items():
            flags[str(cid)] = bool(flags.get(cid, True)) and bool(ok)
        if isinstance(step.get("arrival_departure"), Mapping):
            arrival = step["arrival_departure"]
    out: dict[str, Any] = {}
    if status:
        counts = {key: sum(1 for state in status.values() if state == key)
                  for key in ("included", "excused", "missing")}
        out["must_include"] = {"required": len(status), **counts,
                               "rate": round((counts["included"] + counts["excused"]) / len(status), 4)}
    if arrival is not None:
        out["arrival_departure"] = {"violations": len(arrival.get("violations") or []),
                                    "checked": int(arrival.get("checked") or 0),
                                    "days": len(arrival.get("bounds") or []),
                                    "source": arrival.get("source")}
    out["checks"] = flags
    return out


def annotate_course_events(events: list[dict], summary: Mapping[str, Any] | None) -> list[dict]:
    """Копия событий, где trip_planned.checks дополнены флагами V10/V11 из course_summary (в памяти).

    Продукт пишет только V1–V6/V8; контекст курса (place_ids, окна) знает сценарий, поэтому флаги
    добавляет раннер — до check_flags/expect_checks и метрик. Файл событий на диске не меняется.
    """
    flags = (summary or {}).get("checks") or {}
    if not flags:
        return list(events)
    out = []
    for event in events:
        if event.get("event") == "trip_planned":
            event = {**event, "checks": {**(event.get("checks") or {}), **flags}}
        out.append(event)
    return out


def check_planned(expect: list[Mapping[str, Any]], events: list[dict]) -> list[str]:
    """expect_planned: события trip_planned сценария по порядку; ключ — поле события (равенство),
    `поле_min`/`поле_max` — границы числа. Число событий должно совпасть с длиной списка.

    >>> check_planned([{"first": True, "geo_coverage_min": 0.5}], [{"event": "trip_planned", "first": True,
    ...                                                             "geo_coverage": 0.75}])
    []
    """
    if not expect:
        return []
    planned = [e for e in events if e.get("event") == "trip_planned"]
    if len(planned) != len(expect):
        return [f"trip_planned: {len(planned)} событий, ожидали {len(expect)}"]
    fails = []
    for n, (spec, event) in enumerate(zip(expect, planned, strict=True), 1):
        for key, want in spec.items():
            field, bound = (key[:-4], key[-3:]) if key.endswith(("_min", "_max")) else (key, None)
            got = event.get(field)
            if bound is None:
                ok = got == want
            else:
                ok = isinstance(got, int | float) and (got >= want if bound == "min" else got <= want)
            if not ok:
                fails.append(f"trip_planned#{n}.{field}={got!r}, ожидали {key}={want!r}")
    return fails


def step_route_source(events: list[dict]) -> str | None:
    """Путь маршрута шага: route_source последнего trip_planned, иначе — request_completed (route_edit плана
    не пишет). Шаг без сборки/правки маршрута — None.

    >>> step_route_source([{"event": "request_completed", "route_source": "route_edit"}])
    'route_edit'
    """
    for name in ("trip_planned", "request_completed"):
        found = [e["route_source"] for e in events if e.get("event") == name and e.get("route_source")]
        if found:
            return str(found[-1])
    return None


def check_step_events(expect: list[str | Mapping[str, Any]], events: list[dict]) -> list[str]:
    """expect.events шага: имя — событие было; {event, поле: значение} — было событие с такими полями."""
    fails = []
    for spec in expect:
        if isinstance(spec, str):
            if not any(e.get("event") == spec for e in events):
                fails.append(f"нет события {spec}")
            continue
        fields = {k: v for k, v in spec.items() if k != "event"}
        if not any(e.get("event") == spec["event"] and all(e.get(k) == v for k, v in fields.items()) for e in events):
            seen = [{k: e.get(k) for k in fields} for e in events if e.get("event") == spec["event"]]
            fails.append(f"нет события {spec['event']} с {fields} (были: {seen or 'нет'})")
    return fails


def check_route(expect: Mapping[str, Any], events: list[dict], llm_operations: list[str]) -> list[str]:
    """expect.route_source, expect.no_llm, expect.events шага.

    no_llm: за шаг не было LLM-операций, кроме обвязки `AUX_LLM_OPERATIONS` (план собран детерминированно).
    """
    fails = []
    if "route_source" in expect:
        got = step_route_source(events)
        if got != expect["route_source"]:
            fails.append(f"route_source={got!r}, ожидали {expect['route_source']!r}")
    if expect.get("no_llm"):
        extra = sorted({op for op in llm_operations if op not in AUX_LLM_OPERATIONS})
        if extra:
            fails.append(f"no_llm: маршрут строила LLM ({', '.join(extra)})")
    fails += check_step_events(list(expect.get("events") or []), events)
    return fails


def _row_key(row: Mapping[str, Any]) -> tuple:
    return tuple(row.get(k) for k in ("id", "day", "position", "title", "start_time", "locked"))


def _by_position(row: Mapping[str, Any]) -> tuple:
    return row.get("day") or 0, row.get("position") or 0, row.get("id") or 0


def check_preserved(before: list[dict], after: list[dict], touched_days: list[int] | None = None) -> list[str]:
    """expect.protected_preserved: дни вне touched_days (по умолчанию — все) и закреплённые/ручные места
    не изменились (id, день, позиция, название, время, locked). Снимки — `Database.trip_snapshot`.

    >>> a = [{"id": 1, "day": 1, "position": 0, "title": "A"}, {"id": 2, "day": 2, "position": 0, "title": "B"}]
    >>> check_preserved(a, [a[0], {**a[1], "position": 1}], touched_days=[2])
    []
    """
    touched = set(touched_days or [])
    fails = []
    for day in sorted({int(r["day"]) for r in [*before, *after]} - touched):
        was = [_row_key(r) for r in sorted(before, key=_by_position) if r["day"] == day]
        now = [_row_key(r) for r in sorted(after, key=_by_position) if r["day"] == day]
        if was != now:
            fails.append(f"день {day} изменился: {[k[3] for k in was]} → {[k[3] for k in now]}")
    after_keys = {_row_key(r) for r in after}
    for row in before:
        if (row.get("locked") or row.get("manual")) and _row_key(row) not in after_keys:
            fails.append(f"закреплённое/ручное место #{row['id']} «{row['title']}» изменилось")
    return fails


# ---------- веб-поиск: координаты и проверки (чистые) ----------

COORD_TOLERANCE = 1e-4   # ~10 м: точка «из источника», если совпала с координатой источника до этой величины
_SNIPPET_PAIR = re.compile(r"(-?\d{1,3}\.\d{3,})\s*[,;/ ]\s*(?:[^\d\-]{0,40}?)(-?\d{1,3}\.\d{3,})")


def _float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) <= 180 else None


def payload_coords(payload: Any) -> list[tuple[float, float]]:
    """Все пары координат в JSON источника: {lat, lon}, {latitude, longitude} (числа или строки) на любой глубине.

    >>> payload_coords([{"lat": "55.79", "lon": "49.10"}, {"coordinates": [{"lat": 1.5, "lon": 2.5}]}])
    [(55.79, 49.1), (1.5, 2.5)]
    """
    out: list[tuple[float, float]] = []
    stack = [payload]
    while stack:
        node = stack.pop(0)
        if isinstance(node, list):
            stack[:0] = node
        elif isinstance(node, dict):
            for a, b in (("lat", "lon"), ("latitude", "longitude")):
                lat, lon = _float(node.get(a)), _float(node.get(b))
                if lat is not None and lon is not None:
                    out.append((lat, lon))
            stack[:0] = [v for v in node.values() if isinstance(v, dict | list)]
    return out


def snippet_coords(text: str) -> list[tuple[float, float]]:
    """Десятичные пары из текста сниппета поиска (то, что видел поисковик, а не модель).

    >>> snippet_coords("Координаты: 55.785600, 49.115000; широта 55.1234 долгота 49.4321")
    [(55.7856, 49.115), (55.1234, 49.4321)]
    """
    return [(float(a), float(b)) for a, b in _SNIPPET_PAIR.findall(text or "")]


def web_sources(payload: Mapping[str, Any]) -> list[dict]:
    """Результаты поиска из ответа polza (usage.plugins.web.pipeline.results): {url, title, snippet}."""
    usage = payload.get("usage") if isinstance(payload, Mapping) else None
    pipeline = (((usage or {}).get("plugins") or {}).get("web") or {}).get("pipeline") or {}
    return [r for r in pipeline.get("results") or [] if isinstance(r, dict)]


def model_claims(payload: Mapping[str, Any]) -> list[tuple[float, float]]:
    """Координаты, которые модель написала в content (утверждение модели — не доказательство)."""
    try:
        from app.jsonutil import extract_json
        content = payload["choices"][0]["message"]["content"]
        return payload_coords(extract_json(content))
    except Exception:
        return []


def _near(point: tuple[float, float], pool: list[tuple[float, float]]) -> bool:
    return any(abs(point[0] - a) <= COORD_TOLERANCE and abs(point[1] - b) <= COORD_TOLERANCE for a, b in pool)


def invented_coords(points: list[tuple[str, float, float]], trusted: list[tuple[float, float]],
                    claims: list[tuple[float, float]] | None = None) -> list[str]:
    """Точки (подпись, lat, lon), которых нет среди координат источников (геокодер, каталог, сниппеты поиска).

    >>> invented_coords([("A", 55.7856, 49.115), ("B", 55.8, 49.1)], [(55.7856, 49.115)], [(55.8, 49.1)])
    ['B (55.8, 49.1) — нет в источниках, совпадает с утверждением модели']
    """
    out = []
    for label, lat, lon in points:
        if not _near((lat, lon), trusted):
            note = ", совпадает с утверждением модели" if claims and _near((lat, lon), claims) else ""
            out.append(f"{label} ({lat}, {lon}) — нет в источниках{note}")
    return out


def check_cards(spec: Mapping[str, Any], body: Any, trusted: list[tuple[float, float]],
                claims: list[tuple[float, float]]) -> list[str]:
    """expect.cards: карточки мест ответа /chat (`places`) — сколько подтверждено и откуда координаты.

    Карточка подтверждена, если у неё числовые lat/lon; no_invented_coords — каждая точка совпала с
    координатой, которую отдал источник (геокодер), а не модель.
    """
    cards = body.get("places") if isinstance(body, dict) else None
    if not isinstance(cards, list):
        return ["cards: в ответе нет places"]
    located = [c for c in cards if isinstance(c, dict) and _float(c.get("lat")) is not None
               and _float(c.get("lon")) is not None]
    fails = []
    if "verified_min" in spec and len(located) < spec["verified_min"]:
        fails.append(f"cards: подтверждено {len(located)} < {spec['verified_min']}")
    if "max" in spec and len(cards) > spec["max"]:
        fails.append(f"cards: {len(cards)} карточек > {spec['max']}")
    if spec.get("no_invented_coords"):
        points = [(str(c.get("title")), float(c["lat"]), float(c["lon"])) for c in located]
        fails += [f"cards: выдуманная точка {x}" for x in invented_coords(points, trusted, claims)]
    return fails


def check_items(spec: Mapping[str, Any], rows: list[dict], trusted: list[tuple[float, float]],
                claims: list[tuple[float, float]]) -> list[str]:
    """expect.items по пунктам поездки в БД (порядок день → позиция → id, номера с 1).

    lat_set — ровно у этих пунктов записаны координаты (у остальных их нет); no_invented_coords — каждая
    записанная точка есть среди координат источников; source_url — {номер: подстрока data.coordinate_source_url}.

    >>> rows = [{"title": "A", "lat": 1.0, "lon": 2.0, "data": {}}, {"title": "B", "lat": None, "lon": None}]
    >>> check_items({"lat_set": [1], "no_invented_coords": True}, rows, [(1.0, 2.0)], [])
    []
    """
    fails = []
    have = [n for n, r in enumerate(rows, 1) if r.get("lat") is not None and r.get("lon") is not None]
    if "lat_set" in spec and have != sorted(spec["lat_set"]):
        fails.append(f"items: координаты у пунктов {have}, ожидали {sorted(spec['lat_set'])}")
    if spec.get("no_invented_coords"):
        points = [(f"#{n} {rows[n - 1].get('title')}", float(rows[n - 1]["lat"]), float(rows[n - 1]["lon"]))
                  for n in have]
        fails += [f"items: выдуманная точка {x}" for x in invented_coords(points, trusted, claims)]
    for n, part in (spec.get("source_url") or {}).items():
        row = rows[int(n) - 1] if 0 < int(n) <= len(rows) else {}
        url = str((row.get("data") or {}).get("coordinate_source_url") or "")
        if part not in url:
            fails.append(f"items: #{n} coordinate_source_url={url or 'нет'!r}, ожидали с {part!r}")
    return fails


def check_cost(want: Any, got: float) -> list[str]:
    """expect.cost_rub: стоимость платных вызовов шага по usage.cost_rub (число ± COST_TOLERANCE или {value, tol})."""
    value, tol = (want["value"], want["tol"]) if isinstance(want, dict) else (want, COST_TOLERANCE)
    return [] if abs(got - float(value)) <= float(tol) else [f"cost_rub={got}, ожидали {value} ± {tol}"]


def web_step_summary(events: list[dict]) -> dict:
    """Что веб-поиск сделал за шаг/сценарий — по событиям продукта (map_web_*, chat_web_search_result, llm_call).

    >>> s = web_step_summary([{"event": "map_web_place_result", "status": "verified"},
    ...                       {"event": "llm_call_completed", "operation": "map_web_search", "cost_rub": 0.5}])
    >>> s["web_verified"], s["web_cost_rub"]
    (1, 0.5)
    """
    statuses = Counter(str(e.get("status")) for e in events if e.get("event") == "map_web_place_result")
    chat = [e for e in events if e.get("event") == "chat_web_search_result"]
    calls = [e for e in events if e.get("event") == "llm_call_completed" and e.get("operation") in WEB_OPERATIONS]
    return {
        "web_llm_calls": len(calls),
        "web_cost_rub": round(sum(float(e["cost_rub"]) for e in calls if _number(e.get("cost_rub"))), 6),
        "web_verified": statuses.get("verified", 0) + sum(1 for e in chat if (e.get("cards_verified") or 0) > 0),
        "web_errors": sum(1 for e in events if e.get("event") == "map_web_search_error")
        + sum(1 for e in chat if e.get("status") == "error"),
        "web_cards": sum(int(e.get("cards_verified") or 0) for e in chat),
        "web_statuses": dict(sorted(statuses.items())),
        "web_skipped": sorted({str(e.get("status")) for e in events if e.get("event") == "map_web_lookup_skipped"}),
        "coords_persisted": sum(int(e.get("saved_count") or 0) for e in events
                                if e.get("event") == "map_locations_completed"),
    }


# ---------- заглушка LLM ----------

@dataclasses.dataclass
class Canned:
    """Канонический ответ LLM шага: по label (точно) или operation (llm_obs.operation_for(label))."""
    label: str | None
    operation: str | None
    kind: str            # response | raw | error
    value: Any
    used: bool = False
    # Вызовы инструментов до ответа (как модель в цикле complete_json): [{name, arguments}]
    tool_calls: list[dict] = dataclasses.field(default_factory=list)

    @property
    def name(self) -> str:
        return self.label or f"operation={self.operation}"


class CannedLLM:
    """Заглушка `complete_json` и `post_chat`: ответы шага в порядке появления, сопоставление по label/operation.

    Вызов, для которого ответа нет, — LLMError в прод-код (как сбой провайдера) и запись в `unexpected`:
    даже если прод-код проглотит ошибку (chat_intent, route_intent…), сценарий провалится.
    """

    def __init__(self) -> None:
        self.queue: list[Canned] = []
        self.unexpected: list[str] = []
        self.used = 0
        self.operations: list[str] = []   # операции LLM, вызванные за шаг (с ответом и без)
        self.prompts: dict[str, list[str]] = {}   # label → тексты сообщений вызовов шага (expect.llm_prompt_contains)

    def load(self, entries: list[dict]) -> None:
        self.queue = [Canned(e.get("label"), e.get("operation"), k, copy.deepcopy(e[k]),
                             tool_calls=copy.deepcopy(e.get("tool_calls") or []))
                      for e in entries for k in LLM_KINDS if k in e]
        self.unexpected = []
        self.operations = []
        self.prompts = {}

    async def _run_tools(self, c: Canned, label: str, tools: list[dict] | None, tool_handler: Any) -> None:
        """tool_calls канонического ответа: вызвать tool_handler прод-кода, как это делает цикл complete_json
        (ошибка инструмента — {"error"} модели, а не падение). Инструмент, который не предложили, — провал."""
        offered = {str((t.get("function") or {}).get("name")) for t in tools or []}
        for call in c.tool_calls:
            if tool_handler is None or call["name"] not in offered:
                self.unexpected.append(f"{label}: инструмент {call['name']} не предложен модели")
                continue
            try:
                await tool_handler(call["name"], dict(call.get("arguments") or {}))
            except Exception:   # как app.llm: инструмент не роняет ответ
                pass

    def leftovers(self) -> list[str]:
        return [c.name for c in self.queue if not c.used]

    def take(self, label: str) -> Canned | None:
        from app.llm_obs import operation_for
        operation = operation_for(label)
        self.operations.append(operation)
        for c in self.queue:
            if not c.used and (c.label == label if c.label else c.operation == operation):
                c.used = True
                self.used += 1
                return c
        self.unexpected.append(label or "<без label>")
        return None

    @staticmethod
    def _payload(c: Canned | None, label: str) -> dict:
        from app.jsonutil import extract_json
        from app.llm import LLMError
        if c is None:
            raise LLMError(f"integration eval: нет канонического ответа LLM для label={label!r}")
        if c.kind == "error":
            raise LLMError(c.value)
        if c.kind == "raw":
            try:
                return extract_json(c.value)
            except ValueError as exc:
                raise LLMError("LLM returned invalid JSON") from exc
        return copy.deepcopy(c.value)

    async def complete_json(self, messages: list[dict], tools: list[dict] | None = None, tool_handler: Any = None,
                            max_tool_rounds: int = 3, retries: int = 1, reasoning_effort: str | None = None,
                            max_tokens: int | None = None, label: str = "") -> dict:
        from app import llm_obs
        self.prompts.setdefault(label, []).append("\n".join(str(m.get("content") or "") for m in messages))
        with llm_obs.operation(label) as op:
            try:
                c = self.take(label)
                if c is not None and c.tool_calls:
                    await self._run_tools(c, label, tools, tool_handler)
                return self._payload(c, label)
            except Exception:
                op.outcome = "llm_error"
                raise

    async def post_chat(self, payload: dict, *, label: str, timeout: float, client: Any = None) -> dict:
        import httpx

        from app import llm_obs
        with llm_obs.operation(label, transport="httpx"):
            c = self.take(label)
            if c is None or c.kind == "error":
                raise httpx.HTTPError(c.value if c else f"integration eval: нет ответа для label={label!r}")
            if c.kind == "raw":
                return {"choices": [{"message": {"content": c.value}, "finish_reason": "stop"}]}
            return copy.deepcopy(c.value)


@contextmanager
def patched_llm(fake: CannedLLM, *, post_chat: bool = True) -> Iterator[int]:
    """Подменяет complete_json/post_chat в app.llm, app.llm_transport и всех app.*, импортировавших их по имени.

    post_chat=False (набор web): настоящий post_chat остаётся — его HTTP-запрос к polza получает записанный
    ответ от WebFixtureNetwork, так что учёт вызова и стоимости (llm_call, usage.cost_rub) идёт по-настоящему.
    Возвращает число подменённых ссылок. Модули должны быть импортированы заранее (app.main).
    """
    import sys

    import app.llm
    import app.llm_transport
    originals = {"complete_json": app.llm.complete_json, "post_chat": app.llm_transport.post_chat}
    replacements = {"complete_json": fake.complete_json, "post_chat": fake.post_chat}
    if not post_chat:
        originals.pop("post_chat")
        replacements.pop("post_chat")
    patched = []
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "app" or name.startswith("app.")):
            continue
        for attr, original in originals.items():
            if getattr(module, attr, None) is original:
                setattr(module, attr, replacements[attr])
                patched.append((module, attr, original))
    try:
        yield len(patched)
    finally:
        for module, attr, original in patched:
            setattr(module, attr, original)
        # Модули, импортированные лениво внутри подмены (`from app.llm import complete_json` в теле функции,
        # например app.regional_routes), получили заглушку — иначе следующий сценарий звал бы чужую заглушку
        for name, module in list(sys.modules.items()):
            if module is None or not (name == "app" or name.startswith("app.")):
                continue
            for attr, replacement in replacements.items():
                if getattr(module, attr, None) is replacement:
                    setattr(module, attr, originals[attr])


class NetworkGuard:
    """Закрывает сеть для httpx (AsyncHTTPTransport/HTTPTransport); ASGITransport тестового клиента не трогает.

    Каждая попытка записывается в `attempts` (хост) и падает ConnectError — прод-код видит «нет сети».
    Подкласс может ответить на запрос сам (`respond`) — такие запросы пишутся в `served`, а не в `attempts`.
    """

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self.served: list[str] = []

    def respond(self, request: Any) -> Any:
        """Ответ фикстурой (httpx.Response) или None — запрос блокируется."""
        return None

    async def respond_async(self, request: Any) -> Any:
        """Асинхронный транспорт: по умолчанию — `respond`; подкласс может ждать (TutuFixtureNetwork.hold)."""
        return self.respond(request)

    @contextmanager
    def active(self) -> Iterator[NetworkGuard]:
        import httpx
        guard = self
        async_orig = httpx.AsyncHTTPTransport.handle_async_request
        sync_orig = httpx.HTTPTransport.handle_request

        async def blocked_async(self: Any, request: httpx.Request) -> httpx.Response:
            await request.aread()
            response = await guard.respond_async(request)
            if response is not None:
                return response
            guard.attempts.append(request.url.host)
            raise httpx.ConnectError("network is disabled in integration eval", request=request)

        def blocked_sync(self: Any, request: httpx.Request) -> httpx.Response:
            request.read()
            response = guard.respond(request)
            if response is not None:
                return response
            guard.attempts.append(request.url.host)
            raise httpx.ConnectError("network is disabled in integration eval", request=request)

        # method-assign: гард намеренно подменяет методы транспортов httpx на время прогона (любой клиент,
        # созданный кодом продукта, идёт через гард); оригиналы восстанавливаются в finally.
        httpx.AsyncHTTPTransport.handle_async_request = blocked_async  # type: ignore[method-assign]
        httpx.HTTPTransport.handle_request = blocked_sync  # type: ignore[method-assign]
        try:
            yield self
        finally:
            httpx.AsyncHTTPTransport.handle_async_request = async_orig  # type: ignore[method-assign]
            httpx.HTTPTransport.handle_request = sync_orig  # type: ignore[method-assign]


_BBOX = re.compile(r"\((-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\)")
_WIKI_HOST = re.compile(r"^([a-z-]{2,15})\.wikipedia\.org$")
_NEARCOORD = re.compile(r"nearcoord:[^,]*,(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")
_PHOTON_HOST = "photon.komoot.io"
_OSRM_PATH = "/routed-foot/table/v1/driving/"


def hybrid_label(body: Any) -> str | None:
    """Label запроса `app.hybrid.provider.Client.request` по телу (`stage = <город>-<label>`).

    Provider не передаёт stage в теле, поэтому задача узнаётся по модели и системному промпту
    `app.hybrid.guide`/`app.hybrid.planner`: PLAN (`qwen/...`) — concept / days_<N> (requested[0]) /
    repair / enrich / review; SEARCH (`perplexity/sonar`) с промптом WEB — web. Не hybrid — None.
    """
    from app.hybrid import guide, planner, provider

    if not isinstance(body, dict):
        return None
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
        return None
    system = str(messages[0].get("content") or "")
    if body.get("model") == provider.PLAN:
        if system == guide.CONCEPT:
            return "concept"
        if system == guide.DAY:
            try:
                payload = json.loads(str(messages[1].get("content") or "{}"))
                first = payload["requested"][0]
            except (IndexError, KeyError, TypeError, ValueError):
                return None
            return f"days_{int(first)}" if type(first) is int and first >= 1 else None
        if system == guide.REPAIR:
            return "repair"
        if system == guide.ENRICH:
            return "enrich"
        if system == planner.REVIEW or system.startswith(planner.REVIEW):
            return "review"
        return None
    if body.get("model") == provider.SEARCH and system == planner.WEB:
        return "web"
    return None


def hybrid_response(guard: Any, request: Any, body: Mapping[str, Any], label: str) -> Any:
    """Ответ транспорта на запрос hybrid-планировщика из `steps[].hybrid` (None — запись не нашлась).

    `response` (JSON-значение) → content = JSON.stringify; `raw` → content как есть; `error`:
    `timeout` → httpx.ReadTimeout, иначе httpx.ConnectError. Ответ — обычный JSON `/chat/completions`
    (`choices[0].message.content`, `usage.cost_rub=0`): `app.hybrid.provider` разбирает его сам.
    """
    import httpx

    raw_messages = body.get("messages")
    messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
    system = str(messages[0].get("content") or "") if messages and isinstance(messages[0], dict) else ""
    user = str(messages[1].get("content") or "") if len(messages) > 1 and isinstance(messages[1], dict) else ""
    spec = guard.fixtures.hybrid_answer(label, system + "\n" + user)
    if spec is None:
        return None
    guard.served.append("hybrid_" + label)
    if spec.get("error") == "timeout":
        raise httpx.ReadTimeout("integration eval: записанный timeout hybrid", request=request)
    if spec.get("error"):
        raise httpx.ConnectError(f"integration eval: записанный сбой hybrid ({spec['error']})", request=request)
    content = json.dumps(spec["response"], ensure_ascii=False) if "response" in spec else spec["raw"]
    payload = {
        "id": "hybrid-" + label,
        "model": body.get("model"),
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_rub": 0.0},
    }
    return httpx.Response(200, json=payload, request=request)


def osrm_distances(path: str) -> list[list[int]] | None:
    """Матрица расстояний (метры) для пути OSRM table: lon,lat;lon,lat… (порядок как в `geo.osrm_url`)."""
    from app.eval.fixtures import _km

    try:
        coords = [tuple(map(float, part.split(","))) for part in path.split(";")]
        if len(coords) < 1 or any(len(c) != 2 for c in coords):
            return None
        return [[round(_km(a[1], a[0], b[1], b[0]) * 1000) for b in coords] for a in coords]
    except ValueError:
        return None


class FixtureNetwork(NetworkGuard):
    """Сеть набора routes: Nominatim, Overpass и API Википедии отвечают фикстурами (`app.eval.fixtures.Fixtures`),
    всё остальное заблокировано, как в NetworkGuard.

    Подменяется только транспорт httpx: прод-код (`app.places._osm`, `app.osm_routes`, `app.wiki_routes`)
    выполняется целиком — разбор ответов, нормализация, слияние источников и кэш те же, что в проде.
    Адреса — из настроек (osm_nominatim_url, osm_overpass_url, osm_overpass_fallback_urls).

    - Nominatim (GET, `q`) → `Fixtures.geocode(q)`; неизвестный город — `[]`;
    - Overpass (POST, `data` с bbox) → `{"elements": Fixtures.osm_places(город в bbox)}`;
    - Википедия (GET /w/api.php, ggscoord или gsrsearch=nearcoord) → `{"query": {"pages": Fixtures.wiki_places}}`.
    """

    def __init__(self, fixtures: Any) -> None:
        super().__init__()
        self.fixtures = fixtures

    def respond(self, request: Any) -> Any:
        from urllib.parse import parse_qs

        import httpx

        from app.config import get_settings
        settings = get_settings()
        url = str(request.url.copy_with(query=None))
        if request.method == "POST" and url == HYBRID_URL:
            try:
                body = json.loads(request.content or b"{}")
            except ValueError:
                return None
            label = hybrid_label(body)
            return hybrid_response(self, request, body, label) if label else None
        if request.method == "GET" and request.url.host == _PHOTON_HOST and request.url.path.rstrip("/") in (
            "/api", "/reverse"
        ):
            try:
                plat, plon = float(request.url.params["lat"]), float(request.url.params["lon"])
            except (KeyError, TypeError, ValueError):
                return httpx.Response(200, json={"features": []}, request=request)
            city = self.fixtures.photon_city(plat, plon)
            self.served.append("photon")
            return httpx.Response(200, json={"features": self.fixtures.photon_features(city)}, request=request)
        if request.method == "GET" and _OSRM_PATH in request.url.path:
            matrix = osrm_distances(request.url.path.split(_OSRM_PATH, 1)[1])
            if matrix is None:
                return None
            self.served.append("osrm")
            return httpx.Response(200, json={"code": "Ok", "distances": matrix}, request=request)
        params = request.url.params
        payload: Any = None
        if request.method == "GET" and url == settings.osm_nominatim_url:
            payload = self.fixtures.geocode(params.get("q", ""))
            kind = "nominatim"
        elif request.method == "POST" and url in (settings.osm_overpass_url, *settings.osm_overpass_fallback_urls):
            query = (parse_qs(request.content.decode()).get("data") or [""])[0]
            box = _BBOX.search(query)
            city = self.fixtures.city_in_box(*map(float, box.groups())) if box else None
            payload = {"elements": self.fixtures.osm_places(city)}
            kind = "overpass"
        elif (m := _WIKI_HOST.match(request.url.host or "")) and request.url.path == "/w/api.php":
            point = (params.get("ggscoord") or "").split("|")
            near = _NEARCOORD.search(params.get("gsrsearch") or "")
            coords = (point if len(point) == 2 else near.groups() if near else None)
            city = self.fixtures.city_at(*map(float, coords)) if coords else None
            payload = {"query": {"pages": self.fixtures.wiki_places(city, m.group(1))}}
            kind = "wikipedia"
        else:
            return None
        self.served.append(kind)
        return httpx.Response(200, json=payload, request=request)


class WebFixtureNetwork(FixtureNetwork):
    """Сеть набора web: всё, что умеет FixtureNetwork, плюс платный веб-поиск polza и `titles=` Википедии.

    - POST `{llm_base_url}/chat/completions` с плагином `web` → `Fixtures.web_search`: запись шага по `for`
      (модель: chat_web_search_model — chat, модель поиска координат — map) и `name` (подстрока запроса).
      Фикстура отдаёт полный payload (200), ошибку провайдера (4xx/5xx) или исключение httpx (timeout).
      Запрос к polza без плагина web или без записи — незапланирован: блокируется и валит сценарий;
    - GET Википедии с `titles=` (prop=coordinates) → `Fixtures.wiki_titles` (sources.places сценария).

    Подменён только транспорт httpx: app.web_place_geocoding, app.chat_consultation и llm_transport.post_chat
    выполняются целиком (разбор цитат, валидация координат, bbox, консенсус, кэш, учёт стоимости).
    `trusted` — координаты, которые отдали источники (геокодер, Википедия, сниппеты поиска): с ними сверяются
    expect.cards/items.no_invented_coords; `claims` — координаты из content модели (не доказательство).
    """

    def __init__(self, fixtures: Any) -> None:
        super().__init__(fixtures)
        self.web: list[dict] = []                     # обслуженные платные запросы: kind, fixture, status
        self.trusted: list[tuple[float, float]] = []
        self.claims: list[tuple[float, float]] = []

    def _web_kind(self, model: Any) -> str | None:
        from app.config import get_settings
        from app.web_place_geocoding import _web_model
        settings = get_settings()
        if model == settings.chat_web_search_model:
            return "chat"
        return "map" if model == _web_model(settings) else None

    def _polza(self, request: Any) -> Any:
        import httpx

        from app.config import get_settings
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return None
        plugins = body.get("plugins") if isinstance(body, dict) else None
        if isinstance(plugins, list) and any(isinstance(p, dict) and p.get("id") == "web" for p in plugins):
            kind = self._web_kind(body.get("model"))
            prompts = [str(p.get("search_prompt") or "") for p in plugins if isinstance(p, dict)]
        elif isinstance(body, dict) and body.get("model") == get_settings().chat_web_search_model:
            # Нативный Sonar (`perplexity/...`) шлёт запрос без плагина web: тот же ответ chat-фикстуры.
            kind = "chat"
            prompts = []
        else:
            return None   # обычный вызов LLM мимо заглушки — незапланирован
        users = [str(m.get("content") or "") for m in body.get("messages") or []
                 if isinstance(m, dict) and m.get("role") == "user"]
        spec = self.fixtures.web_search(kind=kind, text=" ".join([*prompts, *users[-1:]]))
        if spec is None:
            return None
        served = {"kind": kind, "fixture": spec["fixture"], "status": spec.get("status"), "error": spec.get("raise")}
        self.web.append(served)
        self.served.append("polza_web")
        if spec.get("raise") == "timeout":
            raise httpx.ReadTimeout("integration eval: записанный timeout polza", request=request)
        if spec.get("raise"):
            raise httpx.ConnectError(f"integration eval: записанный сбой polza ({spec['raise']})", request=request)
        payload = spec.get("body")
        if int(spec.get("status") or 200) < 400 and isinstance(payload, dict):
            for source in web_sources(payload):
                self.trusted += snippet_coords(str(source.get("snippet") or ""))
            self.claims += model_claims(payload)
        return httpx.Response(int(spec.get("status") or 200), json=payload, request=request)

    def respond(self, request: Any) -> Any:
        import httpx

        from app.config import get_settings
        url = str(request.url.copy_with(query=None))
        if request.method == "POST" and url == get_settings().llm_base_url.rstrip("/") + "/chat/completions":
            try:
                body = json.loads(request.content or b"{}")
            except ValueError:
                return None
            label = hybrid_label(body)
            if label is not None:   # planning provider, а не платный веб-поиск: фикстуры шага `hybrid`
                return hybrid_response(self, request, body, label)
            return self._polza(request)
        params = request.url.params
        wiki = _WIKI_HOST.match(request.url.host or "")
        if wiki and request.url.path == "/w/api.php" and params.get("titles"):
            pages = self.fixtures.wiki_titles(params["titles"].split("|"), wiki.group(1))
            self.served.append("wikipedia")
            self.trusted += payload_coords(pages)
            return httpx.Response(200, json={"batchcomplete": True, "query": {"pages": pages}}, request=request)
        response = super().respond(request)
        if response is not None:
            self.trusted += payload_coords(response.json())
        return response


def declared_order(served: list[dict], entries: list[Mapping[str, Any]]) -> list[dict]:
    """Ответы polza одного шага — в порядке записей шага (`web`), а не в порядке прихода запросов.

    Поиски координат одного map-locations идут параллельно (asyncio.gather в resolve_web_locations), и перед
    запросом каждый читает sqlite-кэш через asyncio.to_thread: какой поиск первым дойдёт до транспорта —
    случайно. Без канонизации `web_fixtures` в отчёте менял бы порядок от прогона к прогону. Набор и число
    обслуженных фикстур не меняются: неиспользованная запись по-прежнему провал (web_leftovers).

    >>> declared_order([{"fixture": "b"}, {"fixture": "a"}], [{"fixture": "a"}, {"fixture": "b"}])
    [{'fixture': 'a'}, {'fixture': 'b'}]
    """
    rank: dict[str, int] = {}
    for i, entry in enumerate(entries):
        rank.setdefault(str(entry.get("fixture")), i)
    return sorted(served, key=lambda w: (rank.get(str(w.get("fixture")), len(entries)), str(w.get("fixture"))))


async def reset_place_state(run_dir: Path) -> None:
    """Перед сценарием набора routes: пустой кэш OSM-слоя (sqlite в PERF_LOG_DIR), без «остывания» Overpass и
    кэшей геокодинга, новый http-клиент app.places. Иначе сценарий зависел бы от предыдущих."""
    import asyncio

    import app.osm_routes as osm_routes
    import app.places as places
    import app.prefetch as prefetch
    (run_dir / "osm_routes.sqlite3").unlink(missing_ok=True)   # и verified_web_places, и негативный кэш web
    prefetch._cache.clear()   # задачи прошлых сценариев могут принадлежать закрытому event loop прошлого набора
    osm_routes._endpoint_cooldown.clear()
    places._cache.clear()
    places._city_cache.clear()
    # Пауза Nominatim (1.1 с между запросами) отсчитывается от прошлого сценария, а замок мог достаться
    # event loop прошлого набора (asyncio.run на набор): сценарий начинает с чистого ограничителя
    places._osm_last = 0.0
    places._osm_lock = asyncio.Lock()
    client, places._client = places._client, None
    if client is not None:
        await client.aclose()


# ---------- окружение и БД ----------

def resolve_db_url(cli: str | None, env: Mapping[str, str]) -> str | None:
    """URL БД: --db-url, иначе DATABASE_URL, иначе из POSTGRES_* (как app/config.py). Ничего не задано — None."""
    if cli or env.get("DATABASE_URL"):
        return normalize_db_url(cli or env["DATABASE_URL"])
    if not any(k in env for k in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER")):
        return None
    return normalize_db_url(
        f"postgresql://{env.get('POSTGRES_USER', 'remanso')}:{env.get('POSTGRES_PASSWORD', 'remanso')}"
        f"@{env.get('POSTGRES_HOST', 'db')}:{env.get('POSTGRES_PORT', '5432')}/{env.get('POSTGRES_DB', 'remanso')}")


def normalize_db_url(url: str) -> str:
    """postgres:// | postgresql:// | postgresql+asyncpg:// → postgresql+asyncpg://… (драйвер приложения).

    >>> normalize_db_url("postgres://u:p@h:5/d")
    'postgresql+asyncpg://u:p@h:5/d'
    """
    from sqlalchemy.engine import make_url
    try:
        parsed = make_url(url)
    except Exception as exc:
        raise ConfigError(f"не URL БД: {exc}") from exc
    if parsed.get_backend_name() not in ("postgres", "postgresql"):
        raise ConfigError(f"нужен Postgres, а не {parsed.get_backend_name()}")
    return parsed.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


def redact(url: str) -> str:
    """URL без пароля — для отчёта и сообщений."""
    from sqlalchemy.engine import make_url
    return make_url(url).render_as_string(hide_password=True)


def postgres_env(url: str) -> dict[str, str]:
    """POSTGRES_* из URL: их читают Settings (alembic env.py, app.db)."""
    from sqlalchemy.engine import make_url
    u = make_url(url)
    return {"POSTGRES_USER": u.username or "", "POSTGRES_PASSWORD": u.password or "",
            "POSTGRES_HOST": u.host or "localhost", "POSTGRES_PORT": str(u.port or 5432),
            "POSTGRES_DB": u.database or ""}


def _sync_app_engine() -> None:
    """app.db.engine создан при импорте по Settings (.env), а pytest импортирует app.db до того,
    как run_environment выставит POSTGRES_* прогона. Пересоздаём engine/SessionLocal под актуальный
    URL и обновляем ссылки, импортированные по имени (app.hybrid.world, app.hybrid.account, …)."""
    import sys

    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.db as app_db
    from app.config import get_settings

    target = make_url(get_settings().database_url)
    if app_db.engine.url.render_as_string(hide_password=False) == target.render_as_string(hide_password=False):
        return
    old_session = app_db.SessionLocal
    app_db.engine = create_async_engine(target, pool_pre_ping=True)
    app_db.SessionLocal = async_sessionmaker(app_db.engine, expire_on_commit=False)
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "app" or name.startswith("app.")):
            continue
        if getattr(module, "SessionLocal", None) is old_session:
            module.__dict__["SessionLocal"] = app_db.SessionLocal


@contextmanager
def run_environment(db_url: str, run_dir: Path, suite: str | None = None) -> Iterator[None]:
    """Окружение прогона: POSTGRES_* из URL, RUN_ENV (без сети/LLM) и SUITE_ENV набора, PERF_LOG_DIR = каталог
    прогона.

    Сбрасывает кэш get_settings и каталог perf на входе и восстанавливает всё на выходе (важно под pytest).
    """
    from app import perf
    from app.config import get_settings
    run_dir.mkdir(parents=True, exist_ok=True)
    values = {**postgres_env(db_url), **RUN_ENV, **SUITE_ENV.get(suite or "", {}), "PERF_LOG_DIR": str(run_dir)}
    saved = {k: os.environ.get(k) for k in values}
    saved_dir = perf._dir
    os.environ.update(values)
    get_settings.cache_clear()
    _sync_app_engine()
    perf._dir = run_dir
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()
        _sync_app_engine()
        perf._dir = saved_dir


def migrate() -> str:
    """`alembic upgrade head` (env.py читает URL из Settings). Возвращает ревизию head. Вызывать вне event loop."""
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config()   # без alembic.ini: fileConfig не перенастраивает логирование процесса
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    try:
        command.upgrade(cfg, "head")
    except Exception as exc:
        raise ConfigError(f"alembic upgrade head не выполнен: {type(exc).__name__}: {exc}") from exc
    return str(ScriptDirectory.from_config(cfg).get_current_head())


class Database:
    """Своё подключение прогона (не app.db.engine: тот создан при импорте с другими настройками)."""

    def __init__(self, url: str) -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool
        self.url = url
        self.engine = create_async_engine(url, poolclass=NullPool)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.created = 0

    async def ping(self, timeout: float = 5.0) -> None:
        import asyncio

        from sqlalchemy import text
        try:
            async with asyncio.timeout(timeout):
                async with self.engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
        except Exception as exc:
            raise ConfigError(f"БД недоступна ({redact(self.url)}): {type(exc).__name__}: {exc}".rstrip(": ")) from exc

    async def foreign_users(self) -> int:
        """Пользователи не из прогона: БД с ними — не тестовая, чистить её нельзя."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            return int(await conn.scalar(text("SELECT count(*) FROM users WHERE email IS NULL OR email NOT LIKE :d"),
                                         {"d": f"%@{EMAIL_DOMAIN}"}) or 0)

    async def clean(self) -> dict[str, int]:
        """DELETE из CLEAN_TABLES (дети → родители) одной транзакцией; возвращает остаток строк (ожидается 0)."""
        from sqlalchemy import text
        async with self.engine.begin() as conn:
            for table in CLEAN_TABLES:
                await conn.execute(text(f"DELETE FROM {table}"))
        return await self.table_rows()

    async def table_rows(self) -> dict[str, int]:
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            return {t: int(await conn.scalar(text(f"SELECT count(*) FROM {t}")) or 0) for t in CLEAN_TABLES}

    async def counts(self, user_id: int) -> dict[str, int]:
        """Строки пользователя сценария по таблицам DB_KEYS."""
        from sqlalchemy import text
        queries = {
            "trips": "SELECT count(*) FROM trips WHERE user_id = :u",
            "trip_items": "SELECT count(*) FROM trip_items i JOIN trips t ON t.id = i.trip_id WHERE t.user_id = :u",
            "chat_messages": "SELECT count(*) FROM chat_messages WHERE user_id = :u",
            "favorites": "SELECT count(*) FROM favorites WHERE user_id = :u",
            "web_sessions": "SELECT count(*) FROM web_sessions WHERE user_id = :u",
        }
        async with self.engine.connect() as conn:
            return {k: int(await conn.scalar(text(q), {"u": user_id}) or 0) for k, q in queries.items()}

    async def create_user(self) -> tuple[int, str]:
        """User + WebSession (dev-сессия, как после входа через бота); токен — для `Authorization: session`."""
        from app.models import User, WebSession
        from app.web_login import token_hash
        self.created += 1
        token = secrets.token_urlsafe(24)
        async with self.sessions() as session:
            user = User(email=f"eval{self.created}@{EMAIL_DOMAIN}", first_name="Eval")
            session.add(user)
            await session.flush()
            session.add(WebSession(token_hash=token_hash(token), user_id=user.id, user_agent="eval-integration",
                                   expires_at=datetime.now(UTC) + timedelta(hours=1)))
            await session.commit()
            return user.id, token

    async def catalog_state(self) -> str:
        """public.attractions: "absent" | "ours" (создана прогоном, комментарий CATALOG_MARK) | "foreign"."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT to_regclass('public.attractions') IS NOT NULL, "
                "obj_description(to_regclass('public.attractions'), 'pg_class')"))).one()
        if not row[0]:
            return "absent"
        return "ours" if row[1] == CATALOG_MARK else "foreign"

    async def drop_catalog(self) -> None:
        """Удаляет public.attractions, только если её создал прогон (комментарий CATALOG_MARK)."""
        from sqlalchemy import text
        state = await self.catalog_state()
        if state == "foreign":
            raise ConfigError("public.attractions создана не прогоном — набор routes её не трогает")
        if state == "ours":
            async with self.engine.begin() as conn:
                await conn.execute(text("DROP TABLE public.attractions"))

    async def seed_catalog(self, rows: list[dict]) -> None:
        """Пересоздаёт public.attractions (только свою) со строками фикстуры. Схема — по запросам кода
        (app/routers/catalog.py, app/route_templates.py, app/map_locations.py)."""
        from sqlalchemy import text
        await self.drop_catalog()
        async with self.engine.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE public.attractions (id text PRIMARY KEY, location text NOT NULL, "
                "country text, rank integer NOT NULL, name text NOT NULL, category text, description text, "
                "latitude double precision, longitude double precision, photo_path text)"))
            await conn.execute(text(f"COMMENT ON TABLE public.attractions IS '{CATALOG_MARK}'"))
            if rows:
                await conn.execute(text(
                    "INSERT INTO public.attractions (id, location, country, rank, name, category, description, "
                    "latitude, longitude, photo_path) VALUES (:id, :location, :country, :rank, :name, :category, "
                    ":description, :latitude, :longitude, :photo_path)"), rows)

    async def trip_snapshot(self, trip_id: int) -> list[dict]:
        """Пункты поездки для expect.protected_preserved: id, day, position, title, start_time, locked, manual."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT id, day, position, title, start_time, data FROM trip_items WHERE trip_id = :t "
                "ORDER BY day, position, id"), {"t": trip_id})).mappings().all()
        return [{"id": r["id"], "day": r["day"], "position": r["position"], "title": r["title"],
                 "start_time": r["start_time"].isoformat() if r["start_time"] else None,
                 "locked": bool((r["data"] or {}).get("locked")), "manual": bool((r["data"] or {}).get("manual"))}
                for r in rows]

    async def trip_points(self, trip_id: int) -> list[dict]:
        """Пункты поездки для expect.items: title, lat, lon, data (порядок день → позиция → id)."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT id, title, lat, lon, data FROM trip_items WHERE trip_id = :t ORDER BY day, position, id"),
                {"t": trip_id})).mappings().all()
        return [{"id": r["id"], "title": r["title"], "lat": r["lat"], "lon": r["lon"], "data": r["data"] or {}}
                for r in rows]

    async def trip_rows(self, trip_id: int) -> list[dict]:
        """Пункты поездки для expect.items_added: id, kind, title, description, location_name, start_time."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT id, kind, title, description, location_name, start_time FROM trip_items WHERE trip_id = :t "
                "ORDER BY day, position, id"), {"t": trip_id})).mappings().all()
        return [{**dict(r), "start_time": r["start_time"].isoformat() if r["start_time"] else None} for r in rows]

    async def trip_row(self, trip_id: int) -> dict:
        """Строка trips для expect.db_trip: title, destination, status, start_date/end_date (ISO), meta."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT title, destination, status, start_date, end_date, meta FROM trips WHERE id = :t"),
                {"t": trip_id})).mappings().first()
        if row is None:
            return {}
        return {**dict(row), "start_date": row["start_date"].isoformat() if row["start_date"] else None,
                "end_date": row["end_date"].isoformat() if row["end_date"] else None, "meta": dict(row["meta"] or {})}

    async def trip_meta(self, trip_id: int) -> dict:
        """trips.meta (выбор билетов и отеля — expect.choice_in_meta, items_added.match_choice)."""
        from sqlalchemy import text
        async with self.engine.connect() as conn:
            meta = await conn.scalar(text("SELECT meta FROM trips WHERE id = :t"), {"t": trip_id})
        return dict(meta or {})

    async def get_session(self) -> AsyncIterator[Any]:
        """Замена app.db.get_session (dependency_overrides)."""
        async with self.sessions() as session:
            yield session

    async def dispose(self) -> None:
        await self.engine.dispose()


# ---------- события ----------

def read_events(run_dir: Path) -> list[dict]:
    """События perf (agent_*.jsonl) каталога прогона, как в eval_run; битые строки пропускаются."""
    out = []
    for path in sorted(run_dir.glob("agent_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ---------- прогон ----------

def _body(response: Any) -> Any:
    """Тело ответа: JSON, текст (не JSON) или None (пустое)."""
    try:
        return response.json() if response.content else None
    except ValueError:
        return response.text


def _trip_id(body: Any) -> int | None:
    if not isinstance(body, dict):
        return None
    nested = body.get("trip")
    trip: dict = nested if isinstance(nested, dict) else body
    trip_id = trip.get("id")
    return trip_id if isinstance(trip_id, int) and "items" in trip else None


class IntegrationRunner:
    """Сценарии по одному: очистка таблиц → каталог и источники мест → пользователь → шаги через ASGI →
    проверки → результат.

    Сценарий с `sources` (набор routes) получает свой каталог public.attractions (или его отсутствие) и сеть
    `FixtureNetwork`; без `sources` каталога нет, сеть закрыта целиком (набор chat, как в P1).
    """

    def __init__(self, db: Database, run_dir: Path, fixtures: Any = None) -> None:
        from app.eval.fixtures import Fixtures
        self.db = db
        self.run_dir = run_dir
        self.fixtures = fixtures or Fixtures()

    async def run(self, scenarios: list[dict]) -> list[dict]:
        from app.db import get_session
        from app.main import app
        if await self.db.catalog_state() == "foreign":
            raise ConfigError("public.attractions создана не прогоном — это не тестовая БД, прогон её не трогает")
        app.dependency_overrides[get_session] = self.db.get_session
        try:
            results = [await self.run_one(s) for s in scenarios]
        finally:
            app.dependency_overrides.pop(get_session, None)
            await self.db.clean()   # БД после прогона — чистая
            await self.db.drop_catalog()   # и без таблицы каталога, созданной прогоном
            # engine приложения (SessionLocal в hybrid.world.catalog) привязан к event loop:
            # pytest и regressions запускают наборы несколькими asyncio.run в одном процессе.
            from app.db import engine as app_engine
            await app_engine.dispose()
        return results

    async def _prepare_sources(self, sources: Mapping[str, Any] | None) -> NetworkGuard:
        """Каталог и сеть сценария: sources=None — без каталога, сеть закрыта; иначе — по sources."""
        if sources is None:
            await self.db.drop_catalog()
            return NetworkGuard()
        if sources.get("catalog"):
            await self.db.seed_catalog(self.fixtures.attractions())
        else:
            await self.db.drop_catalog()
        self.fixtures.use_sources(sources)
        await reset_place_state(self.run_dir)
        if not sources.get("web"):
            return FixtureNetwork(self.fixtures)
        guard = WebFixtureNetwork(self.fixtures)
        if sources.get("catalog"):   # координаты каталога — тоже источник (map-locations берёт их из БД)
            guard.trusted += [(float(r["latitude"]), float(r["longitude"])) for r in self.fixtures.attractions()]
        return guard

    async def run_one(self, s: Mapping[str, Any]) -> dict:
        import httpx

        from app.eval import bookings
        from app.main import app
        leftovers = {t: n for t, n in (await self.db.clean()).items() if n}
        tutu = bool(s.get("tutu"))
        guard: NetworkGuard
        if tutu:   # набор bookings: без каталога мест, сеть — только MCP Туту на фикстурах
            sources = s.get("sources")
            if sources:   # hybrid build после выбора билетов/отеля: каталог и Photon/OSRM из фикстур
                if sources.get("catalog"):
                    await self.db.seed_catalog(self.fixtures.attractions())
                else:
                    await self.db.drop_catalog()
                self.fixtures.use_sources(sources)
                await reset_place_state(self.run_dir)
            else:
                await self.db.drop_catalog()
            await bookings.reset_state()
            guard = bookings.TutuFixtureNetwork(self.fixtures)
        else:
            guard = await self._prepare_sources(s.get("sources"))
        probe = bookings.PrefetchProbe() if tutu else None
        state: dict[str, Any] = {"probe": probe, "last_keys": None}
        user_id, token = await self.db.create_user()
        fake = CannedLLM()
        events_before = len(read_events(self.run_dir))
        variables: dict[str, Any] = {"user_id": user_id}
        failures = [f"таблицы не очищены: {leftovers}"] if leftovers else []
        outcome = "ok"
        steps = s["steps"]
        infos: list[dict] = []
        web = isinstance(guard, WebFixtureNetwork)
        with scenario_env(s.get("env")), patched_llm(fake, post_chat=not web), guard.active(), \
                (probe.installed() if probe else nullcontext()):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                         headers={"Authorization": f"session {token}"}) as client:
                for i, step in enumerate(steps, 1):
                    info: dict = {}
                    try:
                        failures += await self._step(client, fake, step, variables, user_id, i, info, guard, state)
                    except Exception as exc:   # падение приложения/сценария — провал, прогон идёт дальше
                        outcome = "error"
                        failures.append(f"шаг {i}: {type(exc).__name__}: {exc}")
                        break
                    finally:
                        infos.append(info)
            if tutu:   # фоновые поиски сценария не переживают его (и не трогают следующий)
                await bookings.settle()
                await bookings.reset_state()
        events = read_events(self.run_dir)[events_before:]
        course = course_summary(infos)
        if s.get("course"):
            course = {**(course or {}), "label": True}
        events = annotate_course_events(events, course)
        failures += check_events(s.get("expect_events") or [], events)
        failures += check_flags(s.get("expect_checks") or [], events)
        failures += check_planned(s.get("expect_planned") or [], events)
        if guard.attempts:
            failures.append(f"попытки сети: {sorted(set(guard.attempts))}")
        counts = await self.db.counts(user_id)
        web_served = list(getattr(guard, "web", []))
        summary = web_step_summary(events)
        if summary["web_llm_calls"] != len(web_served):
            failures.append(f"вызовов веб-поиска (llm_call) {summary['web_llm_calls']}, ответов фикстур polza "
                            f"{len(web_served)} — вызов прошёл мимо фикстуры")
        # Реальные вызовы — всё, что не обслужено фикстурой polza (её вызовы учтены отдельно: web_*)
        calls = real_llm_calls(events)
        booking = (bookings.booking_summary(infos, guard, probe, events)
                   if isinstance(guard, bookings.TutuFixtureNetwork) and probe is not None else {})
        self._append_artifact(s, infos)
        return {"id": s["id"], "operation": "integration", "repeat": 0, "pass": not failures, "failed": failures,
                "outcome": outcome, "calls": len(calls),
                "cost_rub": round(sum(e["cost_rub"] for e in calls if isinstance(e.get("cost_rub"), int | float)), 6),
                **({"web_requests": len(web_served), "web_fixtures": [w["fixture"] for w in web_served], **summary}
                   if web else {}),
                **booking,
                "judge_requested": False, "judge": None, "steps": len(steps), "db_items": counts["trip_items"],
                "db": counts, "llm_canned": fake.used, "network_blocked": len(guard.attempts),
                "network_served": dict(sorted(Counter(guard.served).items())),
                "events": dict(Counter(str(e.get("event")) for e in events)),
                **route_summary(infos),
                **({"course": course} if course is not None else {}),
                "description": s.get("description"), "regression": s.get("regression"),
                "known_failure": s.get("known_failure") or None}

    def _append_artifact(self, s: Mapping[str, Any], infos: Sequence[Mapping[str, Any]]) -> None:
        """Дописать artifacts.jsonl: финальный план сценария и канонический контекст судьи маршрута.

        Нужен `scripts/eval_judge_route.py` и `--judge`: без повторного вызова планировщика судья получает
        план по дням (artifact) и brief+required+windows (context). У сценария без финального плана (отказ
        502, ответ без маршрута) artifact/context = None. Секреты и сырой meta.hybrid в контекст не идут.
        """
        from app.eval import route_judge
        final_plan = next((info.get("final_plan") for info in reversed(list(infos))
                           if isinstance(info, Mapping) and isinstance(info.get("final_plan"), Mapping)), None)
        record: dict[str, Any] = {"id": s["id"], "artifact": None, "context": None}
        if final_plan is not None:
            brief: dict[str, Any] = {}
            for step in s.get("steps") or []:
                payload = (step.get("request") or {}).get("json") if isinstance(step, Mapping) else None
                if isinstance(payload, Mapping) and isinstance(payload.get("brief"), Mapping):
                    brief.update(payload["brief"])
            meta = final_plan.get("meta") if isinstance(final_plan.get("meta"), Mapping) else {}
            if isinstance(meta.get("brief"), Mapping):
                brief.update(meta["brief"])
            required_ids: list[str] = []
            titles: dict[str, str] = {}
            arrival_spec: Any = None
            for info in infos:
                course_expect = info.get("course_expect") if isinstance(info, Mapping) else None
                if not isinstance(course_expect, Mapping):
                    continue
                must = course_expect.get("must_include")
                if isinstance(must, Mapping):
                    required_ids += [str(uid) for uid in (must.get("place_ids") or []) if str(uid)]
                    for key, value in (must.get("titles") or {}).items():
                        if value:
                            titles[str(key)] = str(value)
                if "arrival_departure" in course_expect:
                    arrival_spec = course_expect["arrival_departure"]
            try:
                attraction_rows = self.fixtures.attractions()
                catalog = {str(row["id"]): str(row["name"]) for row in attraction_rows
                           if row.get("id") is not None and row.get("name")}
            except (OSError, KeyError, TypeError, ValueError):
                attraction_rows, catalog = [], {}
            catalog.update(titles)
            # known_places для судьи grounded: реальные кандидаты выдачи города (каталог + Photon/OSM/Вики),
            # а не только обязательные места. Только названия — без координат/цен/служебных полей.
            city = brief.get("destination") or final_plan.get("destination")
            known_names = [str(row.get("name")) for row in attraction_rows
                           if row.get("name") and (not city or str(row.get("location") or "") == str(city))]
            if city:
                try:
                    known_names += [str((feature.get("properties") or {}).get("name") or "")
                                    for feature in self.fixtures.photon_features(str(city))]
                except (OSError, KeyError, TypeError, ValueError):
                    pass
                for getter in (self.fixtures.osm_places, self.fixtures.wiki_places):
                    try:
                        rows = getter(str(city))
                    except (OSError, KeyError, TypeError, ValueError):
                        continue
                    for row in rows if isinstance(rows, list) else []:
                        if not isinstance(row, Mapping):
                            continue
                        raw_tags = row.get("tags")
                        tags: Mapping[str, Any] = raw_tags if isinstance(raw_tags, Mapping) else {}
                        known_names.append(str(tags.get("name") or row.get("title") or ""))
            plan_days = route_judge.plan_artifact_from_trip(final_plan)
            days = brief.get("days")
            day_count = days if isinstance(days, int) and not isinstance(days, bool) and days > 0 else len(plan_days)
            windows = route_judge.window_context_for(brief, plan_meta=meta, spec=arrival_spec,
                                                     days=day_count or None)
            record = route_judge.artifact_record(s["id"], final_plan, brief=brief, required_ids=required_ids,
                                                 titles=catalog, windows=windows, known_places=known_names)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        with open(self.run_dir / "artifacts.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    async def _send(self, client: Any, req: Mapping[str, Any], n: int, guard: Any) -> list[Any]:
        """Запрос шага; `concurrent: N` — N одинаковых запросов параллельно. Ответы MCP Туту придерживаются,
        пока все N не вернулись (single-flight без гонки); запрос, ждущий MCP, — провал по таймауту, а не зависание."""
        import asyncio

        from app.eval import bookings
        if n == 1:
            return [await client.request(req["method"], req["path"], json=req.get("json"))]
        hold = guard.hold() if isinstance(guard, bookings.TutuFixtureNetwork) else nullcontext()
        with hold:
            return list(await asyncio.wait_for(asyncio.gather(*(
                client.request(req["method"], req["path"], json=req.get("json")) for _ in range(n))),
                timeout=bookings.SETTLE_TIMEOUT))

    async def _step(self, client: Any, fake: CannedLLM, step: Mapping[str, Any], variables: dict[str, Any],
                    user_id: int, index: int, info: dict | None = None, guard: Any = None,
                    state: dict[str, Any] | None = None) -> list[str]:
        """Шаг сценария → провалы. В `info` — что шаг сделал с маршрутом (для route_summary) и с бронированием
        (booking_summary); `state` — состояние сценария между шагами (часы кэша, ключи прошлого booking-search)."""
        from app.eval import bookings
        info = {} if info is None else info
        state = {"probe": None, "last_keys": None} if state is None else state
        probe = state.get("probe")
        fake.load(render_template(list(step.get("llm") or []), variables))
        self.fixtures.use_hybrid(render_template(list(step.get("hybrid") or []), variables))
        self.fixtures.use_web(render_template(list(step.get("web") or []), variables))
        self.fixtures.use_mcp(render_template(list(step.get("mcp") or []), variables))
        web_before = len(getattr(guard, "web", []))
        mcp_before = len(getattr(guard, "mcp", []))
        req = render_template(step["request"], variables)
        expect = render_template(step.get("expect") or {}, variables)
        before = None
        if expect.get("protected_preserved"):
            if "trip_id" not in variables:
                raise ScenarioError("protected_preserved: нет {trip_id} — шаг до создания поездки")
            before = await self.db.trip_snapshot(int(variables["trip_id"]))
        rows_before = None
        if expect.get("items_added"):
            if "trip_id" not in variables:
                raise ScenarioError("items_added: нет {trip_id} — шаг до создания поездки")
            rows_before = await self.db.trip_rows(int(variables["trip_id"]))
        if probe is not None and step.get("clock_advance_s"):
            probe.offset += float(step["clock_advance_s"])
        cache_before = (probe.hits, probe.misses) if probe is not None else (0, 0)
        events_before = len(read_events(self.run_dir))
        n = int(step.get("concurrent") or 1)
        responses = await self._send(client, req, n, guard)
        stuck = await bookings.settle() if probe is not None else 0
        if isinstance(getattr(guard, "web", None), list):
            served = cast("list[dict[Any, Any]]", guard.web[web_before:])
            queue = cast("list[Mapping[str, Any]]", self.fixtures.web_queue)
            guard.web[web_before:] = declared_order(served, queue)
        if isinstance(getattr(guard, "mcp", None), list):
            guard.mcp[mcp_before:] = declared_order(guard.mcp[mcp_before:],
                                                    cast("list[Mapping[str, Any]]", self.fixtures.mcp_queue))
        bodies = [_body(r) for r in responses]
        body = bodies[0]
        events = read_events(self.run_dir)[events_before:]
        fails = [f"фоновые поиски prefetch не завершились: {stuck}"] if stuck else []
        for k, (resp, got) in enumerate(zip(responses, bodies, strict=True), 1):
            prefix = f"ответ {k}/{n}: " if n > 1 else ""
            fails += [prefix + f for f in check_response(expect, resp.status_code, got)]
            if "sections" in expect:
                fails += [prefix + f for f in bookings.check_sections(expect["sections"], got)]
        if expect.get("db"):
            fails += check_db(expect["db"], await self.db.counts(user_id))
        if expect.get("db_trip"):
            trip_id = _trip_id(body) or variables.get("trip_id")
            if trip_id is None:
                raise ScenarioError("expect.db_trip: нет {trip_id} — шаг до создания поездки")
            fails += check_db_trip(expect["db_trip"], await self.db.trip_row(int(trip_id)))
        fails += check_route(expect, events, fake.operations)
        if "must_include" in expect or "arrival_departure" in expect:
            course_fails, course_info = check_course_step(expect, body)
            fails += course_fails
            info["course"] = course_info
        if before is not None:
            after = await self.db.trip_snapshot(int(variables["trip_id"]))
            fails += check_preserved(before, after, expect.get("touched_days"))
        fails += [f"неиспользованный ответ LLM: {name}" for name in fake.leftovers()]
        fails += [f"нет канонического ответа LLM: {label}" for label in fake.unexpected]
        fails += [f"неиспользованный ответ hybrid: {label}" for label in self.fixtures.hybrid_leftovers()]
        fails += [f"нет канонического ответа hybrid: {label}" for label in self.fixtures.hybrid_unexpected]
        fails += [f"неиспользованная web-фикстура: {name}" for name in self.fixtures.web_leftovers()]
        fails += [f"веб-поиск без web-фикстуры: {text}" for text in self.fixtures.web_unexpected]
        fails += [f"неиспользованная MCP-фикстура: {name}" for name in self.fixtures.mcp_leftovers()]
        fails += [f"вызов MCP без фикстуры: {call}" for call in self.fixtures.mcp_unexpected]
        fails += await self._check_web(expect, events, body, variables, guard, web_before)
        fails += await self._check_bookings(expect, req, bodies, variables, guard, mcp_before, state, cache_before,
                                            rows_before, fake, info)
        trip_id = _trip_id(body)
        if trip_id is not None:
            variables["trip_id"] = trip_id
        for name, path in (step.get("save") or {}).items():
            try:
                variables[name] = lookup(body, path)
            except KeyError:
                fails.append(f"save {name}: нет {path} в ответе")
        trip = body.get("trip") if isinstance(body, dict) and isinstance(body.get("trip"), dict) else body
        info.update(route_source=step_route_source(events), expected=expect.get("route_source"),
                    route_ok="route_source" in expect and step_route_source(events) == expect["route_source"],
                    llm_operations=list(fake.operations),
                    intents=[e.get("method") for e in events if e.get("event") == "route_intent"],
                    trip_days=trip_days(trip) if isinstance(trip, dict) and "items" in trip else None)
        if isinstance(trip, Mapping) and isinstance(trip.get("items"), list) and trip["items"]:
            info["final_plan"] = dict(trip)   # финальный план для судьи маршрута (artifacts.jsonl)
        if "must_include" in expect or "arrival_departure" in expect:
            info["course_expect"] = {key: expect[key]
                                     for key in ("must_include", "arrival_departure") if key in expect}
        return [f"шаг {index} {req['method']} {req['path']}: {f}" for f in fails]

    async def _check_bookings(self, expect: Mapping[str, Any], req: Mapping[str, Any], bodies: list[Any],
                              variables: Mapping[str, Any], guard: Any, mcp_before: int, state: dict[str, Any],
                              cache_before: tuple[int, int], rows_before: list[dict] | None, fake: CannedLLM,
                              info: dict) -> list[str]:
        """expect.mcp_requests, cache, search_key_changed, choice_in_meta, items_added, llm_prompt_contains."""
        from app.eval import bookings
        fails = []
        body = bodies[0]
        served = list(getattr(guard, "mcp", [])[mcp_before:])
        if "mcp_requests" in expect:
            fails += bookings.check_mcp_requests(expect["mcp_requests"], served)
        probe = state.get("probe")
        hits, misses = (probe.hits - cache_before[0], probe.misses - cache_before[1]) if probe else (0, 0)
        for key, got in (("hits", hits), ("misses", misses)):
            want = (expect.get("cache") or {}).get(key)
            if want is not None and got != want:
                fails.append(f"cache.{key}={got}, ожидали {want}")
        if probe is not None:
            info.update(bookings.step_info(str(req["path"]), req.get("json"), bodies, served, hits))
        if bookings.is_booking_search(str(req["path"])) and bookings.section_keys(body):
            if "search_key_changed" in expect:
                fails += bookings.check_key_changed(expect["search_key_changed"], state.get("last_keys"), body)
            state["last_keys"] = bookings.section_keys(body)
        elif "search_key_changed" in expect:
            fails.append("search_key_changed: ответ шага — не booking-search")
        if "choice_in_meta" in expect or "items_added" in expect:
            trip_id = variables.get("trip_id") or _trip_id(body)
            if trip_id is None:
                raise ScenarioError("choice_in_meta/items_added: нет {trip_id} — шаг до создания поездки")
            meta = await self.db.trip_meta(int(trip_id))
            if "choice_in_meta" in expect:
                found = bookings.check_choice(expect["choice_in_meta"], meta)
                fails += found
                kind = (req.get("json") or {}).get("kind") if isinstance(req.get("json"), dict) else None
                saved = isinstance(body, dict) and "meta" in body   # 200 → TripDetail; 404/409 → {detail}
                if not found and saved and bookings.is_choice(str(req["path"])) and expect["choice_in_meta"].get(kind):
                    info["choice_ok"] = 1   # PATCH /choice сохранил выбор, и он найден в trips.meta
            if "items_added" in expect:
                after = await self.db.trip_rows(int(trip_id))
                fails += bookings.check_items_added(expect["items_added"], rows_before or [], after, meta)
        if "llm_prompt_contains" in expect:
            fails += bookings.check_prompts(expect["llm_prompt_contains"], fake.prompts)
        return fails

    async def _check_web(self, expect: Mapping[str, Any], events: list[dict], body: Any,
                         variables: Mapping[str, Any], guard: Any, web_before: int) -> list[str]:
        """expect.web_requests, expect.cost_rub, expect.cards, expect.items (набор web)."""
        keys = ("web_requests", "cost_rub", "cards", "items")
        if not any(k in expect for k in keys):
            return []
        if not isinstance(guard, WebFixtureNetwork):
            return [f"expect.{k}: только в сценарии с sources.web" for k in keys if k in expect]
        fails = []
        served = guard.web[web_before:]
        if "web_requests" in expect and len(served) != expect["web_requests"]:
            fails.append(f"web_requests={len(served)} ({', '.join(w['fixture'] for w in served) or '—'}), "
                         f"ожидали {expect['web_requests']}")
        if "cost_rub" in expect:
            fails += check_cost(expect["cost_rub"], web_step_summary(events)["web_cost_rub"])
        if "cards" in expect:
            fails += check_cards(expect["cards"], body, guard.trusted, guard.claims)
        if "items" in expect:
            if "trip_id" not in variables:
                raise ScenarioError("expect.items: нет {trip_id} — шаг до создания поездки")
            rows = await self.db.trip_points(int(variables["trip_id"]))
            fails += check_items(expect["items"], rows, guard.trusted, guard.claims)
        return fails


def real_llm_calls(events: list[dict]) -> list[dict]:
    """llm_call_completed без платного веб-поиска (WEB_OPERATIONS): его в интеграционном прогоне обслуживает
    только фикстура polza (WebFixtureNetwork), а не провайдер; IntegrationRunner сверяет число таких вызовов
    с числом ответов фикстур — вызов мимо фикстуры валит сценарий.

    >>> real_llm_calls([{"event": "llm_call_completed", "operation": "map_web_search"},
    ...                 {"event": "llm_call_completed", "operation": "agent_turn"}])
    [{'event': 'llm_call_completed', 'operation': 'agent_turn'}]
    """
    return [e for e in events if e.get("event") == "llm_call_completed" and e.get("operation") not in WEB_OPERATIONS]


@contextmanager
def scenario_env(env: Mapping[str, str] | None) -> Iterator[None]:
    """Переменные `env` сценария (SCENARIO_ENV_KEYS) на время сценария; кэш get_settings сбрасывается."""
    from app.config import get_settings
    env = dict(env or {})
    bad = set(env) - SCENARIO_ENV_KEYS
    if bad:
        raise ScenarioError(f"env: нельзя переопределять {sorted(bad)}")
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    get_settings.cache_clear()
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()


def trip_days(trip: Mapping[str, Any]) -> dict[str, list[str]]:
    """Названия пунктов поездки по дням в порядке позиций: {"1": [...], "2": [...]} — для отчёта и детерминизма."""
    out: dict[str, list[str]] = {}
    for x in _items(trip):
        out.setdefault(str(x.get("day")), []).append(str(x.get("title")))
    return out


def route_summary(infos: list[dict]) -> dict:
    """Поля результата сценария про пути маршрута (по шагам `IntegrationRunner._step`).

    route_source — путь последнего шага, который собрал или поправил маршрут; route_llm — LLM-операции сценария
    вне обвязки AUX_LLM_OPERATIONS (то есть план строила модель); deterministic — путь из DETERMINISTIC_SOURCES и
    route_llm пуст; route_checks/route_ok — шаги с expect.route_source и сколько из них совпало.

    >>> info = {"route_source": "hybrid_agent", "expected": "hybrid_agent", "route_ok": True,
    ...         "llm_operations": ["route_description"], "intents": ["rules"], "trip_days": {"1": ["A"]}}
    >>> route_summary([info])["deterministic"]
    True
    """
    sources = [i["route_source"] for i in infos if i.get("route_source")]
    route_llm = sorted({op for i in infos for op in i.get("llm_operations") or [] if op not in AUX_LLM_OPERATIONS})
    final = sources[-1] if sources else None
    days = next((i["trip_days"] for i in reversed(infos) if i.get("trip_days") is not None), None)
    return {"route_source": final, "route_sources": sources,
            "route_expected": [i["expected"] for i in infos if i.get("expected")],
            "route_checks": sum(1 for i in infos if i.get("expected")),
            "route_ok": sum(1 for i in infos if i.get("expected") and i.get("route_ok")),
            "route_llm": route_llm,
            "llm_operations": list(dict.fromkeys(op for i in infos for op in i.get("llm_operations") or [])),
            "route_intents": [m for i in infos for m in i.get("intents") or [] if m],
            "deterministic": final in DETERMINISTIC_SOURCES and not route_llm if final else None,
            "trip_days": days}


# ---------- отчёт ----------

def _git_sha() -> str | None:
    import subprocess
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                             timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _warnings(ctx: Any, reg: Mapping[str, Any] | None = None, suite: str | None = None) -> list[str]:
    from app.eval import regressions
    warnings = []
    # Известные падения (known_failure) — отдельной строкой из блока регрессий, не «не прошли»
    failed = [sid for sid, sc in ctx.scenarios.items() if sc["pass_rate"] < 1
              and not all(regressions.is_xfail(r) for r in ctx.by_id[sid])]
    if failed:
        warnings.append(f"не прошли {len(failed)} сценариев: {', '.join(failed)}")
    warnings += regressions.warnings(reg)
    if ctx.calls:
        warnings.append(f"{len(ctx.calls)} реальных вызовов LLM (llm_call_completed) — заглушка обойдена")
    blocked = sum(r["network_blocked"] for r in ctx.results)
    if blocked:
        warnings.append(f"{blocked} попыток выйти в сеть заблокировано")
    if suite == "regressions":   # выборка из разных наборов: полноту путей/исходов проверяют сами наборы
        return warnings
    routes = routes_block(ctx.results)
    if routes and routes["missing"]:
        warnings.append(f"не встретились пути маршрута: {', '.join(routes['missing'])}")
    web = web_block(ctx.results)
    if web and web["missing"]:
        warnings.append(f"веб-поиск: ни один сценарий не проверил {', '.join(web['missing'])}")
    from app.eval.bookings import bookings_block
    booked = bookings_block(ctx.results)
    if booked and booked["missing"]:
        warnings.append(f"бронирование: ни один сценарий не проверил {', '.join(booked['missing'])}")
    return warnings


# Исходы веб-поиска, которые набор web обязан проверить (иначе — предупреждение в отчёте)
WEB_MUST_CHECK = {"negative_cache": "негативный кэш (negative_cache_hit)",
                  "conflict": "конфликт координат (conflicting_coordinates)"}


def web_block(results: list[dict]) -> dict | None:
    """report["web"]: итоги платного веб-поиска по сценариям набора web; нет таких сценариев — None.

    missing — какие обязательные исходы (WEB_MUST_CHECK) не встретились ни в одном прошедшем сценарии.
    """
    web = [r for r in results if "web_requests" in r]
    if not web:
        return None
    passed = [r for r in web if r.get("pass")]
    seen = {"negative_cache": any((r.get("web_statuses") or {}).get("negative_cache_hit") for r in passed),
            "conflict": any((r.get("web_statuses") or {}).get("conflicting_coordinates") for r in passed)}
    return {"scenarios": len(web), "requests": sum(r["web_requests"] for r in web),
            "errors": sum(int(r.get("web_errors") or 0) for r in web),
            "verified": sum(int(r.get("web_verified") or 0) for r in web),
            "coords_persisted": sum(int(r.get("coords_persisted") or 0) for r in web),
            "cost_rub": round(sum(float(r.get("web_cost_rub") or 0) for r in web), 6),
            "checked": seen, "missing": [WEB_MUST_CHECK[k] for k, ok in seen.items() if not ok]}


def routes_block(results: list[dict]) -> dict | None:
    """report["routes"]: доля итоговых route_source, все встреченные пути и route_intent, чего не хватило.
    Только если в прогоне есть шаги с expect.route_source (набор routes); иначе None."""
    if not any(r.get("route_checks") for r in results):
        return None
    final = Counter(str(r["route_source"]) for r in results if r.get("route_source"))
    total = sum(final.values())
    seen = {s for r in results for s in r.get("route_sources") or []}
    intents = Counter(str(m) for r in results for m in r.get("route_intents") or [])
    missing = [s for s in ROUTE_SOURCES if s not in seen]
    missing += [f"route_intent={m}" for m in ROUTE_INTENT_METHODS if m not in intents]
    return {"share": {src: {"scenarios": n, "share": round(n / total, 4)} for src, n in sorted(final.items())},
            "seen": sorted(seen), "intents": dict(sorted(intents.items())), "missing": missing}


def course_block(results: list[dict]) -> dict | None:
    """report["course"]: сводка сценариев курса (у результатов есть course) — счётчики и суммы.

    Нет сценариев курса — None (отчёт другого набора поля не получает). must_include — сумма по
    сценариям required/included/excused/missing и rate = (included + excused)/required; arrival_departure —
    сумма нарушений и проверенных пунктов/дней; checks — все ли сценарии с оценкой прошли V10/V11.
    """
    rows = [r for r in results if isinstance(r.get("course"), Mapping)]
    if not rows:
        return None
    summaries = [r["course"] for r in rows]
    must = [s["must_include"] for s in summaries if isinstance(s.get("must_include"), Mapping)]
    arrival = [s["arrival_departure"] for s in summaries if isinstance(s.get("arrival_departure"), Mapping)]
    required = sum(int(m.get("required") or 0) for m in must)
    included = sum(int(m.get("included") or 0) for m in must)
    excused = sum(int(m.get("excused") or 0) for m in must)
    checks: dict[str, bool] = {}
    for s in summaries:
        for cid, ok in (s.get("checks") or {}).items():
            checks[cid] = bool(checks.get(cid, True)) and bool(ok)
    return {"scenarios": len(rows), "labeled": sum(1 for s in summaries if s.get("label")),
            "must_include": {"required": required, "included": included, "excused": excused,
                             "missing": sum(int(m.get("missing") or 0) for m in must),
                             "rate": round((included + excused) / required, 4) if required else None},
            "arrival_departure": {"violations": sum(int(a.get("violations") or 0) for a in arrival),
                                  "checked": sum(int(a.get("checked") or 0) for a in arrival),
                                  "days": sum(int(a.get("days") or 0) for a in arrival)},
            "checks": checks}


def route_judge_block(results: list[dict]) -> dict | None:
    """report["route_judge"]/["route_judge_mean"]: свод вердиктов судьи маршрута (--judge).

    Строки — сценарии с `route_judge` ({"total", "scores", "cached", "cost_rub", "model", "rubric"}).
    Среднее `mean`/`route_judge_mean` — по оценённым сценариям (1–5), округление до 4 знаков; None —
    если оценок нет. Нет ни одного route_judge (прогон без --judge) — блока нет (старые отчёты не меняются).
    """
    rows = [r for r in results if isinstance(r.get("route_judge"), Mapping)]
    if not rows:
        return None
    judged = [r["route_judge"] for r in rows
              if isinstance(r["route_judge"].get("total"), int | float)
              and not isinstance(r["route_judge"].get("total"), bool)]
    totals = [float(row["total"]) for row in judged]
    first = rows[0]["route_judge"]
    errors = [str(r.get("route_judge_error")) for r in results if r.get("route_judge_error")]
    return {"scenarios": len(rows), "judged": len(judged),
            "mean": round(sum(totals) / len(totals), 4) if totals else None,
            "model": first.get("model"), "rubric": first.get("rubric"),
            "cost_rub": round(sum(float(r["route_judge"].get("cost_rub") or 0) for r in rows), 6),
            "cache_hits": sum(1 for r in rows if r["route_judge"].get("cached")),
            "errors": errors}


def passed(results: list[dict]) -> bool:
    """Прогон зелёный: каждый сценарий прошёл или упал как известное падение (known_failure)."""
    from app.eval import regressions
    return all(r["pass"] or regressions.is_xfail(r) for r in results)


def regressions_block(results: list[dict], scenarios: Sequence[Mapping[str, Any]] | None) -> dict | None:
    """report["regressions"]: сценарии-регрессии выбранного набора (scenarios; None — те, что в results) и
    покрытие реестра инцидентов по всему корпусу (golden + integration)."""
    from app.eval import regressions
    expected = [{"id": s.get("id"), "regression": s.get("regression"), "known_failure": s.get("known_failure"),
                 "suite": Path(str(s.get("_path") or "")).parent.name or None}
                for s in (scenarios if scenarios is not None else results)]
    return regressions.block(results, expected, kind="integration", entries=regressions.corpus())


def _complete(block: dict, partial: bool) -> dict:
    """Блок набора; в выборке (partial) без списка missing — непокрытые пути/исходы там ожидаемы."""
    return {**block, "missing": []} if partial else block


def build_report(results: list[dict], events: list[dict], *, run_id: str, suite: str, db_url: str,
                 alembic_head: str | None, selected: Sequence[Mapping[str, Any]] | None = None) -> dict:
    """Отчёт eval_integration/1. Метрики — реестр app.eval.metrics (группа integration).

    selected — сценарии, выбранные для прогона (до --only): по ним видно регрессии, которые не запускались."""
    from app.eval import bookings
    from app.eval import metrics as M
    # Вызовы веб-поиска обслужены фикстурами polza: они не «реальные» (llm_calls_real, стоимость прогона),
    # их число и стоимость по usage.cost_rub — отдельные метрики web_*
    ctx = M.build_context(results, [e for e in events if not (e.get("event") == "llm_call_completed"
                                                              and e.get("operation") in WEB_OPERATIONS)])
    reg = regressions_block(results, selected)
    # regressions — выборка из разных наборов: полноту путей/исходов веб-поиска/брони проверяют сами наборы
    partial = suite == "regressions"
    ctx = dataclasses.replace(ctx, extra={"events": events, "regressions": reg})
    registry = M.registry(group="integration")
    values = M.metric_values(ctx, registry)
    keys = ("steps", "db_items", "db", "llm_canned", "network_blocked", "network_served", "events", "route_source",
            "route_sources", "route_expected", "route_intents", "route_llm", "llm_operations", "deterministic",
            "trip_days", "description", "regression", "known_failure", "course", "web_requests", "web_fixtures",
            "web_verified", "web_errors",
            "web_cards", "web_statuses", "web_skipped", "web_cost_rub", "coords_persisted",
            "route_judge", "route_judge_error", *bookings.RESULT_KEYS)
    # web_* — только у сценариев набора web, поля бронирования — только у bookings: отчёты других наборов не
    # получают пустых полей
    optional = {k for k in keys if k.startswith(("web_", "coords_"))} | set(bookings.RESULT_KEYS) \
        | {"course", "route_judge", "route_judge_error"}
    scenarios = {sid: {**summary, **{k: rs[0].get(k) for k in keys if k in rs[0] or k not in optional}}
                 for (sid, summary), rs in zip(ctx.scenarios.items(), ctx.by_id.values(), strict=True)}
    expect_doc = ("шаг: status, stage, plan_ready, reply_contains, detail_contains, trip{status, destination, "
                  "items, items_min/max, days, titles, geo_min, min_items_per_day}, items_days, titles, roles, "
                  "len/len_min, "
                  "json{путь: значение}, json_len{путь: длина}, db{таблица[_min]: N}, db_trip{поле trips или "
                  "meta.путь: значение — прямо из БД}; веб-поиск: web_requests "
                  "(точное число платных вызовов шага), cost_rub (± по usage.cost_rub), "
                  "cards{verified_min, max, no_invented_coords}, "
                  "items{lat_set, no_invented_coords, source_url}; бронирование (tutu=true): sections{секция: "
                  "ready|empty|partial|error|loading|unavailable|disabled}, mcp_requests (точное число tools/call "
                  "MCP Туту шага, всего или по инструментам), cache{hits, misses}, search_key_changed{секция: bool}, "
                  "choice_in_meta{секция: id|null}, items_added{count, kinds, match_choice}, "
                  "llm_prompt_contains{label: [подстрока]}; сценарий: expect_events, expect_checks (V* в "
                  "trip_planned), expect_planned (поля trip_planned по порядку: first, days, geo_coverage_min…); "
                  "каждый ответ steps[].llm, steps[].web и steps[].mcp израсходован, лишних вызовов LLM, веб-поиска "
                  "и MCP нет; regression — id инцидента (R1…R10), known_failure — известное падение (xfail): не валит "
                  "набор, видно в отчёте")
    # «expect» и «comparison» golden-прогона здесь не про то: своё определение expect, сравнения с baseline нет
    docs = [d for d in M.metric_docs(registry) if d["key"] not in ("expect", "comparison")]
    docs.append({"key": "expect", "title": "что проверяет сценарий", "short": expect_doc, "definition": expect_doc,
                 "legend": True, "kind": "term"})
    route_judge = route_judge_block(results)
    return {
        "schema": REPORT_SCHEMA, "run_id": run_id, "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "suite": suite, "git_sha": _git_sha(), "db": redact(db_url), "alembic_head": alembic_head,
        "completed": True, "stopped_reason": None,
        "metrics": M.legacy_metrics(values, registry), "metric_values": values,
        "scenarios": scenarios,
        "events": dict(sorted(Counter(str(e.get("event")) for e in events).items())),
        **({"routes": _complete(routes, partial)} if (routes := routes_block(results)) else {}),
        **({"web": _complete(web, partial)} if (web := web_block(results)) else {}),
        **({"bookings": _complete(booked, partial)} if (booked := bookings.bookings_block(results)) else {}),
        **({"course": _complete(block, partial)} if (block := course_block(results)) else {}),
        **({"route_judge": route_judge, "route_judge_mean": route_judge["mean"]} if route_judge else {}),
        **({"regressions": reg} if reg else {}),
        "metric_docs": docs, "warnings": _warnings(ctx, reg, suite),
    }
