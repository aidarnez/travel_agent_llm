"""Exact, city-scoped geocoding for itinerary places missing from the catalog.

One bounded Overpass query for a group of names, plus Wikipedia redirects/
coordinates. Nominatim is used only by the existing cached city-bounds lookup.
"""
import asyncio
import json
import re
import time

import httpx

from app.destination_bounds import within_destination
from app.map_locations import mappable, name_key, names

_BATCH = 36
_MAX_RESULTS = 500
_NAME_TAGS = ("name", "name:ru", "name:en", "official_name", "official_name:ru",
              "short_name", "alt_name", "loc_name")
_lock = asyncio.Lock()


def _literal_pattern(value):
    # POSIX ERE, not Python regex escapes. Overpass QL additionally needs
    # its string literal escaped, done with json.dumps below.
    return "".join(
        "[еёЕЁ]" if ch in "еёЕЁ" else r'["«»“”„]?' if ch in '"«»“”„'
        else "[[:space:]]+" if ch.isspace()
        else "\\" + ch if ch in r"\.^$*+?{}[]|()" else ch
        for ch in value
    )


def named_overpass_query(values, box):
    bbox = ",".join(f"{x:.6f}" for x in box)
    pattern = "|".join(_literal_pattern(s) for s in values)
    literal = json.dumps('^["«»“”„]?(' + pattern + ')["«»“”„]?$', ensure_ascii=False)
    aliases = json.dumps('(^|;[ ]*)(' + pattern + ')([ ]*;|$)', ensure_ascii=False)
    clauses = [
        f'nwr["{tag}"~{aliases if tag == "alt_name" else literal},i]({bbox});'
        for tag in _NAME_TAGS
    ]
    return "[out:json][timeout:5];(" + "".join(clauses) + f");out center {_MAX_RESULTS + 1};"


def _in_city(row, box, center):
    return mappable(row) and within_destination(row, box, center)


def normalize_named_osm(elements, values, box, center):
    """Keep actual named features and aliases, including businesses and transit."""
    keys = {name_key(value) for value in values}
    result = []
    for obj in elements:
        typ, oid = obj.get("type"), obj.get("id")
        tags = obj.get("tags") or {}
        if typ not in ("node", "way", "relation") or type(oid) is not int:
            continue
        if tags.get("boundary") == "administrative" or tags.get("place") in {
            "city", "town", "village", "municipality", "hamlet", "country", "state", "region"
        }:
            continue
        if not any(tags.get(key) for key in (
            "amenity", "tourism", "historic", "leisure", "shop", "building",
            "man_made", "railway", "public_transport", "aeroway", "highway",
            "natural", "waterway", "office", "craft", "place", "landuse"
        )):
            continue
        aliases = [name.strip() for tag in _NAME_TAGS
                   for name in str(tags.get(tag) or "").split(";") if name.strip()]
        if not keys.intersection(name_key(name) for name in aliases):
            continue
        title = tags.get("name:ru") or tags.get("name") or tags.get("name:en") or aliases[0]
        coords = obj if typ == "node" else obj.get("center") or {}
        row = dict(id=f"osm_{typ}_{oid}", title=title, aliases=aliases, source="osm",
                   lat=coords.get("lat"), lon=coords.get("lon"),
                   url=f"https://www.openstreetmap.org/{typ}/{oid}")
        if _in_city(row, box, center):
            row.update(lat=float(row["lat"]), lon=float(row["lon"]))
            result.append(row)
    return result


def normalize_named_wiki(payload, values, box, center, lang):
    """Only exact titles and redirects returned by MediaWiki, never fuzzy snippets."""
    query = payload.get("query") or {}
    links = {}
    for part in ("normalized", "redirects"):
        for link in query.get(part) or []:
            if link.get("from") and link.get("to"):
                links[name_key(link["from"])] = name_key(link["to"])
    requested = {}
    for value in values:
        key = name_key(value)
        seen = set()
        while key in links and key not in seen:
            seen.add(key)
            key = links[key]
        requested.setdefault(key, []).append(value)
    rows = []
    for page in query.get("pages") or []:
        title = page.get("title")
        pid = page.get("pageid")
        if not title or type(pid) is not int or page.get("ns", 0) != 0 or "missing" in page:
            continue
        if "disambiguation" in (page.get("pageprops") or {}):
            continue
        aliases = requested.get(name_key(title))
        if not aliases:
            continue
        coords = (page.get("coordinates") or [{}])[0]
        if coords.get("globe", "earth") != "earth":
            continue
        row = dict(id=f"wiki_{lang}_{pid}", title=title, aliases=aliases,
                   source="wikipedia", lat=coords.get("lat"), lon=coords.get("lon"),
                   url=f"https://{lang}.wikipedia.org/?curid={pid}")
        if _in_city(row, box, center):
            row.update(lat=float(row["lat"]), lon=float(row["lon"]))
            rows.append(row)
    return rows


async def _osm_batch(client, settings, values, box, center):
    from app.osm_routes import _endpoint_cooldown
    endpoints = list(dict.fromkeys([settings.osm_overpass_url, *settings.osm_overpass_fallback_urls]))
    for url in endpoints[:3]:
        if _endpoint_cooldown.get(url, 0) > time.monotonic():
            continue
        try:
            async with asyncio.timeout(5.5):
                response = await client.post(url, data={"data": named_overpass_query(values, box)})
                response.raise_for_status()
                payload = response.json()
                elements = payload.get("elements")
                if payload.get("remark") or not isinstance(elements, list) or len(elements) > _MAX_RESULTS:
                    raise ValueError("Incomplete or truncated Overpass response")
                return normalize_named_osm(elements, values, box, center), True
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            _endpoint_cooldown[url] = time.monotonic() + (120 if status == 429 else 30)
    return [], False


async def _wiki_batch(client, lang, values, box, center):
    values = [s for s in values if "|" not in s and "#" not in s]
    if not values or not re.fullmatch(r"[a-z-]{2,15}", lang):
        return [], True
    try:
        async with asyncio.timeout(4):
            response = await client.get(f"https://{lang}.wikipedia.org/w/api.php", params={
                "action": "query", "format": "json", "formatversion": 2,
                "titles": "|".join(values), "redirects": 1, "prop": "coordinates|pageprops",
                "coprimary": "primary", "colimit": 50, "maxlag": 3,
            })
            response.raise_for_status()
            payload = response.json()
            if payload.get("error") or "continue" in payload or "query" not in payload:
                raise ValueError("Incomplete Wikipedia response")
            return normalize_named_wiki(payload, values, box, center, lang), True
    except Exception:
        return [], False


def _key(city, value):
    return "map-named-v1:" + json.dumps([name_key(city), name_key(value)], ensure_ascii=False)


async def find_named_places(city, values):
    """Return candidates by exact name, caching even ambiguous results intact.

    A route can hold many stops, but network work is bounded; successful
    results from completed batches survive a timeout and are persisted.
    """
    from app import perf
    from app.config import get_settings
    from app.osm_routes import _bounds, _cache

    settings = get_settings()
    if not settings.places_enabled or not city or not values:
        return []
    values = list({name_key(v): v for v in values if 2 <= len(v) <= 255}.values())
    found = {}
    try:
        async with asyncio.timeout(19):
            async with _lock:
                def read_cache():
                    return {name_key(v): _cache(_key(city, v)) for v in values}
                found = await asyncio.to_thread(read_cache)
                missing = [v for v in values if found[name_key(v)] is None]
                if missing:
                    bounds = await _bounds(city, radius=35, allow_regions=True)
                    if bounds:
                        box, center = bounds
                        async with httpx.AsyncClient(timeout=5,
                                                     headers={"User-Agent": settings.places_user_agent}) as client:
                            for offset in range(0, len(missing), _BATCH):
                                batch = missing[offset:offset + _BATCH]
                                async def osm_lookup(batch=batch):
                                    if not settings.osm_routes_enabled:
                                        return [], True
                                    try:
                                        async with asyncio.timeout(8):
                                            return await _osm_batch(client, settings, batch, box, center)
                                    except TimeoutError:
                                        return [], False

                                langs = list(dict.fromkeys([settings.places_wiki_lang, "en"]))
                                # Run the independent providers concurrently, rather than
                                # spending the entire lookup budget on an overloaded OSM server.
                                osm_result, *wiki_results = await asyncio.gather(
                                    osm_lookup(), *(
                                        _wiki_batch(client, lang, batch, box, center) for lang in langs
                                    )
                                )
                                osm, osm_ok = osm_result
                                wiki = [r for rows, _ in wiki_results for r in rows]
                                wiki_ok = all(ok for _, ok in wiki_results)
                                for v in batch:
                                    osm_matches = [r for r in osm if name_key(v) in names(r)]
                                    wiki_matches = [r for r in wiki if name_key(v) in names(r)]
                                    # OSM named features are primary. An ambiguity is never
                                    # resolved by silently choosing a Wikipedia result.
                                    found[name_key(v)] = osm_matches or wiki_matches
                                # Do not negative-cache transient network failures or partial results.
                                def save_cache(batch=batch, osm_ok=osm_ok, wiki_ok=wiki_ok):
                                    for v in batch:
                                        rows = found[name_key(v)]
                                        if rows or (osm_ok and wiki_ok):
                                            _cache(_key(city, v), rows)
                                await asyncio.to_thread(save_cache)
    except TimeoutError:
        perf.event("map_named_lookup_timeout")
    except Exception as exc:
        perf.event("map_named_lookup_error", error_type=type(exc).__name__)
    return [row for rows in found.values() if rows for row in rows]
