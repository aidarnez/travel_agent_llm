"""City candidates and provider searches for the multi-city workspace."""
import asyncio
import hashlib
import time

from sqlalchemy import bindparam, select, text

from app import prefetch
from app.attraction_photos import attraction_photo_url
from app.booking_search import public_result
from app.catalog_data import CITY_SQL, catalog_exists
from app.config import get_settings
from app.models import Favorite
from app.osm_routes import load_osm_places
from app.route_template_data import distance, norm, safe_url, valid_coords
from app.routers.catalog import photo_url
from app.tutu import search_hotels, search_tickets

_search_slots = asyncio.Semaphore(3)
_place_slots = asyncio.Semaphore(3)
_place_jobs = {}
_durations = {}


async def _limited(searcher, args):
    async with _search_slots:
        return await searcher(args)


async def _tickets(args):
    found = await _limited(search_tickets, args)
    durations = [item["duration_min"] for item in found.get("items", [])
                 if isinstance(item.get("duration_min"), (int, float)) and item["duration_min"] > 0]
    if durations:
        if len(_durations) >= 500:
            del _durations[next(iter(_durations))]
        _durations[norm(args["origin"]), norm(args["destination"])] = (time.monotonic(), min(durations))
    return found


def estimated_minutes(a, b):
    entry = _durations.get((norm(a["provider"]), norm(b["provider"])))
    if entry and time.monotonic() - entry[0] < prefetch.CACHE_TTL:
        return entry[1]
    km = distance(a, b)
    return 40 + km * 0.85 if km < 400 else 150 + km / 9


async def _hotels(args):
    return await _limited(search_hotels, args)


prefetch._SEARCHERS.update(multi_tickets=_tickets, multi_hotels=_hotels)


def _key(kind, args):
    return hashlib.sha256(prefetch._key(kind, args).encode()).hexdigest()


def offer_snapshot(kind, args, retry=False):
    if not get_settings().tutu_enabled:
        return {"status": "disabled", "items": []}
    if not args:
        return {"status": "undated", "items": []}
    state, data = prefetch.poll("multi_" + kind, args, retry=retry)
    items = public_result(kind, data)["items"] if data is not None else []
    if state == "ready" and not items:
        state = "empty"
    return {"status": state, "key": _key(kind, args), "items": items}


def offer_from_cache(kind, args, key, item_id):
    if not args or _key(kind, args) != key:
        return None
    state, data = prefetch.poll("multi_" + kind, args)
    if state != "ready" or data is None:
        return None
    items = data.get("hotels" if kind == "hotels" else "items") or []
    return next((row for row in items if str(row["id"]) == item_id), None)


def leg_args(leg, day, travelers):
    if (not prefetch._iso(day) or travelers > 6
            or leg["origin"]["key"] == leg["destination"]["key"]):
        return None
    return {"direction": "outbound", "mode": "all", "origin": leg["origin"]["provider"],
            "destination": leg["destination"]["provider"], "date": day.isoformat(), "passengers": travelers,
            "local_rail": leg["origin"]["country_code"] == leg["destination"]["country_code"] == "RU"
            and distance(leg["origin"], leg["destination"]) < 220}


def hotel_args(stop, first, last, travelers):
    if first == last or not prefetch._iso(first) or not prefetch._iso(last) or travelers > 6:
        return None
    return {"city": stop["city"]["provider"], "check_in": first.isoformat(),
            "check_out": last.isoformat(), "adults": travelers}


def normalize_place(row):
    if not valid_coords(row) or not row.get("title"):
        return None
    return {"id": str(row["id"]), "title": str(row["title"])[:255],
            "category": str(row.get("category") or "")[:100],
            "lat": float(row["lat"]), "lon": float(row["lon"]),
            "description": str(row.get("description") or row.get("desc") or "")[:420],
            "url": safe_url(row.get("url") or row.get("wiki_url")),
            "photo": (safe_url(row.get("photo_s3")) or safe_url(row.get("photo"))
                      or photo_url(row.get("photo_source_url"))),
            "photo_credit": row.get("photo_credit"),
            "photo_source": safe_url(row.get("photo_source") or row.get("photo_source_url")),
            "quality_score": row.get("quality_score") or 0}


async def _external(city):
    async with _place_slots:
        try:
            rows = await asyncio.wait_for(load_osm_places(city["query"], 3), 9)
        except (TimeoutError, ValueError):
            return []
        rows = [r for row in rows if (r := normalize_place(row)) and distance(city, r) <= 55]
        return sorted(rows, key=lambda x: -x["quality_score"])[:24]


def _fetch_places(city, launch):
    now = time.monotonic()
    for k, (created, task) in list(_place_jobs.items()):
        succeeded = task.done() and not task.cancelled() and not task.exception() and task.result()
        if task.done() and now - created > (3600 if succeeded else 120):
            del _place_jobs[k]
    key = city["key"]
    if key not in _place_jobs and launch and get_settings().osm_routes_enabled and len(_place_jobs) < 400:
        _place_jobs[key] = (now, asyncio.create_task(_external(city)))
    pair = _place_jobs.get(key)
    if not pair:
        return [], bool(get_settings().osm_routes_enabled and not launch)
    task = pair[1]
    if not task.done():
        return [], True
    if task.cancelled() or task.exception():
        return [], False
    return task.result(), False


def _unique_places(rows):
    by_name = {}
    for row in rows:
        by_name.setdefault(norm(row["title"]), row)
    return list(by_name.values())


async def city_places(session, cities, *, user_id, launch=True):
    """Populate cached/local groups immediately; queue unresolved cities independently."""
    unique = {c["key"]: c for c in cities}
    candidates = {key: [] for key in unique}
    raw_names = {norm(city["name"]) for city in cities if city["country_code"] == "RU"}
    if norm("Saint Petersburg") in raw_names:
        raw_names.add(norm("Санкт-Петербург"))
    if norm("Moscow") in raw_names:
        raw_names.add(norm("Москва"))
    if raw_names and await catalog_exists(session):
        result = await session.execute(text(f"""
            SELECT id, location, name AS title, category, description, latitude AS lat, longitude AS lon, photo_path
            FROM public.attractions WHERE country = 'Россия'
              AND {CITY_SQL} IN :cities ORDER BY rank, id
        """).bindparams(bindparam("cities", expanding=True)), {"cities": list(raw_names)})
        by_city = {}
        for record in result.mappings():
            row = dict(record)
            row["photo_s3"] = attraction_photo_url(row["id"], row.pop("photo_path"))
            if item := normalize_place(row):
                by_city.setdefault(norm(row["location"]), []).append(item)
        for key, city in unique.items():
            aliases = {"moscow": "москва", "saint petersburg": "санкт-петербург"}
            name = aliases.get(norm(city["name"]), norm(city["name"]))
            if city["country_code"] == "RU":
                candidates[key] = [row for row in by_city.get(name, []) if distance(city, row) <= 55]

    favorite_rows = []
    if cities:
        names = {c["name"] for c in cities} | {c["provider"] for c in cities}
        favorite_rows = (await session.scalars(select(Favorite).where(Favorite.user_id == user_id,
                                                                     Favorite.city.in_(names)).limit(200))).all()
    groups = []
    for key, city in unique.items():
        local = candidates[key]
        outside, pending = ([], False) if local else _fetch_places(city, launch)
        fav = []
        for f in favorite_rows:
            if norm(f.city) not in {norm(city["name"]), norm(city["provider"])}:
                continue
            data = f.data or {}
            row = normalize_place({**data, "id": f"favorite:{f.id}", "title": f.title})
            if row and distance(city, row) <= 55:
                fav.append({**row, "favorite": True})
        groups.append({"city": city, "status": "loading" if pending else "ready",
                       "items": _unique_places(fav + local + outside)[:30]})
    return groups
