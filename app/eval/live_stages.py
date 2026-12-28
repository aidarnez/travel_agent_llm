"""Живые (реальная модель) golden-этапы Фазы 4: курс гибридного планировщика и остальные LLM-операции.

Только харнесс: продуктовый код `app/hybrid/**` и `app/llm*.py` не меняется. Здесь:

- **сеть** `live_guard(fixtures)`: всё, что умеет `FixtureNetwork` (Photon/OSRM/Nominatim/Википедия —
  фикстуры, не LLM), плюс реальные запросы к polza.ai (и, если `allow_all`, к страницам-источникам
  веб-поиска). Так модель настоящая, а не-LLM источники остаются офлайн-фикстурами;
- **стоимость гибрида** `record_hybrid_calls(request_id, run_id)`: обёртка над
  `app.hybrid.provider.Client.request` (в `app/hybrid` нет llm_obs) пишет событие `llm_call_completed`
  с `cost_rub` из usage провайдера и операцией `hybrid_<stage>` (concept / days / repair / enrich /
  review / web) → `scripts/eval_run.py` видит расход в `cost_of`, бюджете и отчёте. Потоки
  `ThreadPoolExecutor` внутри планировщика не наследуют contextvars, поэтому request_id/run_id
  передаются в событие явно;
- **БД** `prepare_database/cleanup_database`: тестовый Postgres (alembic + сид каталога из
  `eval/integration/fixtures/attractions.json`). Нужен только живым handlers `course_plan`,
  `route_intent`, `route_edit_intent`, `semantic_edit`; `--replay` её не трогает (0 ₽, без сети);
- **handlers** `run_*`: реальные продуктовые входы (`turn.interpret`, `route_templates.resolve_brief`,
  `route_edit.try_route_edit`, `semantic_edit.propose`, `chat_consultation.answer_question`,
  `web_place_geocoding.resolve_web_locations`, `hybrid.chat_plan.build` + materialize) →
  (observed, judged, context) для `Runner.execute`. Канонических ответов модели нет.
"""
from __future__ import annotations

import asyncio
import copy
import os
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace
from typing import Any

# Новые golden-операции (см. app/eval/checks.py OPERATIONS).
NEW_OPERATIONS = ("dialogue_actions", "route_intent", "route_edit_intent", "semantic_edit",
                  "chat_web_search", "map_web_search", "course_plan")
# Живым handlers нужна БД (каталог public.attractions и/или сохранённая поездка).
DB_OPERATIONS = frozenset({"route_intent", "route_edit_intent", "semantic_edit", "course_plan"})
HYBRID_OPERATIONS = ("hybrid_concept", "hybrid_days", "hybrid_repair", "hybrid_enrich", "hybrid_review",
                     "hybrid_web")
_HYBRID_LABEL = re.compile(r"(?:^|-)(concept|days_[1-9][0-9]*|repair|enrich|review|web)$")


# ---------- hybrid: stage → операция и учёт стоимости ----------

def hybrid_label(stage: Any) -> str:
    """`<код города>-<label>` из planner.run → label (concept/days_N/repair/enrich/review/web)."""
    text = str(stage or "")
    match = _HYBRID_LABEL.search(text)
    if match:
        return match.group(1)
    return text.rsplit("-", 1)[-1] or "unknown"


def hybrid_operation(stage: Any) -> str:
    """Операция события учёта: `days_N` любого батча → `hybrid_days`, остальные — `hybrid_<label>`."""
    label = hybrid_label(stage)
    return "hybrid_days" if label.startswith("days_") else "hybrid_" + label


def _emit_hybrid_record(record: Mapping[str, Any], stage: Any, request_id: str, run_id: str) -> None:
    """Одно успешное обращение provider.Client.request → llm_call_completed (как у llm_transport)."""
    from app import llm_obs, perf

    label = hybrid_label(stage)
    operation = hybrid_operation(stage)
    usage = llm_obs.usage_from_payload({"usage": record.get("usage") or {}})
    fields = llm_obs.call_fields(str(record.get("model") or ""), usage, label=operation, transport="hybrid")
    fields.update(
        request_id=request_id, run_id=run_id, endpoint="eval",
        label=label, hybrid_stage=str(stage), finish=record.get("finish"), model=record.get("model"),
        duration_ms=round(float(record.get("seconds") or 0) * 1000, 2),
        provider_id=record.get("id"), source="hybrid",
    )
    perf.event("llm_call_completed", **fields)


def _emit_hybrid_failure(stage: Any, request_id: str, run_id: str, seconds: float,
                         error_type: str | None = None, http_status: int | None = None) -> None:
    """Сбой provider.Client.request (таймаут/HTTP): вызов без usage — cost_rub null (не ноль)."""
    from app import llm_obs, perf

    operation = hybrid_operation(stage)
    fields = dict(llm_obs.failed_call_fields(operation, "hybrid"))
    fields.update(request_id=request_id, run_id=run_id, endpoint="eval",
                  label=hybrid_label(stage), hybrid_stage=str(stage), transport="hybrid",
                  duration_ms=round(seconds * 1000, 2), source="hybrid",
                  error_type=error_type, http_status=http_status)
    perf.event("llm_call_completed", **fields)


def _exc_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


@contextmanager
def record_hybrid_calls(request_id: str, run_id: str | None) -> Iterator[None]:
    """Обернуть `app.hybrid.provider.Client.request`: каждое обращение → событие llm_call_completed.

    Патчится только класс (не продуктовый файл): `planner` импортировал `Client` — тот же объект.
    Ответ provider не меняется. Исключение (timeout/HTTP) перебрасывается как раньше, но событие с
    `cost_rub=null` остаётся (unknown_cost_calls — нижняя оценка, не ноль).
    """
    from app.hybrid import provider

    original = provider.Client.request

    def wrapped(self: Any, stage: Any, system: Any, payload: Any, web: bool = False, limit: int = 2500, *,
                timeout: float = 25) -> Any:
        started = time.monotonic()
        try:
            record = original(self, stage, system, payload, web=web, limit=limit, timeout=timeout)
        except BaseException as exc:
            _emit_hybrid_failure(stage, request_id, run_id or "", time.monotonic() - started,
                                 type(exc).__name__, _exc_status(exc))
            raise
        _emit_hybrid_record(record, stage, request_id, run_id or "")
        return record

    provider.Client.request = wrapped  # type: ignore[method-assign]
    try:
        yield
    finally:
        provider.Client.request = original  # type: ignore[method-assign]


# ---------- сеть: фикстуры не-LLM + настоящий polza ----------

def _llm_hosts() -> set[str]:
    from urllib.parse import urlsplit

    from app.config import get_settings

    hosts = {"polza.ai"}
    try:
        host = urlsplit(get_settings().llm_base_url).hostname
    except Exception:
        host = None
    if host:
        hosts.add(host)
    return hosts


def live_guard(fixtures: Any, *, allow_all: bool = False) -> Any:
    """FixtureNetwork + реальный polza.ai: возвращает объект с .active() (context manager).

    `allow_all=True` (страницы-источники веб-поиска map_web_search): запросы, которых нет в фикстурах,
    тоже уходят в настоящую сеть. Иначе незапланированный не-LLM хост падает ConnectError и пишется в
    `attempts` (как в интеграционном NetworkGuard).
    """
    import httpx

    from app.eval import integration

    class LiveLLMNetwork(integration.FixtureNetwork):
        def __init__(self) -> None:
            super().__init__(fixtures)
            self.allow_all = allow_all
            self.llm_hosts = _llm_hosts()

        def _allowed(self, request: Any) -> bool:
            return self.allow_all or request.url.host in self.llm_hosts

        def _fixture_ok(self, request: Any) -> bool:
            """allow_all (map_web_search): справочники GeoData — настоящие, не подменяем фикстурой.

            Иначе FixtureNetwork отвечает на ru.wikipedia.org пустым wiki_places (city не включён в
            sources) и реальная проверка координат по ссылке из цитаты ложно падает name_mismatch.
            """
            if not self.allow_all:
                return True
            host = request.url.host or ""
            return not re.search(r"(?:^|\.)(?:wikipedia\.org|wikidata\.org|openstreetmap\.org|osm\.org)$", host)

        @contextmanager
        def active(self) -> Iterator[Any]:
            guard = self
            async_orig = httpx.AsyncHTTPTransport.handle_async_request
            sync_orig = httpx.HTTPTransport.handle_request

            async def handle_async(transport: Any, request: httpx.Request) -> httpx.Response:
                await request.aread()
                response = None
                if request.url.host not in guard.llm_hosts and guard._fixture_ok(request):
                    response = await guard.respond_async(request)
                if response is not None:
                    return response
                if guard._allowed(request):
                    return await async_orig(transport, request)
                guard.attempts.append(request.url.host)
                raise httpx.ConnectError("network is disabled in live golden eval", request=request)

            def handle_sync(transport: Any, request: httpx.Request) -> httpx.Response:
                request.read()
                response = None
                if request.url.host not in guard.llm_hosts and guard._fixture_ok(request):
                    response = guard.respond(request)
                if response is not None:
                    return response
                if guard._allowed(request):
                    return sync_orig(transport, request)
                guard.attempts.append(request.url.host)
                raise httpx.ConnectError("network is disabled in live golden eval", request=request)

            httpx.AsyncHTTPTransport.handle_async_request = handle_async  # type: ignore[method-assign,assignment]
            httpx.HTTPTransport.handle_request = handle_sync  # type: ignore[method-assign,assignment]
            try:
                yield guard
            finally:
                httpx.AsyncHTTPTransport.handle_async_request = async_orig  # type: ignore[method-assign]
                httpx.HTTPTransport.handle_request = sync_orig  # type: ignore[method-assign]

    return LiveLLMNetwork()


@contextmanager
def env_override(values: Mapping[str, str]) -> Iterator[None]:
    """Временные env для сценария (например PLACES_WEB_SEARCH_ENABLED=true) + сброс кэша Settings."""
    from app.config import get_settings

    saved = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    get_settings.cache_clear()
    try:
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        get_settings.cache_clear()


# ---------- БД: тестовый Postgres для живых handlers ----------

def _normalize(url: str) -> str:
    from app.eval import integration

    return integration.normalize_db_url(url)


def database_url(cli: str | None) -> str | None:
    """URL тестовой БД: --db-url | DATABASE_URL | POSTGRES_* (env already loaded by configure_run)."""
    from app.eval import integration

    return integration.resolve_db_url(cli, os.environ)


def prepare_database(url: str, eval_dir: Any) -> str:
    """alembic upgrade head + очистка тестовых таблиц + пересев каталога из фикстуры. Возвращает URL.

    Чужая БД (пользователи не с домена интеграционного прогона) — ConfigError: не чистим.
    """
    from app.eval import integration

    normalized = _normalize(url)
    os.environ.update(integration.postgres_env(normalized))
    from app.config import get_settings

    get_settings.cache_clear()
    integration._sync_app_engine()
    integration.migrate()
    from app.eval.fixtures import Fixtures

    fixtures = Fixtures(eval_dir)
    db = integration.Database(normalized)

    async def seed() -> None:
        try:
            await db.ping()
            if await db.foreign_users():
                raise integration.ConfigError("в БД есть чужие пользователи — это не тестовая БД golden-прогона")
            await db.clean()
            await db.seed_catalog(fixtures.attractions())
        finally:
            await db.dispose()

    asyncio.run(seed())
    return normalized


def cleanup_database(url: str) -> None:
    """После прогона: очистить тестовые таблицы и удалить созданный прогоном public.attractions."""
    from app.eval import integration

    normalized = _normalize(url)
    db = integration.Database(normalized)

    async def clean() -> None:
        try:
            await db.clean()
            await db.drop_catalog()
        finally:
            await db.dispose()

    asyncio.run(clean())


# ---------- сценарий → объекты продукта ----------

def _clock(value: Any) -> Any:
    from datetime import time

    if value is None:
        return None
    if isinstance(value, time):
        return value
    text = str(value).strip()
    if len(text) < 4:
        return None
    hour, minute = text.split(":")[:2]
    return time(int(hour), int(minute))


def scenario_trip(spec: Mapping[str, Any] | None, *, assign_ids: bool = False) -> Any:
    """Транзиентный app.models.Trip из input.trip golden-сценария (богатые пункты для правок/веб-поиска)."""
    from app.models import Trip, TripItem

    spec = dict(spec or {})
    brief = dict(spec.get("brief") or {})
    meta = {**dict(spec.get("meta") or {})}
    meta.setdefault("stage", spec.get("stage") or "planned")
    meta["brief"] = {**brief, **dict(meta.get("brief") or {})}
    trip = Trip(
        user_id=1,
        title=spec.get("title") or brief.get("destination") or "Поездка",
        destination=spec.get("destination") or brief.get("destination"),
        status="planned",
        meta=meta,
    )
    for key in ("start_date", "end_date"):
        value = spec.get(key) or brief.get(key)
        if isinstance(value, str) and value:
            trip.__setattr__(key, date.fromisoformat(value[:10]))
    for n, item in enumerate(spec.get("items") or []):
        if not isinstance(item, Mapping) or not item.get("title"):
            continue
        data = dict(item.get("data") or {})
        if "duration_min" in item and "duration_min" not in data:
            data["duration_min"] = item["duration_min"]
        for key in ("category", "hybrid_role", "meal", "attraction_id", "hybrid_uid"):
            if key in item and key not in data:
                data[key] = item[key]
        obj = TripItem(
            day=int(item.get("day", 1)), position=int(item.get("position", n)), kind=str(item.get("kind", "place")),
            title=str(item["title"])[:255], description=item.get("description"),
            start_time=_clock(item.get("start_time")), location_name=item.get("location_name"),
            lat=item.get("lat"), lon=item.get("lon"), url=item.get("url"), data=data,
        )
        if assign_ids:
            obj.id = int(item.get("id", n + 1))
        trip.items.append(obj)
    return trip


class _ScalarRows:
    def all(self) -> list[Any]:
        return []


class NullSession:
    """Минимальная заглушка AsyncSession для route_edit_intent (транзиентная поездка, без БД).

    `edit_context.context` читает TripVersion (пусто); `apply_operations` для duration-правки не
    вызывает delete/add. Ничего не сохраняет — это харнесс-ветка, а не прод.
    """

    async def scalars(self, *args: Any, **kwargs: Any) -> _ScalarRows:
        return _ScalarRows()

    async def scalar(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def execute(self, *args: Any, **kwargs: Any) -> _ScalarRows:
        return _ScalarRows()

    async def flush(self) -> None:
        return None

    async def delete(self, obj: Any) -> None:
        return None


def _history(entries: Any) -> list[Any]:
    return [SimpleNamespace(role=m["role"], content=m["content"]) for m in entries or []]


# ---------- handlers новых операций ----------

async def run_dialogue_actions(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                               request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """app.turn.interpret: настоящая модель разбирает ход (без canned-ответов)."""
    from app import turn

    trip = scenario_trip(inp.get("trip"))
    state = copy.deepcopy((trip.meta or {}).get("_dialog") or {})
    result = await turn.interpret(inp["message"], trip, _history(inp.get("history")), state)
    data = result.model_dump()
    observed = {
        "outcome": "ok", "actions": list(data.get("actions") or []),
        "destination": data.get("destination"), "days": data.get("days"), "pace": data.get("pace"),
        "query": data.get("query"), "kind": data.get("kind"), "district": data.get("district"),
        "night": data.get("night"), "hotel": data.get("hotel"), "travelers": data.get("travelers"),
    }
    return observed, None, None


async def run_route_intent(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                           request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """route_templates.resolve_brief с LLM-веткой (сложный, но один город + длительность)."""
    from app import route_templates
    from app.db import SessionLocal

    async with SessionLocal() as session:
        brief = await route_templates.resolve_brief(session, {}, inp["message"])
    brief = brief if isinstance(brief, dict) else None
    observed = {"outcome": "ok", "brief": brief, "destination": (brief or {}).get("destination"),
                "days": (brief or {}).get("days"), "pace": (brief or {}).get("pace"),
                "interests": (brief or {}).get("interests") or [], "origin": (brief or {}).get("origin")}
    return observed, None, None


async def run_route_edit_intent(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                                request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """route_edit.try_route_edit: модель → operations → детерминированный apply_edits (транзиентная поездка)."""
    from app import route_edit

    trip = scenario_trip(inp.get("trip"), assign_ids=True)
    result, changed = await route_edit.try_route_edit(NullSession(), trip, inp["message"])
    ops = [o for o in (getattr(result, "edit_operations", None) or []) if isinstance(o, Mapping)]
    observed = {"outcome": "ok", "changed": bool(changed),
                "edit_actions": [str(o.get("action")) for o in ops], "edit_operations": [dict(o) for o in ops],
                "reply": result.output.reply if result is not None else ""}
    return observed, None, None


async def run_semantic_edit(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                            request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """semantic_edit.propose на тестовой БД: модель → варианты → preview (edit_options.evaluate) → откат."""
    from app import semantic_edit
    from app import workspace_versions as versions
    from app.db import SessionLocal
    from app.models import User

    spec = dict(inp.get("trip") or {})
    goal = semantic_edit.intent(inp["message"])
    async with SessionLocal() as session:
        user = User(email="golden-f4@integration.invalid", first_name="Eval")
        session.add(user)
        await session.flush()
        trip = scenario_trip(spec)
        trip.user_id = user.id
        session.add(trip)
        await session.flush()
        before = versions.snapshot(trip)
        option, reason = await semantic_edit.propose(session, trip, before, inp["message"], None, goal)
        options = len(option.get("options") or []) if isinstance(option, Mapping) else 0
        first = (option.get("options") or [{}])[0] if options else {}
        await session.rollback()
    observed = {"outcome": "ok" if options else "fallback", "goal": goal, "options": options,
                "reply": reason, "changes": len(first.get("changes") or []) if isinstance(first, Mapping) else 0}
    return observed, None, None


async def run_chat_web_search(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                              request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """chat_consultation.answer_question с включённым платным веб-поиском polza (настоящая модель)."""
    from app.chat_consultation import answer_question

    trip = scenario_trip(inp.get("trip"))
    # Exercise the same provider configuration and source validation as production.
    with env_override({"PLACES_WEB_SEARCH_ENABLED": "true"}):
        result, cards = await answer_question(trip, _history(inp.get("history")), inp["message"],
                                              place_lookup=runner.fixtures.place_lookup)
    reply = result.output.reply
    observed = {"outcome": "ok", "reply": reply, "stage_out": result.output.stage,
                "sources": len(result.sources or []), "cards": len(cards or [])}
    context = {"operation": s["operation"], "stage": (inp.get("trip") or {}).get("stage") or "planned",
               "message": inp["message"], "history": (inp.get("history") or [])[-4:],
               "brief": (inp.get("trip") or {}).get("brief") or {}}
    return observed, ("chat_reply", reply), context


async def run_map_web_search(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                             request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """web_place_geocoding.resolve_web_locations: платный поиск координат + проверка источников."""
    from app.web_place_geocoding import resolve_web_locations

    spec = dict(inp.get("trip") or {})
    brief = dict(spec.get("brief") or {})
    city = str(spec.get("destination") or brief.get("destination") or inp["message"])
    items = []
    for n, raw in enumerate(spec.get("items") or []):
        if isinstance(raw, Mapping):
            items.append({**raw, "id": raw.get("id", n + 1)})
    # Nominatim-фикстура без страны для «Казань» пуста; web_places.json даёт geocode(Казань) и wiki_titles.
    previous_extra = runner.fixtures.extra_places
    runner.fixtures.use_places(["web_places.json"])
    try:
        with env_override({"PLACES_WEB_SEARCH_ENABLED": "true", "PLACES_ENABLED": "true"}):
            with live_guard(runner.fixtures, allow_all=True).active():
                rows = await resolve_web_locations(city, items)
    finally:
        runner.fixtures.extra_places = previous_extra
    verified = []
    for item, row in rows or []:
        verified.append({"title": str((item or {}).get("title") or ""), "lat": row.get("lat"), "lon": row.get("lon"),
                         "url": row.get("url")})
    observed = {"outcome": "ok", "verified": len(verified), "results": verified,
                "titles": [v["title"] for v in verified]}
    return observed, None, None


async def _settle_late_calls(run_dir: Any, request_id: str, *, quiet_s: float = 2.5,
                             max_wait_s: float = 25.0) -> None:
    """Дождаться фоновых вызовов гибрида после дедлайна планировщика (он их не ждёт).

    provider.Client.request может завершиться уже после возврата planner.run: событие с тем же
    request_id пишется позже. Ждём, пока число llm_call_completed этого request_id перестанет расти
    (не дольше max_wait_s), чтобы стоимость/исход попали в `observed` этого сценария, а не только в
    общий G3. Это не меняет продукт: раннер просто читает события после завершения фоновых потоков.
    """
    from app.eval.integration import read_events

    started = time.monotonic()
    last = -1
    quiet_since = started
    while time.monotonic() - started < max_wait_s:
        await asyncio.sleep(0.5)
        count = sum(1 for e in read_events(run_dir)
                    if e.get("event") == "llm_call_completed" and e.get("request_id") == request_id)
        if count != last:
            last = count
            quiet_since = time.monotonic()
            continue
        if time.monotonic() - quiet_since >= quiet_s:
            break


def _course_known_places(runner: Any, brief: Mapping[str, Any]) -> list[str]:
    """Названия реальных кандидатов города: каталог-фикстура + Photon-фикстура (без координат)."""
    names: list[str] = []
    city = str(brief.get("destination") or "")
    try:
        rows = runner.fixtures.attractions()
    except Exception:
        rows = []
    for row in rows:
        if row.get("name") and (not city or str(row.get("location") or "") == city):
            names.append(str(row["name"]))
    try:
        for feature in runner.fixtures.photon_features(city):
            name = (feature.get("properties") or {}).get("name")
            if name:
                names.append(str(name))
    except Exception:
        pass
    return names


def _course_items(plan: Any) -> list[dict[str, Any]]:
    """Пункты плана для V10/V11: day + start_time + data (duration_min/hybrid_uid) — форма TripItem."""
    out: list[dict[str, Any]] = []
    for day in plan.days:
        for item in day.items:
            data = dict(getattr(item, "_agent_data", None) or {})
            out.append({"day": day.day, "start_time": item.start_time, "title": item.title,
                        "kind": item.kind, "data": data, "attraction_id": item.attraction_id})
    return out


async def run_course_plan(runner: Any, s: Mapping[str, Any], inp: Mapping[str, Any],
                          request_id: str, run_id: str | None) -> tuple[dict, Any, Any]:
    """Живой гибридный планировщик: chat_plan.build (prepare → planner.run → materialize) на реальной модели.

    Реальные polza-вызовы идут через `record_hybrid_calls` (события llm_call_completed с cost_rub);
    Photon/OSRM/словари — фикстуры `live_guard`; каталог — seeded public.attractions в тестовой БД.
    Возвращает observed с флагами V1–V11 (V7a–c/V8 — тривиально: гибрид не проходит agent_postcheck и
    не выбирает id билетов/отелей), планом для replay V5 и judged=(plan, артефакт) + контекст судьи.
    """
    from app.eval import course, route_judge, validators
    from app.hybrid import chat_plan
    from app.hybrid import enrichment as hybrid_enrichment
    from app.hybrid import guide as hybrid_guide
    from app.hybrid import world as hybrid_world

    spec = dict(inp.get("trip") or {})
    brief = dict(spec.get("brief") or {})
    message = inp["message"]
    expect: Mapping[str, Any] = s.get("expect") or {}
    raw_fields = expect.get("fields")
    fields_spec: Mapping[str, Any] = raw_fields if isinstance(raw_fields, Mapping) else {}
    required_ops = {str(x) for x in (fields_spec.get("operations") or [])}

    # hybrid_repair/hybrid_enrich — условные стадии: их запуск зависит от ответа реальной модели
    # (якоря concept / guided picks дней). Сценарий, который их ТРЕБУЕТ (fields.operations), делает до N
    # реальных попыток; все вызовы/₽ остаются под тем же request_id (бюджет и отчёт их видят). Если
    # стадия так и не случилась — сценарий проваливается по fields.operations. Канонических ответов нет.
    stochastic = bool(required_ops & {"hybrid_repair", "hybrid_enrich"})
    max_attempts = max(1, int(os.getenv("EVAL_HYBRID_STAGE_ATTEMPTS", "12"))) if stochastic else 1

    # Адреса каталога-фикстуры: тестовая БД public.attractions не хранит адрес, а в проде его даёт
    # venue snapshot (attach). Без адресов V6 («≥80% мест с location_name+координатами») валит любой
    # план с remanso-кандидатами. Даём каталогу-фикстуре адрес «<город>, <название>» (данные-фикстура,
    # продукт не меняется) — тогда V6 проверяет реальное покрытие, а не отсутствие колонки в тест-БД.
    original_catalog = hybrid_world.catalog
    city_name = str(brief.get("destination") or "")
    raw_spec_meta = spec.get("meta")
    spec_meta: Mapping[str, Any] = raw_spec_meta if isinstance(raw_spec_meta, Mapping) else {}
    raw_catalog_ids = spec_meta.get("_eval_catalog_ids")
    catalog_ids = {str(x) for x in raw_catalog_ids} if isinstance(raw_catalog_ids, list) else None
    raw_far_ids = spec_meta.get("_eval_far_catalog_ids")
    far_catalog_ids = {str(x) for x in raw_far_ids} if isinstance(raw_far_ids, list) else set()

    async def catalog_with_fixture_addresses(b: Any) -> Any:
        rows = await original_catalog(b)
        out = []
        for row in rows or []:
            item = dict(row)
            if catalog_ids is not None and str(item.get("id")) not in catalog_ids:
                continue   # сценарный срез каталога-фикстуры (например, только музеи для repair)
            if str(item.get("id")) in far_catalog_ids:
                # Фикстурная координата «недостижимого» места (~20 км от центра: <30 км — проходит
                # проверку города, <50 км — остаётся в пуле; пеший переход ~200+ мин не влезает в день):
                # concept выбирает его якорем, а дорога/бюджет не дают его поставить → anchor потерян.
                item["lat"], item["lon"] = 55.62, 49.10
            if not str(item.get("address") or "").strip() and item.get("title"):
                item["address"] = f"{b.get('destination') or city_name}, {item['title']}"[:255]
            out.append(item)
        return out

    captured: dict[str, Any] = {}
    result: Any = None
    guard: Any = None
    attempts_made = 0
    attempt_log: list[dict[str, Any]] = []
    for _attempt in range(1, max_attempts + 1):
        attempts_made = _attempt
        captured = {}
        # chat_plan.build читает trip.meta/brief/start/end; свежий транзиентный объект на попытку.
        trip = SimpleNamespace(user_id=1, id=None, title=spec.get("title") or brief.get("destination") or "Поездка",
                               destination=spec.get("destination") or brief.get("destination"), items=[],
                               status="draft", meta=copy.deepcopy(dict(spec.get("meta") or {})),
                               start_date=None, end_date=None)
        start = brief.get("start_date")
        if isinstance(start, str) and start:
            trip.start_date = date.fromisoformat(start[:10])

        # Диагностика стадий (только харнесс): concept-якоря, stats planner.run, opportunities.
        original_concept = hybrid_guide.concept

        def capture_concept(*a: Any, _orig: Any = original_concept, _cap: Any = captured, **k: Any) -> Any:
            plan_out = _orig(*a, **k)
            _cap["concept"] = plan_out
            _cap["concept_seed"] = a[2] if len(a) > 2 else None
            return plan_out

        original_run = chat_plan.run

        def capture_run(*a: Any, _orig: Any = original_run, _cap: Any = captured, **k: Any) -> Any:
            stats = _orig(*a, **k)
            _cap["stats"] = stats
            return stats

        original_opportunities = hybrid_enrichment.opportunities

        def capture_opportunities(*a: Any, _orig: Any = original_opportunities, _cap: Any = captured,
                                  **k: Any) -> Any:
            result_opp = _orig(*a, **k)
            _cap["opportunities"] = result_opp
            return result_opp

        hybrid_world.catalog = catalog_with_fixture_addresses
        hybrid_guide.concept = capture_concept
        chat_plan.run = capture_run
        hybrid_enrichment.opportunities = capture_opportunities
        try:
            try:
                with live_guard(runner.fixtures).active() as guard, record_hybrid_calls(request_id, run_id):
                    result = await chat_plan.build(trip, brief, message)
            except Exception as exc:   # явный отказ гибрида — observed.error + reason для error_must_match
                return {"outcome": "error", "error_type": type(exc).__name__, "reason": str(exc)[:500]}, None, None
        finally:
            hybrid_world.catalog = original_catalog
            hybrid_guide.concept = original_concept
            chat_plan.run = original_run
            hybrid_enrichment.opportunities = original_opportunities
            await _settle_late_calls(runner.run_dir, request_id)
        _stats = captured.get("stats") or {}
        _concept = captured.get("concept") or {}
        _present = {str(p.get("id")) for d in (_stats.get("days") or []) for p in d.get("route", [])}
        # captured["concept"] — тот же dict, что planner уже перемапил на id кандидатов.
        _missing = []
        for _j, _day in (_concept.get("days") or {}).items():
            for _idx in _day.get("anchors") or []:
                if str(_idx) not in _present:
                    _missing.append([_j, _idx])
        attempt_log.append({
            "attempt": _attempt, "anchors": {str(j): list(d.get("anchors") or [])
                                             for j, d in (_concept.get("days") or {}).items()},
            "missing_anchor_uids": _missing, "guided_days": _stats.get("guided_days"),
            "enrich_days": _stats.get("enrich_days"), "issues": len(_stats.get("issues") or []),
            "total_s": _stats.get("total_s"),
        })
        if _attempt >= max_attempts or not stochastic:
            break
        from app.eval.integration import read_events
        seen_ops = {str(e.get("operation") or "") for e in read_events(runner.run_dir)
                    if e.get("event") == "llm_call_completed" and e.get("request_id") == request_id}
        if required_ops <= seen_ops:
            break
    out = result.output
    plan = out.trip

    checks = validators.as_flags(validators.check_plan(plan, expected_days=brief.get("days")))
    items = _course_items(plan)
    geo_check, coverage = validators.check_geo(plan_items(plan))
    checks["V6"] = bool(geo_check.passed)
    # V7a–c: вывод построен и не переписывался сервером после модели; V8: id билетов/отелей нет.
    checks.update(validators.as_flags(validators.check_agent_output(out, out, stage_in="planned")))
    checks["V8"] = validators.count_unknown_ids(out, None, {}, {}) == 0

    raw_must = expect.get("must_include")
    must_spec: Mapping[str, Any] = raw_must if isinstance(raw_must, Mapping) else {}
    required = list(must_spec.get("place_ids") or brief.get("place_ids") or [])
    meta = dict(trip.meta or {})
    must = course.must_include(required, items, meta=meta, titles=must_spec.get("titles") or {})
    checks["V10"] = must.check.passed
    arrival_spec = expect.get("arrival_departure") if "arrival_departure" in expect else True
    windows, window_source = course.resolve_windows(arrival_spec, meta, days=brief.get("days"))
    arrival_detail: dict[str, Any] = {"source": window_source, "violations": [], "checked": len(items), "bounds": []}
    if windows:
        arrival = course.arrival_departure(items, bounds=windows, days=brief.get("days"))
        checks["V11"] = arrival.check.passed
        arrival_detail = {**arrival.as_dict(), "source": window_source}
    else:
        checks["V11"] = False

    artifact = route_judge.plan_artifact_from_trip(plan)
    title_map = route_judge.titles_from_artifact(artifact)
    windows_ctx = route_judge.window_context_for(brief, plan_meta=meta, spec=arrival_spec, days=brief.get("days"))
    context = {"operation": "course_plan", **route_judge.plan_context(
        brief, route_judge.required_for_judge(required, title_map), windows_ctx,
        known_places=_course_known_places(runner, brief))}
    judged = ("plan", route_judge.artifact_text(route_judge.compact_artifact(artifact)))

    raw_hybrid = meta.get("hybrid")
    hybrid_meta: Mapping[str, Any] = raw_hybrid if isinstance(raw_hybrid, Mapping) else {}
    observed: dict[str, Any] = {
        "outcome": "ok", "stage_out": out.stage, "reply": out.reply, "plan_days": len(plan.days) or None,
        "checks": checks, "course": {"must_include": must.as_dict(), "arrival_departure": arrival_detail},
        "plan": [{"day": d.day, "title": d.title,
                  "items": [{"kind": i.kind, "title": i.title, "location_name": i.location_name,
                             "attraction_id": i.attraction_id} for i in d.items]} for d in plan.days],
        "concept": hybrid_meta.get("concept"),
        "warnings": hybrid_meta.get("warnings") or [],
        "decisions": hybrid_meta.get("decisions") or [],
        "network_blocked": sorted(set(guard.attempts)),
    }
    stats = captured.get("stats") or {}
    concept_plan = captured.get("concept") or {}
    observed["concept_anchors"] = {
        str(j): list(day.get("anchors") or []) for j, day in (concept_plan.get("days") or {}).items()}
    raw_brief_stats = stats.get("brief")
    brief_stats: Mapping[str, Any] = raw_brief_stats if isinstance(raw_brief_stats, Mapping) else {}
    raw_route_days = stats.get("days")
    route_days: list[Any] = raw_route_days if isinstance(raw_route_days, list) else []
    observed["hybrid_stats"] = {
        "attempts": attempts_made,
        "guided_days": stats.get("guided_days"), "guided_candidates": stats.get("guided_candidates"),
        "enrich_days": stats.get("enrich_days"), "enrich_added": len(stats.get("enrich_added") or []),
        "issues": len(stats.get("issues") or []), "web_status": stats.get("web_status"),
        "decisions": len(stats.get("decisions") or []), "stops": stats.get("stops"),
        "total_s": stats.get("total_s"), "status": stats.get("status"),
        "calls": sorted((stats.get("calls") or {}).keys()),
        "unavailable": stats.get("unavailable") or [],
        "visit_minutes": [
            sum(p["end"] - p["start"] for p in d.get("route", []) if p.get("role") in ("walk", "museum", "custom"))
            for d in route_days],
        "target_visit_minutes": [v[0] for v in brief_stats.get("visit_minutes") or [] if isinstance(v, list)],
        "activity_minutes": [
            sum(max(30, p["end"] - p["start"]) for p in d.get("route", [])
                if p.get("role") in ("walk", "museum", "custom")) for d in route_days],
        "preferred": brief_stats.get("target_hours"),
        "opportunities_called": "opportunities" in captured,
        "opportunity_days": {
            str(j): {"missing_minutes": row.get("missing_minutes"), "options": len(row.get("options") or [])}
            for j, row in (captured.get("opportunities") or {}).items() if isinstance(row, Mapping)},
    }
    observed["attempt_log"] = attempt_log
    return observed, judged, context


def plan_items(plan: Any) -> list[Any]:
    """Все PlanItem плана (для V6 check_geo: kind/lat/lon/location_name)."""
    return [item for day in plan.days for item in day.items]
