"""Интеграционный набор bookings: брони, кэш и prefetch на фикстурах MCP Туту (P4, docs/eval.md).

Путь продукта выполняется целиком: `POST /chat/prepare` → `prefetch.after_form` (фоновые поиски) →
`POST /trips/{id}/booking-search` (`booking_search.search_snapshot`, кэш `prefetch` 30 минут, ошибки 60 секунд,
single-flight по ключу) → `PATCH /trips/{id}/choice` (`choose_offer`, `create_checkout_link`) → `/chat`
(`run_agent`, `pick_tickets`/`pick_hotels`, `apply_plan`). Подменены только:

- **транспорт httpx** — `TutuFixtureNetwork` отвечает на JSON-RPC MCP (`initialize`, `notifications/*`,
  `tools/call`) по адресу `tutu_mcp_url` записанными ответами `eval/integration/fixtures/tutu/*.json`
  (`Fixtures.mcp`): успех (structuredContent / content[].text / SSE), пустая выдача, isError, ошибка JSON-RPC,
  HTTP 500, timeout. Клиент `app.tutu` (сессия, разбор, нормализация) — настоящий; незапланированный
  tools/call блокируется и валит сценарий;
- **часы кэша** — `PrefetchProbe` подставляет в `app.prefetch` модуль `time` со сдвигом (`steps[].clock_advance_s`):
  TTL 30 минут проверяется без ожидания. Прод-код не меняется;
- **наблюдение за кэшем** — обёртки `prefetch._start`/`prefetch.search` считают попадания (вернулась уже
  идущая/готовая задача) и промахи (новая задача → вызовы MCP).

После каждого шага раннер дожидается фоновых поисков (`settle`): вызовы MCP, запущенные шагом, относятся к нему,
и `expect.mcp_requests` сверяет их точно. `steps[].concurrent: N` — N одинаковых запросов параллельно; ответы MCP
придерживаются, пока все N запросов не вернулись (`TutuFixtureNetwork.hold`), так что single-flight проверяется
детерминированно.

Чистые проверки: `check_sections`, `check_mcp_requests`, `check_key_changed`, `check_choice`, `check_items_added`
(`invented_booking_facts`), `check_prompts`; итоги — `booking_summary` (сценарий) и `bookings_block` (отчёт).
"""
from __future__ import annotations

import asyncio
import json
import re
import time as _time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from app.eval.integration import SCENARIOS_DIR, FixtureNetwork

TUTU_DIR = SCENARIOS_DIR / "fixtures" / "tutu"
MCP_TOOLS = ("search_avia", "search_rail", "search_hotels", "create_checkout_link", "get_offer_details")
CHECKOUT_TOOL = "create_checkout_link"
SECTIONS = ("hotel", "outbound", "return")
# Статусы секций booking-search (booking_search.search_snapshot); FINAL — поиск завершён
SECTION_STATUSES = ("ready", "empty", "partial", "error", "loading", "unavailable", "disabled")
FINAL_STATUSES = ("ready", "empty", "partial", "error")
EXPECT_KEYS = frozenset({"sections", "mcp_requests", "search_key_changed", "choice_in_meta", "items_added", "cache",
                         "llm_prompt_contains"})
ITEMS_ADDED_KEYS = frozenset({"count", "kinds", "match_choice"})
STEP_KEYS = frozenset({"mcp", "concurrent", "clock_advance_s"})
MAX_CONCURRENT = 8
SESSION_ID = "eval-tutu-session"
SETTLE_TIMEOUT = 10.0   # с; фикстуры отвечают сразу — дольше ждать нечего (зависание = провал шага)
# Что набор bookings обязан проверить хотя бы в одном прошедшем сценарии (иначе — предупреждение в отчёте)
MUST_CHECK = {"cache": "кэш (повтор booking-search без новых вызовов MCP)",
              "refresh": "refresh (повторный поиск по запросу пользователя)",
              "choice": "выбор (choice в метаданных поездки)",
              "degradation": "деградацию (секции error/disabled)"}
# Поля результата сценария набора bookings (у остальных наборов их нет)
RESULT_KEYS = ("mcp_requests", "mcp_by_tool", "mcp_errors", "mcp_sessions", "mcp_fixtures", "cache_hits",
               "cache_misses", "checkout_links", "checkout_errors", "booking_sections", "booking_refresh_calls",
               "booking_cache_repeats", "choice_persisted", "unknown_ids_dropped")
_KEY = re.compile(r"^[0-9a-f]{64}$")
_PRICE = re.compile(r"(\d[\d\s ]*\d|\d)\s*(?:₽|руб)")


# ---------- схема сценария ----------

def validate_mcp(entries: Any, where: str) -> list[str]:
    """steps[].mcp: [{tool: инструмент MCP, args?: {поле: значение}, fixture: файл в fixtures/tutu/}]."""
    if not isinstance(entries, list):
        return [f"{where}.mcp: список"]
    errors = []
    for j, entry in enumerate(entries):
        at = f"{where}.mcp[{j}]"
        if not isinstance(entry, dict):
            errors.append(f"{at}: объект")
            continue
        if entry.get("tool") not in MCP_TOOLS:
            errors.append(f"{at}.tool: одно из {list(MCP_TOOLS)}")
        if "args" in entry and not isinstance(entry["args"], dict):
            errors.append(f"{at}.args: {{поле: значение}} — подмножество аргументов вызова")
        fixture = entry.get("fixture")
        if not isinstance(fixture, str) or not fixture.endswith(".json") or "/" in fixture or "\\" in fixture:
            errors.append(f"{at}.fixture: имя файла в fixtures/tutu/")
        elif not (TUTU_DIR / fixture).is_file():
            errors.append(f"{at}.fixture: нет файла fixtures/tutu/{fixture}")
        else:
            declared = json.loads((TUTU_DIR / fixture).read_text(encoding="utf-8")).get("tool")
            if declared and declared != entry.get("tool"):
                errors.append(f"{at}: фикстура {fixture} — ответ {declared}, а не {entry.get('tool')}")
        unknown = set(entry) - {"tool", "args", "fixture", "note"}
        if unknown:
            errors.append(f"{at}: неизвестные поля {sorted(unknown)}")
    return errors


def _counts(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in value.items())


def validate_expect(expect: Mapping[str, Any], where: str) -> list[str]:
    """expect.sections, mcp_requests, search_key_changed, choice_in_meta, items_added, cache, llm_prompt_contains."""
    errors = []
    sections = expect.get("sections")
    if sections is not None and not (isinstance(sections, dict) and set(sections) <= set(SECTIONS)
                                     and all(v in SECTION_STATUSES for v in sections.values())):
        errors.append(f"{where}.expect.sections: {{{'|'.join(SECTIONS)}: {'|'.join(SECTION_STATUSES)}}}")
    mcp: Any = expect.get("mcp_requests")
    if "mcp_requests" in expect and not (type(mcp) is int and mcp >= 0 or _counts(mcp) and set(mcp) <= set(MCP_TOOLS)):
        errors.append(f"{where}.expect.mcp_requests: целое ≥ 0 или {{инструмент: точное число}}")
    changed = expect.get("search_key_changed")
    if changed is not None and not (isinstance(changed, dict) and changed and set(changed) <= set(SECTIONS)
                                    and all(isinstance(v, bool) for v in changed.values())):
        errors.append(f"{where}.expect.search_key_changed: {{секция: bool}}")
    choice = expect.get("choice_in_meta")
    if choice is not None and not (isinstance(choice, dict) and choice and set(choice) <= set(SECTIONS) and all(
            v is None or isinstance(v, str) or isinstance(v, dict) and "id" in v for v in choice.values())):
        errors.append(f"{where}.expect.choice_in_meta: {{секция: id | null | {{id, поле: значение}}}}")
    added = expect.get("items_added")
    if added is not None:
        if not isinstance(added, dict) or set(added) - ITEMS_ADDED_KEYS:
            errors.append(f"{where}.expect.items_added: поля из {sorted(ITEMS_ADDED_KEYS)}")
        elif "count" in added and not (type(added["count"]) is int and added["count"] >= 0) \
                or "kinds" in added and not _counts(added["kinds"]) \
                or added.get("match_choice", True) is not True:
            errors.append(f"{where}.expect.items_added: count — int, kinds — {{kind: int}}, match_choice — true")
    cache = expect.get("cache")
    if cache is not None and not (_counts(cache) and cache and set(cache) <= {"hits", "misses"}):
        errors.append(f"{where}.expect.cache: {{hits?: int, misses?: int}}")
    prompts = expect.get("llm_prompt_contains")
    if prompts is not None and not (isinstance(prompts, dict) and prompts and all(
            isinstance(v, list) and v and all(isinstance(s, str) and s for s in v) for v in prompts.values())):
        errors.append(f"{where}.expect.llm_prompt_contains: {{label: [подстрока]}}")
    return errors


def validate_step(step: Mapping[str, Any], where: str, tutu: bool) -> list[str]:
    """Поля шага набора bookings: mcp (нужен tutu=true), concurrent, clock_advance_s; expect кэша/MCP — только tutu."""
    errors = []
    if "mcp" in step:
        errors += validate_mcp(step["mcp"], where)
    concurrent: Any = step.get("concurrent")
    if "concurrent" in step and not (type(concurrent) is int and 2 <= concurrent <= MAX_CONCURRENT):
        errors.append(f"{where}.concurrent: целое 2…{MAX_CONCURRENT} (одинаковые запросы параллельно)")
    advance: Any = step.get("clock_advance_s")
    if "clock_advance_s" in step and not (type(advance) in (int, float) and advance > 0):
        errors.append(f"{where}.clock_advance_s: число секунд > 0 (сдвиг часов кэша prefetch)")
    expect: Any = step.get("expect") if isinstance(step.get("expect"), dict) else {}
    needs = [k for k in ("mcp", "concurrent", "clock_advance_s") if k in step]
    needs += [f"expect.{k}" for k in ("mcp_requests", "cache") if k in expect]
    if needs and not tutu:
        errors.append(f"{where}: {', '.join(needs)} — только в сценарии с tutu=true")
    return errors


# ---------- MCP Туту на фикстурах ----------

def mcp_result(spec: Mapping[str, Any]) -> dict:
    """result JSON-RPC для tools/call по фикстуре: structured → structuredContent (+ тот же JSON текстом),
    text → только content[].text, result → как есть (isError и т.п.)."""
    if "result" in spec:
        return dict(spec["result"])
    if "structured" in spec:
        text = json.dumps(spec["structured"], ensure_ascii=False)
        return {"structuredContent": spec["structured"], "content": [{"type": "text", "text": text}]}
    if "text" in spec:
        return {"content": [{"type": "text", "text": json.dumps(spec["text"], ensure_ascii=False)}]}
    return {}


def mcp_outcome(spec: Mapping[str, Any]) -> str:
    """ok | error — как вызов закончится для клиента Туту (ошибкой — HTTP ≥ 400, timeout, JSON-RPC error, isError).

    >>> mcp_outcome({"structured": {}}), mcp_outcome({"status": 500}), mcp_outcome({"result": {"isError": True}})
    ('ok', 'error', 'error')
    """
    failed = (spec.get("raise") or spec.get("rpc_error") or int(spec.get("status") or 200) >= 400
              or (spec.get("result") or {}).get("isError"))
    return "error" if failed else "ok"


class TutuFixtureNetwork(FixtureNetwork):
    """Сеть набора bookings: MCP Туту (`POST tutu_mcp_url`) отвечает фикстурами, остальное заблокировано.

    `initialize` выдаёт сессию (заголовок mcp-session-id), `notifications/*` — 202, `tools/call` — ответ
    `Fixtures.mcp(tool, args)`; нет записи шага — запрос блокируется (ConnectError → TutuError в продукте) и
    попадает в `Fixtures.mcp_unexpected`. `mcp` — обслуженные tools/call (tool, fixture, outcome); `sessions` —
    сколько раз клиент открыл сессию.
    """

    def __init__(self, fixtures: Any) -> None:
        super().__init__(fixtures)
        self.mcp: list[dict] = []
        self.sessions = 0
        self._hold: asyncio.Event | None = None

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Придержать ответы MCP до выхода из блока: параллельные запросы шага успевают опросить кэш раньше,
        чем фоновый поиск завершится (single-flight без гонки)."""
        event = asyncio.Event()
        self._hold = event
        try:
            yield
        finally:
            self._hold = None
            event.set()

    async def respond_async(self, request: Any) -> Any:
        from app.config import get_settings
        url = str(request.url.copy_with(query=None))
        if request.method != "POST" or url != get_settings().tutu_mcp_url:
            return self.respond(request)
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return None
        if self._hold is not None:
            await self._hold.wait()
        return self.rpc(request, body if isinstance(body, dict) else {})

    def rpc(self, request: Any, body: Mapping[str, Any]) -> Any:
        import httpx

        from app.tutu import PROTOCOL_VERSION
        method, rid = body.get("method"), body.get("id")
        if method == "initialize":
            self.sessions += 1
            self.served.append("tutu_session")
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                "serverInfo": {"name": "tutu-eval-fixture", "version": "1"}}},
                headers={"mcp-session-id": SESSION_ID}, request=request)
        if isinstance(method, str) and method.startswith("notifications/"):
            return httpx.Response(202, request=request)
        if method != "tools/call":
            return None
        params = body.get("params") or {}
        tool, args = str(params.get("name")), params.get("arguments") or {}
        spec = self.fixtures.mcp(tool, args if isinstance(args, dict) else {})
        if spec is None:
            return None
        self.mcp.append({"tool": tool, "fixture": spec["fixture"], "outcome": mcp_outcome(spec)})
        self.served.append("tutu_mcp")
        if spec.get("raise") == "timeout":
            raise httpx.ReadTimeout("integration eval: записанный timeout MCP Туту", request=request)
        if spec.get("raise"):
            raise httpx.ConnectError(f"integration eval: записанный сбой MCP Туту ({spec['raise']})", request=request)
        status = int(spec.get("status") or 200)
        if status >= 400:
            return httpx.Response(status, json=spec.get("body"), request=request)
        message = ({"jsonrpc": "2.0", "id": rid, "error": spec["rpc_error"]} if "rpc_error" in spec
                   else {"jsonrpc": "2.0", "id": rid, "result": mcp_result(spec)})
        if spec.get("sse"):
            data = "event: message\ndata: " + json.dumps(message, ensure_ascii=False) + "\n\n"
            return httpx.Response(200, content=data.encode(), headers={"content-type": "text/event-stream"},
                                  request=request)
        return httpx.Response(200, json=message, request=request)


# ---------- кэш prefetch: часы, попадания, фоновые задачи ----------

class PrefetchProbe:
    """Часы и счётчики кэша `app.prefetch` на время сценария (`installed`).

    `offset` — сдвиг часов кэша (секунды): `prefetch.time` подменяется этим объектом, у которого есть только
    `monotonic()`; event loop и остальной код живут по настоящему времени. `hits` — опрос кэша вернул уже
    существующую задачу (идущую или готовую), `misses` — запущена новая (дальше — вызовы MCP).
    """

    def __init__(self) -> None:
        self.offset = 0.0
        self.hits = 0
        self.misses = 0

    def monotonic(self) -> float:
        return _time.monotonic() + self.offset

    @contextmanager
    def installed(self) -> Iterator[PrefetchProbe]:
        import app.prefetch as prefetch
        original: dict[str, Any] = {"_start": prefetch._start, "search": prefetch.search, "time": prefetch.time}
        probe = self

        def start(kind: str, args: dict, *, retry: bool = False) -> asyncio.Task:
            before = prefetch._cache.get(prefetch._key(kind, args))
            task = original["_start"](kind, args, retry=retry)
            if before is not None and before[1] is task:
                probe.hits += 1
            else:
                probe.misses += 1
            return task

        async def search(kind: str, args: dict) -> dict:
            misses = probe.misses
            found = await original["search"](kind, args)
            if probe.misses == misses:   # ответ из кэша (в т.ч. отфильтрованный локально), без новой задачи
                probe.hits += 1
            return found

        replacements = {"_start": start, "search": search, "time": self}
        for name, value in replacements.items():
            setattr(prefetch, name, value)
        try:
            yield self
        finally:
            for name, value in original.items():
                setattr(prefetch, name, value)


async def settle(timeout: float = SETTLE_TIMEOUT) -> int:
    """Дождаться фоновых поисков prefetch (запущенных шагом). Возвращает число не завершившихся за timeout."""
    import app.prefetch as prefetch
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        pending = {task for _, task in list(prefetch._cache.values()) if not task.done()}
        if not pending:
            break
        left = deadline - loop.time()
        if left <= 0:
            return len(pending)
        await asyncio.wait(pending, timeout=left)
    await asyncio.sleep(0)   # done-колбэки prefetch (время завершения в кэше) — до проверок шага
    return 0


async def reset_state() -> None:
    """Перед сценарием: пустой кэш prefetch и новый клиент MCP (сессия открывается заново, id с 1)."""
    import itertools

    import app.prefetch as prefetch
    from app.tutu import tutu
    prefetch._cache.clear()   # задачи прошлых сценариев (и закрытого event loop прошлого набора)
    client, tutu._client = tutu._client, None
    tutu._session_id = None
    tutu._ids = itertools.count(1)
    tutu._lock = asyncio.Lock()
    if client is not None:
        try:
            await client.aclose()
        except RuntimeError:   # клиент прошлого event loop
            pass


# ---------- проверки (чистые) ----------

def is_booking_search(path: str) -> bool:
    return path.split("?")[0].endswith("/booking-search")


def is_choice(path: str) -> bool:
    return path.split("?")[0].endswith("/choice")


def section_statuses(body: Any) -> dict[str, str]:
    """{секция: status} ответа booking-search (пусто, если это не он)."""
    if not isinstance(body, dict):
        return {}
    return {s: str(body[s].get("status")) for s in SECTIONS if isinstance(body.get(s), dict)}


def section_keys(body: Any) -> dict[str, str | None]:
    if not isinstance(body, dict):
        return {}
    return {s: body[s].get("key") for s in SECTIONS if isinstance(body.get(s), dict)}


def check_sections(spec: Mapping[str, str], body: Any) -> list[str]:
    """expect.sections: статус каждой секции; у ready — непустые варианты и search_key (sha256).

    >>> check_sections({"hotel": "ready"}, {"hotel": {"status": "ready", "key": "0" * 64, "result": {"items": [1]}}})
    []
    """
    got = section_statuses(body)
    fails = []
    for section, want in spec.items():
        if got.get(section) != want:
            fails.append(f"sections.{section}={got.get(section)!r}, ожидали {want!r}")
            continue
        if want == "ready":
            row = body[section]
            if not (row.get("result") or {}).get("items"):
                fails.append(f"sections.{section}: ready без вариантов")
            if not _KEY.match(str(row.get("key") or "")):
                fails.append(f"sections.{section}: нет search_key")
    return fails


def _by_tool(served: list[Mapping[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(str(w["tool"]) for w in served).items()))


def check_mcp_requests(want: int | Mapping[str, int], served: list[Mapping[str, Any]]) -> list[str]:
    """expect.mcp_requests: точное число tools/call шага — всего (int) или по инструментам (не названные — 0).

    >>> check_mcp_requests({"search_rail": 2}, [{"tool": "search_rail"}, {"tool": "search_hotels"}])
    ['mcp_requests: search_hotels×1, search_rail×1, ожидали search_rail×2']
    """
    got = _by_tool(served)
    shown = ", ".join(f"{t}×{n}" for t, n in got.items()) or "—"
    if isinstance(want, int):
        return [] if len(served) == want else [f"mcp_requests={len(served)} ({shown}), ожидали {want}"]
    if all(got.get(t, 0) == want.get(t, 0) for t in {*got, *want}):
        return []
    return [f"mcp_requests: {shown}, ожидали " + (", ".join(f"{t}×{n}" for t, n in sorted(want.items()) if n) or "0")]


def check_key_changed(spec: Mapping[str, bool], before: Mapping[str, Any] | None, body: Any) -> list[str]:
    """expect.search_key_changed: ключ секции изменился (true) или нет (false) с прошлого booking-search."""
    if before is None:
        return ["search_key_changed: в сценарии не было предыдущего booking-search"]
    now = section_keys(body)
    fails = []
    for section, want in spec.items():
        old, new = before.get(section), now.get(section)
        if old is None or new is None:
            fails.append(f"search_key_changed.{section}: нет ключа (было {old!r}, стало {new!r})")
        elif (old != new) != want:
            fails.append(f"search_key_changed.{section}: {'изменился' if old != new else 'тот же'}, ожидали "
                         f"{'изменился' if want else 'тот же'}")
    return fails


def choice_of(meta: Mapping[str, Any], kind: str) -> Any:
    return meta.get("hotel_choice") if kind == "hotel" else (meta.get("ticket_choice") or {}).get(kind)


def check_choice(spec: Mapping[str, Any], meta: Mapping[str, Any]) -> list[str]:
    """expect.choice_in_meta: выбор в trips.meta (hotel_choice / ticket_choice[kind]) — id или {id, поле: значение};
    null — выбора нет. Служебный checkout_ref в выбор не попадает.

    >>> check_choice({"hotel": "h-1", "outbound": None}, {"hotel_choice": {"id": "h-1"}})
    []
    """
    fails = []
    for kind, want in spec.items():
        got = choice_of(meta, kind)
        if want is None:
            if got:
                fails.append(f"choice_in_meta.{kind}: есть выбор {got.get('id')!r}, ожидали без выбора")
            continue
        fields = {"id": want} if isinstance(want, str) else dict(want)
        if not isinstance(got, dict):
            fails.append(f"choice_in_meta.{kind}: выбора нет, ожидали {fields['id']!r}")
            continue
        fails += [f"choice_in_meta.{kind}.{k}={got.get(k)!r}, ожидали {v!r}"
                  for k, v in fields.items() if got.get(k) != v]
        if "checkout_ref" in got:
            fails.append(f"choice_in_meta.{kind}: в выборе служебный checkout_ref")
    return fails


def _norm(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def _ticket_numbers(ticket: Mapping[str, Any]) -> list[str]:
    """Номера рейсов/поездов билета без названия бренда: «024А «Татарстан»» → ["024А"]."""
    return [part.split()[0] for part in str(ticket.get("number") or "").split(",") if part.split()]


def _prices(text: str) -> list[float]:
    return [float(re.sub(r"\D", "", m)) for m in _PRICE.findall(text)]


def invented_booking_facts(rows: Sequence[Mapping[str, Any]], meta: Mapping[str, Any]) -> list[str]:
    """Пункты маршрута про дорогу и жильё, не подкреплённые выбором пользователя (trips.meta).

    transport — должен назвать номер выбранного билета, время начала = время отправления этого билета, цена (если
    названа) = price_total билета; stay — название выбранного отеля, цена = price_total отеля.

    >>> meta = {"ticket_choice": {"outbound": {"number": "024А «Т»", "departure_at": "2030-06-14T08:10:00",
    ...                                        "price_total": 8400}}}
    >>> invented_booking_facts([{"id": 1, "kind": "transport", "title": "Поезд 024А", "start_time": "08:10:00"}], meta)
    []
    >>> invented_booking_facts([{"id": 2, "kind": "transport", "title": "Поезд 024А за 5000 ₽",
    ...                          "start_time": "09:00"}], meta)
    ['#2 «Поезд 024А за 5000 ₽»: время 09:00 ≠ отправлению 08:10', '#2 «Поезд 024А за 5000 ₽»: цена 5000 ₽ ≠ 8400']
    """
    tickets = [t for t in (meta.get("ticket_choice") or {}).values() if isinstance(t, dict)]
    hotel = meta.get("hotel_choice") if isinstance(meta.get("hotel_choice"), dict) else None
    fails = []
    for row in rows:
        label = f"#{row.get('id')} «{row.get('title')}»"
        text = " ".join(str(row.get(k) or "") for k in ("title", "description", "location_name"))
        prices = _prices(text)
        if row.get("kind") == "transport":
            ticket = next((t for t in tickets if any(_norm(n) in _norm(text) for n in _ticket_numbers(t))), None)
            if ticket is None:
                fails.append(f"{label}: билет не из выбора пользователя")
                continue
            departure = str(ticket.get("departure_at") or "")[11:16]
            start = str(row.get("start_time") or "")[:5]
            if start and start != departure:
                fails.append(f"{label}: время {start} ≠ отправлению {departure}")
            fails += [f"{label}: цена {p:g} ₽ ≠ {ticket.get('price_total')}" for p in prices
                      if p != ticket.get("price_total")]
        elif row.get("kind") == "stay":
            if hotel is None or _norm(hotel.get("name")) not in _norm(text):
                fails.append(f"{label}: отель не из выбора пользователя")
                continue
            fails += [f"{label}: цена {p:g} ₽ ≠ {hotel.get('price_total')}" for p in prices
                      if p != hotel.get("price_total")]
    return fails


def check_items_added(spec: Mapping[str, Any], before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]],
                      meta: Mapping[str, Any]) -> list[str]:
    """expect.items_added: пункты, появившиеся за шаг (по id) — число, виды и (match_choice) соответствие выбору."""
    known = {r["id"] for r in before}
    added = [r for r in after if r["id"] not in known]
    fails = []
    if "count" in spec and len(added) != spec["count"]:
        fails.append(f"items_added={len(added)}, ожидали {spec['count']}")
    kinds = Counter(str(r.get("kind")) for r in added)
    for kind, n in (spec.get("kinds") or {}).items():
        if kinds.get(kind, 0) != n:
            fails.append(f"items_added.{kind}={kinds.get(kind, 0)}, ожидали {n}")
    if spec.get("match_choice"):
        fails += [f"items_added: {x}" for x in invented_booking_facts(added, meta)]
    return fails


def check_prompts(spec: Mapping[str, list[str]], prompts: Mapping[str, list[str]]) -> list[str]:
    """expect.llm_prompt_contains: промпт вызова LLM с этим label (за шаг) содержит каждую подстроку."""
    fails = []
    for label, needles in spec.items():
        texts = prompts.get(label) or []
        if not texts:
            fails.append(f"llm_prompt_contains: вызова {label} не было")
            continue
        fails += [f"промпт {label} без {n!r}" for n in needles if not any(n in t for t in texts)]
    return fails


# ---------- итоги ----------

def step_info(path: str, request_json: Any, bodies: list[Any], served: list[dict], hits: int) -> dict:
    """Что шаг сделал с бронированием (для booking_summary): статусы секций, refresh, повтор из кэша."""
    info: dict = {"mcp": served}
    if not is_booking_search(path):
        return info
    statuses: Counter = Counter()
    for body in bodies:
        statuses.update(section_statuses(body).values())
    refresh = isinstance(request_json, dict) and bool(request_json.get("refresh"))
    info.update(sections=dict(statuses), refresh_calls=len(served) if refresh else 0,
                cache_repeat=int(not refresh and not served and hits > 0 and bool(statuses)))
    return info


def booking_summary(infos: Sequence[Mapping[str, Any]], network: TutuFixtureNetwork, probe: PrefetchProbe,
                    events: Sequence[Mapping[str, Any]]) -> dict:
    """Поля результата сценария набора bookings (RESULT_KEYS)."""
    served = [w for i in infos for w in i.get("mcp") or []]
    sections: Counter = Counter()
    for i in infos:
        sections.update(i.get("sections") or {})
    checkout = [w for w in served if w["tool"] == CHECKOUT_TOOL]
    return {
        "mcp_requests": len(served), "mcp_by_tool": _by_tool(served),
        "mcp_errors": sum(1 for w in served if w["outcome"] == "error"), "mcp_sessions": network.sessions,
        "mcp_fixtures": [str(w["fixture"]) for w in served],
        "cache_hits": probe.hits, "cache_misses": probe.misses,
        "checkout_links": sum(1 for w in checkout if w["outcome"] == "ok"),
        "checkout_errors": sum(1 for w in checkout if w["outcome"] == "error"),
        "booking_sections": dict(sorted(sections.items())),
        "booking_refresh_calls": sum(int(i.get("refresh_calls") or 0) for i in infos),
        "booking_cache_repeats": sum(int(i.get("cache_repeat") or 0) for i in infos),
        "choice_persisted": sum(int(i.get("choice_ok") or 0) for i in infos),
        "unknown_ids_dropped": sum(int(e.get("unknown_ids") or 0) for e in events
                                   if e.get("event") == "agent_postcheck"),
    }


def bookings_block(results: Sequence[Mapping[str, Any]]) -> dict | None:
    """report["bookings"]: итоги набора bookings; нет таких сценариев — None. missing — что из MUST_CHECK не
    встретилось ни в одном прошедшем сценарии."""
    rows = [r for r in results if "mcp_requests" in r]
    if not rows:
        return None
    passed = [r for r in rows if r.get("pass")]
    sections: Counter = Counter()
    tools: Counter = Counter()
    for r in rows:
        sections.update(r.get("booking_sections") or {})
        tools.update(r.get("mcp_by_tool") or {})
    seen = {"cache": any(r.get("booking_cache_repeats") for r in passed),
            "refresh": any(r.get("booking_refresh_calls") for r in passed),
            "choice": any(r.get("choice_persisted") for r in passed),
            "degradation": any((r.get("booking_sections") or {}).get(s) for r in passed for s in ("error", "disabled"))}
    total = sum(int(r["mcp_requests"]) for r in rows)
    return {"scenarios": len(rows), "mcp_calls": total, "by_tool": dict(sorted(tools.items())),
            "mcp_errors": sum(int(r.get("mcp_errors") or 0) for r in rows),
            "sessions": sum(int(r.get("mcp_sessions") or 0) for r in rows),
            "sections": dict(sorted(sections.items())),
            **{k: sum(int(r.get(k) or 0) for r in rows) for k in ("cache_hits", "cache_misses", "checkout_links",
                                                                   "checkout_errors", "choice_persisted",
                                                                   "unknown_ids_dropped")},
            "checked": seen, "missing": [MUST_CHECK[k] for k, ok in seen.items() if not ok]}


def ready_rate(sections: Mapping[str, int]) -> float | None:
    """Доля ready среди завершённых секций (ready, empty, partial, error); loading/disabled/unavailable — не поиск.

    >>> ready_rate({"ready": 3, "error": 1, "loading": 5})
    0.75
    """
    done = sum(int(sections.get(s) or 0) for s in FINAL_STATUSES)
    return round(int(sections.get("ready") or 0) / done, 4) if done else None
