"""Фикстуры внешних сервисов eval: поиск Туту (билеты/отели) и геокодинг карточек мест для golden-прогона;
каталог `public.attractions`, Nominatim, Overpass и Википедия — для интеграционного набора routes
(`attractions`, `geocode`, `osm_places`, `wiki_places`; отдаёт их `app.eval.integration.FixtureNetwork`);
  записанные ответы платного веб-поиска polza и доп. геокодер для набора web (`web_search`, `use_places`,
  `wiki_titles`; отдаёт их `app.eval.integration.WebFixtureNetwork`); ответы инструментов MCP Туту для набора
  bookings (`mcp`; отдаёт их `app.eval.bookings.TutuFixtureNetwork`); канонические ответы нового
  гибридного планировщика (`use_hybrid`, `hybrid_answer`; отдаёт их `FixtureNetwork` на запросы
  `app.hybrid.provider.Client` к polza.ai по label `concept`, `days_N`, `repair`, `enrich`, `review`, `web`).

Раннер (`scripts/eval_run.py`) передаёт методы `Fixtures` в прод-код явно — `run_agent(..., search=)`,
`answer_question(..., place_lookup=)` — вместо подмены модулей через `unittest.mock.patch`.

Пример::

    fx = Fixtures()
    fx.use({"search_tickets": "fixtures/tickets_msk_kzn.json"})      # tool_fixtures сценария
    found = await fx.search("tickets", {"direction": "outbound", "date": "2030-05-04", "passengers": 2})
    fx.served   # [{"tool": "search_tickets", "fixture": …, "results": […]}] — контекст для судьи

Без IO, кроме чтения JSON-фикстур из `eval/`. `app.prefetch` импортируется лениво (фильтры билетов),
чтобы модуль можно было импортировать до настройки окружения прогона.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parents[2] / "eval"
TOOLS = {"tickets": "search_tickets", "hotels": "search_hotels"}
_TICKET_DROP = ("departure_time", "arrival_time", "arrival_day_offset", "price_per_person")


def _upcoming(value: Any, default_days: int = 0) -> date:
    """Дата из аргумента инструмента (YYYY-MM-DD…) или сегодня + default_days."""
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return date.today() + timedelta(days=default_days)


def _hotel_matches(h: Mapping[str, Any], args: Mapping[str, Any]) -> bool:
    """Фильтры search_hotels (как их применил бы поиск Туту)."""
    try:
        if args.get("price_max_per_night") and h["price_per_night"] > float(args["price_max_per_night"]):
            return False
        if args.get("stars") and h.get("stars") not in args["stars"]:
            return False
        if args.get("breakfast_included") and not h.get("breakfast"):
            return False
        if args.get("free_cancellation") and not h.get("free_cancellation"):
            return False
        if args.get("min_rating") and (h.get("rating") or 0) < float(args["min_rating"]):
            return False
    except (TypeError, ValueError):
        pass
    return True


def compact(found: Mapping[str, Any]) -> list[dict]:
    """Выжимка результатов поиска для контекста судьи (опора для критерия grounded)."""
    if "items" in found:
        return [{k: t.get(k) for k in ("id", "mode", "carrier", "number", "departure_at", "arrival_at",
                                       "duration_min", "transfers", "price_total")} for t in found["items"]]
    return [{k: h.get(k) for k in ("id", "name", "stars", "rating", "address", "price_total", "breakfast",
                                   "free_cancellation")} for h in found.get("hotels") or []]


def tickets_from(data: Mapping[str, Any], args: Mapping[str, Any]) -> dict:
    """Ответ search_tickets по фикстуре: дата и пассажиры — из аргументов, фильтры — как в prefetch."""
    from app.prefetch import _filter_tickets  # те же фильтры цены/пересадок/сортировки, что в проде

    direction = "return" if args.get("direction") == "return" else "outbound"
    day = _upcoming(args.get("date"), 5)
    people = max(1, int(args.get("passengers") or 1))
    items = []
    for t in data.get(direction) or []:
        arrival = day + timedelta(days=t.get("arrival_day_offset") or 0)
        items.append({**{k: v for k, v in t.items() if k not in _TICKET_DROP},
                      "departure_at": f"{day}T{t['departure_time']}:00",
                      "arrival_at": f"{arrival}T{t['arrival_time']}:00",
                      "price_total": t["price_per_person"] * people, "passengers": people})
    if args.get("mode") in ("avia", "rail"):
        items = [t for t in items if t["mode"] == args["mode"]]
    found = {"direction": direction, "origin": args.get("origin"), "destination": args.get("destination"),
             "date": str(day), "passengers": people, "items": items, "errors": None}
    return _filter_tickets(found, dict(args))


def hotels_from(data: Mapping[str, Any], args: Mapping[str, Any]) -> dict:
    """Ответ search_hotels по фикстуре: цена за все ночи между check_in и check_out."""
    ci = _upcoming(args.get("check_in"), 5)
    co = _upcoming(args.get("check_out"), 6)
    nights = max(1, (co - ci).days)
    hotels = [{**{k: v for k, v in h.items() if k != "price_per_night"},
               "price_total": h["price_per_night"] * nights, "lat": None, "lon": None, "photo": None,
               "photos": []} for h in data.get("hotels") or [] if _hotel_matches(h, args)]
    return {"city": args.get("city"), "check_in": str(ci), "check_out": str(co), "nights": nights,
            "adults": args.get("adults") or 1, "hotels": hotels}


class Fixtures:
    """Внешние сервисы прогона, отвечающие фикстурами.

    `use(tool_fixtures)` — перед каждым сценарием (сбрасывает `served`); `search` и `place_lookup`
    передаются в прод-код как зависимости. Поиск без фикстуры для инструмента — пустая выдача.
    """

    def __init__(self, eval_dir: Path = EVAL_DIR) -> None:
        self.eval_dir = Path(eval_dir)
        self.tool_fixtures: dict[str, str] = {}   # имя инструмента → путь фикстуры относительно eval/
        self.served: list[dict] = []              # что «поиск» отдал в этом сценарии (для судьи)
        self.route_sources: dict[str, set[str]] = {"osm": set(), "wikipedia": set()}   # use_sources
        self._route_cache: dict[str, dict] = {}
        self.extra_places: list[dict] = []        # sources.places сценария: доп. ответы Nominatim/Википедии
        self.web_queue: list[dict] = []           # ответы веб-поиска шага (steps[].web), расходуются по порядку
        self.web_unexpected: list[str] = []       # запросы веб-поиска без записи в шаге
        self.mcp_queue: list[dict] = []           # ответы MCP Туту шага (steps[].mcp), каждый — один раз
        self.mcp_unexpected: list[str] = []       # tools/call без записи в шаге
        self.hybrid_queue: list[dict] = []        # ответы hybrid-планировщика шага (steps[].hybrid)
        self.hybrid_unexpected: list[str] = []    # запросы provider без записи в шаге

    def use(self, tool_fixtures: Mapping[str, str] | None) -> None:
        """Фикстуры сценария (`tool_fixtures` из golden) и пустой журнал выдачи."""
        self.tool_fixtures = dict(tool_fixtures or {})
        self.served = []

    def _load(self, tool: str) -> tuple[str | None, dict]:
        rel = self.tool_fixtures.get(tool)
        return rel, json.loads((self.eval_dir / rel).read_text(encoding="utf-8")) if rel else {}

    def lookup(self, kind: str, args: Mapping[str, Any]) -> dict:
        """Синхронный ответ поиска `kind` ("tickets" | "hotels") в формате tutu/prefetch; пишет в `served`."""
        tool = TOOLS["tickets" if kind == "tickets" else "hotels"]
        rel, data = self._load(tool)
        found = tickets_from(data, args) if kind == "tickets" else hotels_from(data, args)
        self.served.append({"tool": tool, "fixture": rel, "results": compact(found)})
        return found

    async def search(self, kind: str, args: dict) -> dict:
        """Замена `app.prefetch.search` для `run_agent(..., search=)`."""
        return self.lookup(kind, args)

    async def place_lookup(self, *_args: Any, **_kwargs: Any) -> None:
        """Замена `app.places.find_place` для `answer_question(..., place_lookup=)`: геокодинг выключен."""
        return None

    # ---- каталог и внешние источники мест (интеграционный набор routes) ----
    # Данные — eval/integration/fixtures/{attractions,osm,wikipedia}.json. Какие источники «знают» город,
    # решает сценарий (`use_sources`): один и тот же город может быть только в OSM, только в Википедии или в обоих.

    def use_sources(self, sources: Mapping[str, Any] | None) -> None:
        """Источники сценария: {"osm": [города с POI Overpass], "wikipedia": [города со статьями]}.

        Геокодинг (Nominatim) знает все города фикстуры: «город существует» не зависит от сценария.
        """
        sources = sources or {}
        self.route_sources = {"osm": {_norm(c) for c in sources.get("osm") or []},
                              "wikipedia": {_norm(c) for c in sources.get("wikipedia") or []}}
        self.use_places(sources.get("places"))

    def _route_file(self, name: str) -> dict:
        if name not in self._route_cache:
            self._route_cache[name] = json.loads((self.routes_dir / f"{name}.json").read_text(encoding="utf-8"))
        return self._route_cache[name]

    @property
    def routes_dir(self) -> Path:
        return self.eval_dir / "integration" / "fixtures"

    def attractions(self) -> list[dict]:
        """Строки public.attractions: id `<slug>_<NNN>`, rank — порядок места в списке города.

        Колонки — как в продовой таблице (`app/routers/catalog.py`, `app/catalog_data.py`,
        `app/multicity_data.py`): id, location, country, rank, name, category, description,
        latitude, longitude, photo_path.
        """
        rows = []
        for city, spec in self._route_file("attractions")["cities"].items():
            for rank, place in enumerate(spec["places"], 1):
                rows.append({"id": f"{spec['slug']}_{rank:03d}", "location": city,
                             "country": spec.get("country", "Россия"), "rank": rank, "name": place["name"],
                             "category": place.get("category"), "description": place.get("description"),
                             "latitude": place["latitude"], "longitude": place["longitude"],
                             "photo_path": place.get("photo_path")})
        return rows

    def geocode(self, query: str) -> list[dict]:
        """Ответ Nominatim на запрос `q` (нормализованное совпадение); неизвестный город — пустой список."""
        found = {_norm(k): v for k, v in self._route_file("osm")["geocode"].items()}
        found.update(self._extra("geocode"))   # sources.places сценария (набор web)
        return json.loads(json.dumps(found.get(_norm(query), [])))

    def _allowed(self, source: str, city: str | None) -> bool:
        return bool(city) and _norm(city) in self.route_sources.get(source, set())

    def osm_places(self, city: str | None) -> list[dict]:
        """elements ответа Overpass для города (если сценарий включил OSM для него), иначе пусто."""
        if not self._allowed("osm", city):
            return []
        places = {_norm(k): v for k, v in self._route_file("osm")["places"].items()}
        return json.loads(json.dumps(places.get(_norm(city), [])))

    def wiki_places(self, city: str | None, lang: str = "ru") -> list[dict]:
        """pages ответа API Википедии (geosearch/search) для города и языка, если сценарий включил Википедию."""
        if not self._allowed("wikipedia", city):
            return []
        places = {_norm(k): v for k, v in self._route_file("wikipedia")["places"].items()}
        return json.loads(json.dumps((places.get(_norm(city)) or {}).get(lang, [])))

    def city_at(self, lat: float, lon: float, radius_km: float = 15.0) -> str | None:
        """Город фикстуры, чей центр (из geocode) ближе всего к точке и не дальше radius_km."""
        best: tuple[float, str] | None = None
        for query, rows in self._route_file("osm")["geocode"].items():
            for row in rows[:1]:
                km = _km(lat, lon, float(row["lat"]), float(row["lon"]))
                if km <= radius_km and (best is None or km < best[0]):
                    best = (km, query.split(",")[0].strip())
        return best[1] if best else None

    def city_in_box(self, south: float, west: float, north: float, east: float) -> str | None:
        """Город фикстуры, центр которого внутри bbox запроса Overpass."""
        return self.city_at((south + north) / 2, (west + east) / 2, radius_km=30.0)

    # ---- Photon: заведения с адресами для гибридного планировщика ----
    # eval/integration/fixtures/photon.json: {"cities": {город: {"center": [lat, lon], "features": [...]}}}.
    # У каталога адресов нет (location_name в TripItem = адрес), поэтому «геопокрытие» V6 и реальные
    # приёмы пищи гибрида берутся из Photon-фикстуры. Ответ — GeoJSON features того же города; продукт
    # сам фильтрует по osm_value (restaurant/cafe/museum/park) и расстоянию.

    @property
    def photon_cities(self) -> dict:
        return self._route_file("photon")["cities"]

    def photon_city(self, lat: float, lon: float) -> str | None:
        """Город Photon-фикстуры, чей center ближе всего к точке (до 40 км), иначе None."""
        best: tuple[float, str] | None = None
        for city, spec in self.photon_cities.items():
            center = spec["center"]
            km = _km(lat, lon, float(center[0]), float(center[1]))
            if km <= 40.0 and (best is None or km < best[0]):
                best = (km, city)
        return best[1] if best else None

    def photon_features(self, city: str | None) -> list[dict]:
        """GeoJSON features Photon для города фикстуры (иначе пусто)."""
        spec = self.photon_cities.get(city or "")
        if not spec:
            return []
        return [
            {
                "type": "Feature",
                "properties": {
                    "name": f["name"], "osm_type": f["osm_type"], "osm_id": f["osm_id"],
                    "osm_value": f["osm_value"], "street": f.get("street", ""),
                    "housenumber": f.get("housenumber", ""), "district": f.get("district"),
                },
                "geometry": {"type": "Point", "coordinates": [f["lon"], f["lat"]]},
            }
            for f in spec["features"]
        ]

    # ---- платный веб-поиск polza (интеграционный набор web) ----
    # Записанные ответы `/chat/completions` с плагином web — eval/integration/fixtures/websearch/*.json:
    # {"status": 200|4xx|5xx, "body": полный JSON ответа} или {"raise": "timeout"|"connect"}.
    # Какие ответы получит шаг, решает сценарий (steps[].web): записи расходуются по порядку, каждая — один раз.

    def use_web(self, entries: list[Mapping[str, Any]] | None) -> None:
        """Ответы веб-поиска шага: [{"for": "chat"|"map", "name": подстрока запроса?, "fixture": файл}]."""
        self.web_queue = [{**e, "used": False} for e in entries or []]
        self.web_unexpected = []

    def web_leftovers(self) -> list[str]:
        """Записи шага, на которые не пришёл запрос (сценарий ждал платный вызов, а его не было)."""
        return [str(e["fixture"]) for e in self.web_queue if not e["used"]]

    def web_search(self, *, kind: str | None, text: str) -> dict | None:
        """Ответ на запрос polza с плагином web: первая неизрасходованная запись шага, у которой совпали
        `for` (chat — модель веб-поиска чата, map — модель поиска координат) и `name` (подстрока в тексте
        запроса: search_prompt плагина + последнее сообщение пользователя). Нет записи — None (запрос
        незапланирован: сеть его блокирует, сценарий падает)."""
        needle = _norm(text)
        for entry in self.web_queue:
            if entry["used"] or entry.get("for") != kind:
                continue
            if entry.get("name") and _norm(entry["name"]) not in needle:
                continue
            entry["used"] = True
            spec = json.loads((self.routes_dir / "websearch" / entry["fixture"]).read_text(encoding="utf-8"))
            return {"fixture": entry["fixture"], **spec}
        self.web_unexpected.append(f"{kind or '?'}: {text[:80]}")
        return None

    # ---- MCP Туту (интеграционный набор bookings) ----
    # Ответы инструментов MCP — eval/integration/fixtures/tutu/*.json: {"structured": …} (structuredContent),
    # {"text": …} (JSON в content[].text), {"result": …} (сырой result, например isError), {"rpc_error": …},
    # {"status": 5xx, "body": …} или {"raise": "timeout"|"connect"}; "sse": true — ответ text/event-stream.
    # Какие ответы получит шаг, решает сценарий (steps[].mcp): записи расходуются по порядку, каждая — один раз.

    def use_mcp(self, entries: list[Mapping[str, Any]] | None) -> None:
        """Ответы MCP шага: [{"tool": имя инструмента, "args"?: {поле: значение}, "fixture": файл}]."""
        self.mcp_queue = [{**e, "used": False} for e in entries or []]
        self.mcp_unexpected = []

    def mcp_leftovers(self) -> list[str]:
        """Записи шага, на которые не пришёл tools/call (сценарий ждал вызов MCP, а его не было)."""
        return [f"{e['tool']}:{e['fixture']}" for e in self.mcp_queue if not e["used"]]

    def mcp(self, tool: str, args: Mapping[str, Any]) -> dict | None:
        """Ответ на tools/call `tool` с аргументами `args`: первая неизрасходованная запись шага с тем же
        инструментом, у которой все поля `args` совпали (строки — без учёта регистра и «ё»). Нет записи — None
        (вызов незапланирован: транспорт его блокирует, сценарий падает). Строки ответа с `{поле}` получают
        значения аргументов вызова (ссылка checkout с id предложения)."""
        for entry in self.mcp_queue:
            if entry["used"] or entry.get("tool") != tool:
                continue
            if any(_norm(args.get(k)) != _norm(v) for k, v in (entry.get("args") or {}).items()):
                continue
            entry["used"] = True
            spec = json.loads((self.routes_dir / "tutu" / entry["fixture"]).read_text(encoding="utf-8"))
            return {"fixture": entry["fixture"], **_fill(spec, args)}
        shown = ", ".join(f"{k}={args[k]}" for k in sorted(args)[:6])
        self.mcp_unexpected.append(f"{tool}({shown})")
        return None

    # ---- гибридный планировщик (app.hybrid.provider → polza.ai) ----
    # Канонические ответы шага: [{"label": "concept"|"days_1"|"repair"|"enrich"|"review"|"web",
    #   "contains": подстрока контекста (необязательно), "response": JSON модели | "raw": текст |
    #   "error": "timeout"|"connect"}]. label — метка запроса provider без префикса города
    #   (`stage = <код города>-<label>`): concept, days_<первый день батча>, repair, enrich, review, web.
    #   Метка одна на шаг; порядок запросов days_1/days_2 берёт очередь по метке, а не по времени прихода.

    def use_hybrid(self, entries: list[Mapping[str, Any]] | None) -> None:
        """Ответы гибридного планировщика шага: записи расходуются по одной, каждая — один раз."""
        self.hybrid_queue = [{**e, "used": False} for e in entries or []]
        self.hybrid_unexpected = []

    def hybrid_leftovers(self) -> list[str]:
        """Записи шага, на которые не пришёл запрос provider (сценарий ждал вызов, а его не было)."""
        return [str(e["label"]) for e in self.hybrid_queue if not e["used"]]

    def hybrid_answer(self, label: str, context: str) -> dict | None:
        """Ответ на запрос `app.hybrid.provider` по label и контексту (системный промпт + payload).

        `contains` сверяется без учёта регистра и «ё»; без него запись подходит по одной метке. Нет записи —
        None (запрос незапланирован: сеть его блокирует, сценарий падает).
        """
        needle = _norm(context)
        for entry in self.hybrid_queue:
            if entry["used"] or entry.get("label") != label:
                continue
            if entry.get("contains") and _norm(entry["contains"]) not in needle:
                continue
            entry["used"] = True
            return entry
        self.hybrid_unexpected.append(label)
        return None

    def use_places(self, files: list[str] | None) -> None:
        """Дополнительные ответы Nominatim/Википедии сценария (`sources.places`): файлы в fixtures/,
        {"geocode": {запрос: строки}, "wiki_titles": {язык: {название: page}}}. Поверх osm.json."""
        self.extra_places = [self._route_file(Path(f).with_suffix("").as_posix()) for f in files or []]

    def _extra(self, key: str) -> dict:
        merged: dict = {}
        for data in self.extra_places:
            for k, v in (data.get(key) or {}).items():
                merged[_norm(k)] = v if key != "wiki_titles" else {_norm(t): p for t, p in v.items()}
        return merged

    def wiki_titles(self, titles: list[str], lang: str = "ru") -> list[dict]:
        """pages ответа API Википедии на запрос `titles=A|B` (prop=coordinates): известные фикстуре страницы."""
        known = self._extra("wiki_titles").get(_norm(lang), {})
        return [json.loads(json.dumps(known[_norm(t)])) for t in titles if _norm(t) in known]


def _norm(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def _fill(value: Any, args: Mapping[str, Any]) -> Any:
    """Подставляет {поле} аргументов вызова в строки ответа MCP (рекурсивно); неизвестное поле остаётся как есть.

    >>> _fill({"url": "https://x/{offer_id}", "n": [1, "{nope}"]}, {"offer_id": "r-1"})
    {'url': 'https://x/r-1', 'n': [1, '{nope}']}
    """
    if isinstance(value, str):
        for k, v in args.items():
            value = value.replace("{" + str(k) + "}", str(v))
        return value
    if isinstance(value, list):
        return [_fill(v, args) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, args) for k, v in value.items()}
    return value


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, h)))
