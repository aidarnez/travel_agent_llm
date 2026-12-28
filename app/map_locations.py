"""Resolve missing itinerary coordinates from real, city-scoped place data."""
import asyncio
import re
import unicodedata

from app.route_template_data import city_keys, distance, norm, valid_coords


# MapLibre uses Web Mercator, and (0,0) is a common missing-coordinate placeholder.
def mappable(row):
    return (valid_coords(row) and abs(float(row["lat"])) <= 85.051129
            and (float(row["lat"]), float(row["lon"])) != (0, 0))


def name_key(value):
    # Ignore typography, not substantive words or qualifiers.
    return norm(re.sub(r'[«»“”"„]', '', unicodedata.normalize('NFKC', str(value or ''))).strip(" ."))


def names(row):
    aliases = row.get("aliases") or []
    if not isinstance(aliases, (list, tuple)):
        aliases = []
    return {name_key(n) for n in [row.get("title"), row.get("lookup_name"), *aliases] if n}


def unique_location(rows):
    """Allow duplicate representations of one POI, never choose competing POIs."""
    rows = [row for row in rows if mappable(row)]
    if not rows or any(distance(a, b) > 0.15 for a in rows for b in rows):
        return None
    return rows[0]


_GENERIC = {
    "", "центр", "центр города", "отель", "ресторан", "кафе", "аэропорт", "вокзал",
    "завтрак", "обед", "ужин", "прогулка", "экскурсия", "свободное время",
    "отдых", "трансфер", "заселение", "выезд из отеля", "дорога", "перелет",
    "остановка", "посещение", "бар", "парк", "музей", "hotel", "lunch", "dinner",
}
_ACTION = re.compile(
    r"^(?:посетить|посещение|экскурсия (?:в|по)|прогулка (?:по|в)|"
    r"(?:завтрак|обед|ужин|кофе|заселение|ночлег|отдых) в|"
    r"прибытие в|поездка в)\s+", re.I
)


def lookup_names(item, city):
    """Names from an explicit location, title, or narrowly defined action label."""
    if item.get("kind") == "note":
        return []
    title = str(item.get("title") or "").strip()
    location = str(item.get("location_name") or "").strip()
    stripped = _ACTION.sub("", title).strip()
    # A quoted business/venue name is concrete, unlike an unqualified "Lunch".
    quoted = re.findall(r'[«“"]([^»”"]+)[»”"]', title)
    variants = [title, stripped, location]
    if len(quoted) == 1 and re.search(r"ресторан|кафе|бар|отел|гостиниц|музе|театр", title, re.I):
        variants.append(quoted[0])
        cleaned = re.sub(r"^(?:ресторане|кафе|баре|отеле|гостинице|музее|театре)\s+", "", stripped, flags=re.I)
        variants.append(cleaned)
    excluded = _GENERIC | {name_key(city), name_key(str(city).split(",")[0]), *city_keys(city)}
    out = {}
    for value in variants:
        value = value.strip(' .«»“”"')
        key = name_key(value)
        if key not in excluded and 2 <= len(value) <= 255 and not re.search(r"[\x00-\x1f\x7f]", value):
            out.setdefault(key, value)
    return list(out.values())


def match_location(item, candidates, city):
    """Exact names or stable catalog IDs; never a guessed city-center point."""
    if item.get("kind") == "note":
        return None
    identifier = (item.get("data") or {}).get("attraction_id")
    if identifier:
        matches = [row for row in candidates if str(row.get("id")) == str(identifier)]
        if matches:
            return unique_location(matches)
    for value in lookup_names(item, city):
        matches = [row for row in candidates if name_key(value) in names(row)]
        if matches:
            return unique_location(matches)
    return None


def idea_candidates(meta, city):
    # Only coordinates previously returned by the API for this destination.
    # Do not turn the LLM's potentially different idea title into a source alias.
    result = []
    for idea in (meta or {}).get("ideas") or []:
        if not isinstance(idea, dict) or name_key(idea.get("place_city")) != name_key(city):
            continue
        place = idea.get("place")
        if (isinstance(place, dict) and place.get("source") in {"osm", "wikipedia"}
                and place.get("name") and mappable(place)):
            result.append({**place, "title": place["name"]})
    return result


async def city_candidates(session, city):
    # A missing optional catalog must not break the transaction.
    from app import perf
    from app.catalog_data import location_names, places_in_location

    try:
        async with session.begin_nested():
            cities = await location_names(session)
            selected = next((n for n in cities if norm(n) == norm(city)), None)
            if selected is None:
                selected = next((n for n in cities if norm(n) in city_keys(city)), None)
            if selected is None:
                return []
            return [dict(row) for row in await places_in_location(session, selected)]
    except Exception as exc:
        perf.event("map_locations_catalog_error", error_type=type(exc).__name__)
        return []


async def resolve_locations(session, city, items, meta=None):
    from app.config import get_settings
    from app.osm_routes import cached_osm_places, find_osm_route_place
    from app.place_geocoding import find_named_places

    if not city or not items:
        return []
    candidates = await city_candidates(session, city)
    candidates += idea_candidates(meta, city)
    settings = get_settings()
    if settings.places_enabled and settings.osm_routes_enabled:
        candidates += await cached_osm_places(city)

    resolved, missing = [], []
    for item in items:
        row = match_location(item, candidates, city)
        if row:
            resolved.append((item, float(row["lat"]), float(row["lon"])))
        else:
            missing.append(item)

    # The city cache is a selection of popular attractions, NOT a gazetteer.
    # Always look up remaining concrete names, even when that cache is nonempty.
    if settings.places_enabled and missing:
        queries = {name_key(name): name for item in missing for name in lookup_names(item, city)}
        exact = await find_named_places(city, list(queries.values()))
        all_candidates = candidates + exact
        unresolved = []
        for item in missing:
            row = match_location(item, all_candidates, city)
            if row:
                resolved.append((item, float(row["lat"]), float(row["lon"])))
                continue
            values = lookup_names(item, city)
            # An ambiguous match is not a failed lookup and must not be guessed.
            if values and not any(name_key(v) in names(r) for v in values for r in all_candidates):
                unresolved.append((item, values))
        # Only one missing concrete place: use the existing rate-limited,
        # cached, city-bounded point API as a final fallback. Not a bulk query.
        if settings.osm_routes_enabled and len(unresolved) == 1:
            item, values = unresolved[0]
            value = next((v for v in values if name_key(v) == name_key(item.get("location_name"))), values[-1])
            try:
                async with asyncio.timeout(3):
                    row = await find_osm_route_place(city, value)
                    if row and mappable(row):
                        resolved.append((item, float(row["lat"]), float(row["lon"])))
            except TimeoutError:
                pass
    return resolved
