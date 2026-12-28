"""On-demand OSM city attractions, cached independently of user trips."""

import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from app import perf
from app.config import get_settings
from app.destination_bounds import city_bounds, region_bounds
from app.places import _osm
from app.route_template_data import distance, norm, valid_coords
from app.wiki_routes import is_site, merge_places, wiki_places

_CACHE_TTL = 7 * 86400
_STALE_TTL = 90 * 86400
_endpoint_cooldown = {}
_lock = asyncio.Lock()
_categories = {
    "museum": ("Музей", 120),
    "gallery": ("Музей / галерея", 90),
    "zoo": ("Зоопарк", 180),
    "aquarium": ("Океанариум", 150),
    "viewpoint": ("Смотровая площадка", 45),
    "attraction": ("Достопримечательность", 60),
    "theme_park": ("Парк развлечений", 180),
    "castle": ("Архитектура", 90),
    "fort": ("Архитектура", 75),
    "monument": ("Архитектура", 30),
    "memorial": ("Архитектура", 30),
    "archaeological_site": ("Архитектура", 75),
    "ruins": ("Архитектура", 45),
    "park": ("Парк", 90),
    "garden": ("Парк", 75),
    "place_of_worship": ("Храм", 45),
    "theatre": ("Театр", 90),
}


def _cache(city, rows=None, stale=False):
    """Persistent cache in the existing Docker volume; no user or trip data."""
    path = Path(os.getenv("PERF_LOG_DIR", "/app/logs")) / "osm_routes.sqlite3"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS city_places (city TEXT PRIMARY KEY, expires REAL, rows TEXT)")
            if rows is not None:
                db.execute("DELETE FROM city_places WHERE expires < ?", (time.time() - _STALE_TTL,))
                db.execute(
                    "INSERT OR REPLACE INTO city_places VALUES (?, ?, ?)",
                    (norm(city), time.time() + (_CACHE_TTL if rows else 3600), json.dumps(rows, ensure_ascii=False)),
                )
                return rows
            hit = db.execute(
                "SELECT rows FROM city_places WHERE city=? AND expires>?",
                (norm(city), time.time() - (_STALE_TTL if stale else 0)),
            ).fetchone()
            if not hit:
                return None
            data = json.loads(hit[0])
            if city.startswith("rank2:") and data:
                return [
                    r for r in data if valid_coords(r) and r.get("title") and is_site(r["title"], r.get("description"))
                ] or None
            return data
    except (OSError, sqlite3.Error, ValueError):
        return None


def overpass_query(box):
    bbox = ",".join(f"{x:.6f}" for x in box)
    filters = [
        '["tourism"~"^(museum|gallery|zoo|aquarium|viewpoint|attraction|theme_park)$"]',
        '["historic"~"^(castle|fort|monument|archaeological_site|ruins)$"]',
        '["leisure"~"^(park|garden)$"]["name"]',
        '["amenity"~"^(place_of_worship|theatre)$"]["wikidata"]',
    ]
    return "[out:json][timeout:3];(" + "".join(f'nwr{f}["name"]({bbox});' for f in filters) + ");out center 400;"


def normalize_places(elements, center, box):
    ranked = []
    for obj in elements:
        tags = obj.get("tags") or {}
        kind, oid = obj.get("type"), obj.get("id")
        if kind not in ("node", "way", "relation") or type(oid) is not int:
            continue
        coords = obj if kind == "node" else obj.get("center") or {}
        name = tags.get("name:ru") or tags.get("name") or tags.get("name:en")
        category = next(
            (_categories[tags[k]] for k in ("tourism", "historic", "leisure", "amenity") if tags.get(k) in _categories),
            None,
        )
        if not isinstance(name, str) or not name.strip() or not category or not valid_coords(coords):
            continue
        lat, lon = float(coords["lat"]), float(coords["lon"])
        if not (box[0] <= lat <= box[2] and box[1] <= lon <= box[3]):
            continue
        row = dict(
            id=f"osm_{kind}_{oid}",
            title=name.strip()[:255],
            category=category[0],
            visit_minutes=category[1],
            lat=lat,
            lon=lon,
            url=f"https://www.openstreetmap.org/{kind}/{oid}",
        )
        km = distance(center, row)
        if km > 25:
            continue
        score = 5 * bool(tags.get("wikipedia")) + 3 * bool(tags.get("wikidata")) + 2 * (category[1] >= 75)
        row["quality_score"] = min(95, 25 + score * 6)
        if tags.get("wikidata"):
            row["wikidata"] = tags["wikidata"]
        wiki = tags.get("wikipedia", "")
        if isinstance(wiki, str) and ":" in wiki:
            lang, title = wiki.split(":", 1)
            if re.fullmatch(r"[a-z-]{2,15}", lang) and title:
                row["wiki_url"] = f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(chr(32), chr(95)), safe='')}"
        ranked.append((-score, km, row["id"], row))
    # Same named node/way representations are common in OSM.
    result, seen = [], set()
    for _, _, _, row in sorted(ranked):
        key = norm(row["title"])
        if key not in seen:
            seen.add(key)
            result.append(row)
        if len(result) >= 360:
            break
    return result


def _city_key(city):
    return "rank2:" + norm(city)


def city_query(city, country=None):
    """Use the same country-qualified key for discovery, planning and editing."""
    name = (city or "").strip()
    country = (country or "").strip()
    return f"{name}, {country}" if name and country and "," not in name else name


def _local_bounds(query):
    # GeoNames is also the source of the city picker. Never take a centre
    # from a client-supplied attraction or from a country suggestion.
    from app.multicity_geo import _local_search, _saved_country_names, normalize

    name, _, country = query.partition(",")
    code = _saved_country_names().get(normalize(country)) if country else None
    if country and not code:
        return None
    cities = _local_search(f"{name}, {code}" if code else name)
    return city_bounds(
        [
            dict(row, addresstype="city")
            for row in cities
            if not row["country_suggestion"] and (not code or row["country_code"] == code)
        ]
    )


async def cached_osm_places(city):
    """Read existing city data without making network requests."""
    return (
        (await asyncio.to_thread(_cache, _city_key(city), stale=True))
        or (await asyncio.to_thread(_cache, city, stale=True))
        or []
    )


async def _bounds(city, radius=10, *, allow_regions=False):
    key = "geocode:" + norm(city)
    region_key = "geocode-region-v1:" + norm(city)
    cached = await asyncio.to_thread(_cache, key)
    if cached:
        result = city_bounds(cached, radius)
        if result:
            return result
    if allow_regions:
        cached_region = await asyncio.to_thread(_cache, region_key)
        if cached_region and (result := region_bounds(cached_region, city)):
            return result
    with perf.span("route_osm_geocode") as trace:
        rows = await _osm({"q": city, "limit": 5, "featuretype": "settlement", "addressdetails": 1, "namedetails": 1})
        # Some settlements searches do include provinces, but city_bounds
        # intentionally rejects them. Only route-coordinate repair opts in.
        result = city_bounds(rows, radius)
        if result:
            trace.update(status="success", scope="city")
            await asyncio.to_thread(_cache, key, rows)
            return result
        if allow_regions:
            result = region_bounds(rows, city)
            if not result:
                rows = await _osm({"q": city, "limit": 5, "addressdetails": 1, "namedetails": 1})
                result = region_bounds(rows, city)
                if not result and (settlement := city_bounds(rows, radius)):
                    trace.update(status="success", scope="city")
                    await asyncio.to_thread(_cache, key, rows)
                    return settlement
            if result:
                trace.update(status="success", scope="region", bbox=result[0])
                await asyncio.to_thread(_cache, region_key, rows)
                return result
            stale_region = await asyncio.to_thread(_cache, region_key, stale=True)
            if stale_region and (result := region_bounds(stale_region, city)):
                trace.update(status="stale", scope="region")
                return result
        trace["status"] = "miss"
        stale = await asyncio.to_thread(_cache, key, stale=True)
        return city_bounds(stale, radius) if stale else None


async def _overpass(client, settings, box, center):
    endpoints = list(dict.fromkeys([settings.osm_overpass_url, *settings.osm_overpass_fallback_urls]))
    for attempt, url in enumerate(endpoints[:3], 1):
        if _endpoint_cooldown.get(url, 0) > time.monotonic():
            continue
        with perf.span("route_osm_overpass", endpoint=urlsplit(url).hostname, attempt=attempt) as trace:
            try:
                async with asyncio.timeout(3.5):
                    response = await client.post(url, data={"data": overpass_query(box)})
                    trace["http_status"] = response.status_code
                    trace["response_size_bytes"] = len(response.content)
                    response.raise_for_status()
                    payload = response.json()
                    if payload.get("remark") or not isinstance(payload.get("elements"), list):
                        raise ValueError("Incomplete Overpass response")
                    rows = normalize_places(payload["elements"], center, box)
                    trace.update(status="success" if rows else "miss", place_count=len(rows))
                    if rows:
                        return rows
            except Exception as exc:
                trace.update(status="error", error_type=type(exc).__name__)
                # Back off overloaded or unreachable instances, rather than repeatedly hammering them.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                _endpoint_cooldown[url] = time.monotonic() + (120 if status == 429 else 30)
    return []


async def _hybrid_places(client, settings, box, center, days, budget=7):
    target = min(24, max(6, days * 4))
    osm_task = asyncio.create_task(_overpass(client, settings, box, center))
    wiki_task = asyncio.create_task(wiki_places(client, settings, box, center, target))
    tasks = {osm_task, wiki_task}
    pending = set(tasks)
    rows = []
    try:
        deadline = time.monotonic() + budget
        while pending:
            done, pending = await asyncio.wait(
                pending, timeout=max(0, deadline - time.monotonic()), return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                break
            for task in done:
                try:
                    rows = merge_places(rows, task.result())
                except Exception as exc:
                    perf.event("route_places_source_error", error_type=type(exc).__name__)
            if len(rows) >= target:
                if wiki_task in pending:
                    deadline = min(deadline, time.monotonic() + 0.8)
                else:
                    break
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    perf.event(
        "route_places_combined",
        place_count=len(rows),
        wiki_count=sum(bool(r.get("wiki_url")) for r in rows),
        osm_count=sum(str(r["id"]).startswith("osm_") for r in rows),
    )
    return rows


async def load_osm_places(city, days=3):
    settings = get_settings()
    if not settings.places_enabled or not settings.osm_routes_enabled:
        return []
    with perf.span("route_osm_lookup") as trace:
        started = time.monotonic()
        stale = []
        try:
            cached = await asyncio.to_thread(_cache, _city_key(city))
            if cached is not None:
                trace.update(status="hit", cache_hit=True, place_count=len(cached))
                return cached
            stale = await cached_osm_places(city)
            trace["cache_hit"] = False
            async with asyncio.timeout(10):
                async with _lock:
                    cached = await asyncio.to_thread(_cache, _city_key(city))
                    if cached is not None:
                        trace.update(status="hit", cache_hit=True, place_count=len(cached))
                        return cached
                    # Serve stale immediately to avoid spending the request budget on refresh.
                    current_stale = await asyncio.to_thread(_cache, _city_key(city), stale=True)
                    if current_stale:
                        trace.update(status="stale", cache_hit=True, cache_stale=True, place_count=len(current_stale))
                        return current_stale
                    bounds = await asyncio.to_thread(_local_bounds, city) if "," in city else None
                    if not bounds:
                        bounds = await _bounds(city)
                    if not bounds and "," not in city:
                        bounds = await asyncio.to_thread(_local_bounds, city)
                    if bounds:
                        box, center = bounds
                        async with httpx.AsyncClient(
                            timeout=3.5, headers={"User-Agent": settings.places_user_agent}
                        ) as client:
                            rows = await _hybrid_places(
                                client,
                                settings,
                                box,
                                center,
                                days,
                                min(7, max(0.1, 9.5 - (time.monotonic() - started))),
                            )
                        rows = [
                            r
                            for r in rows
                            if valid_coords(r)
                            and distance(center, r) <= 10.1
                            and norm(r.get("title")) not in ("", norm(city.partition(",")[0]))
                            and is_site(r["title"], r.get("description"))
                        ]
                        if rows:
                            await asyncio.to_thread(_cache, _city_key(city), rows)
                            trace.update(status="success", place_count=len(rows))
                            return rows
                    trace.update(status="miss", place_count=0)
        except Exception as exc:
            trace.update(status="error", error_type=type(exc).__name__)
        if stale:
            trace.update(status="stale", cache_hit=True, cache_stale=True, place_count=len(stale))
            return stale
        return []


def _point_match(name, results, box):
    """Only accept a unique named feature within the resolved city."""
    found = []
    for r in results:
        if (
            not valid_coords(r)
            or r.get("osm_type") not in ("node", "way", "relation")
            or type(r.get("osm_id")) is not int
        ):
            continue
        lat, lon = float(r["lat"]), float(r["lon"])
        if not (box[0] <= lat <= box[2] and box[1] <= lon <= box[3]):
            continue
        aliases = r.get("namedetails") or {}
        title = aliases.get("name:ru") or r.get("name")
        names = [
            title,
            r.get("name"),
            aliases.get("name"),
            aliases.get("name:ru"),
            aliases.get("name:en"),
            aliases.get("official_name"),
            aliases.get("short_name"),
        ]
        if not title or not any(norm(n) == norm(name) for n in names if n):
            continue
        # Avoid addresses, streets, cities or administrative boundaries mistaken for POIs.
        category = r.get("category") or r.get("class")
        typ = r.get("type")
        if category not in ("tourism", "historic", "leisure", "amenity", "building", "man_made"):
            continue
        label, minutes = _categories.get(typ, ("Достопримечательность", 75))
        row = dict(
            id=f"osm_{r['osm_type']}_{r['osm_id']}",
            title=title[:255],
            lookup_name=name,
            category=label,
            visit_minutes=minutes,
            lat=lat,
            lon=lon,
            url=f"https://www.openstreetmap.org/{r['osm_type']}/{r['osm_id']}",
        )
        if any(distance(row, old) < 0.15 for old in found):
            continue
        found.append(row)
    return found[0] if len(found) == 1 else None


async def find_osm_route_place(city, name):
    """A single bounded place search, not a city-wide Overpass download."""
    settings = get_settings()
    if (
        not settings.places_enabled
        or not settings.osm_routes_enabled
        or not isinstance(name, str)
        or not 2 <= len(name.strip()) <= 255
    ):
        return None
    key = "point:" + json.dumps([norm(city), norm(name)], ensure_ascii=False)
    with perf.span("route_osm_point") as trace:
        try:
            cached = await asyncio.to_thread(_cache, key, stale=True)
            if cached:
                trace.update(status="hit", cache_hit=True, place_count=1)
                return cached[0]
            trace["cache_hit"] = False
            async with asyncio.timeout(5):
                async with _lock:
                    cached = await asyncio.to_thread(_cache, key, stale=True)
                    if cached:
                        trace.update(status="hit", cache_hit=True, place_count=1)
                        return cached[0]
                    bounds = await _bounds(city, radius=25)
                    if bounds:
                        (s, w, n, e), _ = bounds
                        results = await _osm(
                            {
                                "q": f"{name}, {city}",
                                "limit": 5,
                                "namedetails": 1,
                                "viewbox": f"{w},{n},{e},{s}",
                                "bounded": 1,
                            }
                        )
                        row = _point_match(name, results, (s, w, n, e))
                        if row:
                            await asyncio.to_thread(_cache, key, [row])
                            trace.update(status="success", place_count=1)
                            return row
                trace.update(status="miss", place_count=0)
        except Exception as exc:
            trace.update(status="error", error_type=type(exc).__name__)
        return None
