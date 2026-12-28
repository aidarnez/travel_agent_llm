'''Bounded, on-demand POI discovery. Store only public map data, never an itinerary.'''
import asyncio
import math
import re

from app.config import get_settings
from app.osm_routes import _cache
from app.places import _km, _osm, city_center
from app.route_template_data import norm, valid_coords

_inflight = {}


def street(row):
    address = row.get("address") or {}
    return ", ".join(str(x) for x in (address.get("road") or address.get("pedestrian") or
                                      address.get("square"), address.get("house_number")) if x)


def osm_url(row):
    kind = row.get("osm_type")
    number = row.get("osm_id")
    if kind in {"way", "node", "relation"} and isinstance(number, int):
        return f"https://www.openstreetmap.org/{kind}/{number}"


def meal_center(trip, day, meal, key=None):
    target = {"breakfast": 540, "snack": 960, "dinner": 1140}.get(meal, 780)
    data = next((d for d in (trip.meta or {}).get("schedule", {}).get("days", []) if d["day"] == day), {})
    by_id = {x.id: x for x in trip.items if x.day == day and valid_coords({"lat": x.lat, "lon": x.lon})}
    events = data.get("events", [])
    times = [(e["start"], e["end"], by_id[e["visit_id"]]) for e in events if e.get("visit_id") in by_id]
    target = next((e["start"] for e in events if e["kind"] == meal and
                   (not key or e.get("id") == key)), target)
    before = [x for start, end, x in times if end <= target]
    after = [x for start, end, x in times if start >= target]
    anchor = (before or after[:1] or list(by_id.values())[:1])
    if anchor:
        return float(anchor[-1].lat), float(anchor[-1].lon)
    return None


async def _fetch(key, center, kind):
    lat, lon = center
    dy = 0.021
    dx = dy / max(.2, math.cos(math.radians(lat)))
    bounds = (max(-180, lon-dx), min(90, lat+dy), min(180, lon+dx), max(-90, lat-dy))
    rows = await _osm({"q": f"[{kind}]", "bounded": 1, "limit": 36, "addressdetails": 1,
                       "viewbox": ",".join(f"{n:.5f}" for n in bounds)})
    places = []
    for row in rows:
        if not row.get("name") or row.get("type") != kind or not valid_coords(row) or not osm_url(row):
            continue
        y, x = float(row["lat"]), float(row["lon"])
        if not (bounds[0] <= x <= bounds[2] and bounds[3] <= y <= bounds[1]):
            continue
        places.append(dict(id=f"osm_{row['osm_type']}_{row['osm_id']}", title=row["name"][:255],
                           category=kind, address=street(row), lat=y, lon=x, url=osm_url(row), source="osm"))
    if places:
        await asyncio.to_thread(_cache, key, places)
    return places


def nearby_cache(center, kind):
    # Adjacent Nominatim search boxes overlap. Reuse only verified nearby results.
    lat, lon = center
    found = {}
    for dy in (0, -.01, .01):
        for dx in (0, -.01, .01):
            cell = (round(lat+dy, 2), round(lon+dx, 2))
            for p in _cache(f"dining2:{kind}:{cell}", stale=True) or ():
                if valid_coords(p) and _km(center, (p["lat"], p["lon"])) <= 2:
                    found[p["id"]] = p
    return sorted(found.values(), key=lambda p: _km(center, (p["lat"], p["lon"])))[:36]


async def dining(trip, day, meal, kind, key=None):
    if not get_settings().places_enabled:
        return []
    center = meal_center(trip, day, meal, key) or (await city_center(trip.destination) if trip.destination else None)
    if not center:
        return []
    # Cache coarse public neighborhoods, not precise personal coordinates.
    center = tuple(round(x, 2) for x in center)
    key = f"dining2:{kind}:{center}"
    if cached := await asyncio.to_thread(_cache, key):
        return cached
    nearby = await asyncio.to_thread(nearby_cache, center, kind)
    if len(nearby) >= 8:
        return nearby
    if key not in _inflight:
        job = asyncio.create_task(_fetch(key, center, kind))
        _inflight[key] = job
        job.add_done_callback(lambda _: _inflight.pop(key, None))
    return await asyncio.shield(_inflight[key]) or nearby


async def resolve_address(city, address):
    if not city or not address or not get_settings().places_enabled:
        return []
    rows = await _osm({"q": f"{address}, {city}", "addressdetails": 1, "limit": 5})
    result = []
    number = re.search(r"\b\d+[а-яa-z]?(?:/\d+)?\b", norm(address))
    for row in rows:
        if not valid_coords(row) or not osm_url(row) or norm(city) not in norm(row.get("display_name")):
            continue
        details = row.get("address") or {}
        if number and number[0] != norm(details.get("house_number")):
            continue
        if not street(row) or row.get("addresstype") in {"city","state","country","suburb"}:
            continue
        result.append(dict(title=row.get("name") or street(row), address=street(row), category=row.get("type"),
                           lat=float(row["lat"]), lon=float(row["lon"]), url=osm_url(row)))
    return result


async def address_for(place,city):
    from app.places import _km
    rows=await _osm({"q":f"{place['title']}, {city}", "addressdetails":1, "limit":4})
    for row in rows:
        if valid_coords(row) and _km((float(row["lat"]),float(row["lon"])),(place["lat"],place["lon"])) < .12:
            if street(row):
                return street(row)
    return ""
