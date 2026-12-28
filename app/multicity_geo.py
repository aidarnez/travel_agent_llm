"""Resolve settlements once and retain their identity and time zone on a trip."""
import asyncio
import re
import unicodedata
from bisect import bisect_left
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import geonamescache
from babel import Locale
from timezonefinder import TimezoneFinder

from app.places import _osm
from app.route_template_data import distance, valid_coords

_MOSCOW = {"moscow": "Москва", "saint petersburg": "Санкт-Петербург"}
_SETTLEMENT = {"city", "town", "village", "municipality", "borough", "hamlet", "locality"}
_RUSSIAN = re.compile(r"[а-яё]", re.I)
_COUNTRY_ALIASES = {"россия": "RU", "рф": "RU", "турция": "TR", "италия": "IT",
                    "франция": "FR", "германия": "DE", "сша": "US", "великобритания": "GB",
                    "австрия": "AT", "чехия": "CZ", "испания": "ES", "япония": "JP",
                    "казахстан": "KZ", "беларусь": "BY", "португалия": "PT"}


def normalize(value):
    value = value.casefold().replace("ё", "е")
    folded = "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c))
    return " ".join(re.findall(r"\w+", folded))


@lru_cache(maxsize=1)
def _data():
    db = geonamescache.GeonamesCache()
    cities, countries = db.get_cities(), db.get_countries()
    index = {}
    for city in cities.values():
        for spelling in {normalize(city["name"]), *(normalize(s) for s in city["alternatenames"])} - {""}:
            index.setdefault(spelling, []).append(city)
    return cities, countries, index


@lru_cache(maxsize=1)
def _zones():
    return TimezoneFinder()


def _record(row, countries, requested=""):
    country = countries[row["countrycode"]]["name"]
    name = row["name"]
    aliases = row.get("alternatenames") or []
    if _RUSSIAN.search(requested):
        requested_norm = normalize(requested)
        name = next((a for a in aliases if a.casefold() == requested.casefold()),
                    next((a for a in aliases if normalize(a) == requested_norm), name))
    if name == row["name"]:
        name = _MOSCOW.get(normalize(name), name)
    return {
        "key": "gn:" + str(row["geonameid"]), "name": name, "country": country,
        "country_code": row["countrycode"], "tz": row["timezone"],
        "lat": row["latitude"], "lon": row["longitude"],
        "provider": name if row["countrycode"] == "RU" else f'{row["name"]}, {country}',
        "query": f'{row["name"]}, {country}', "population": row.get("population", 0),
        "region": row.get("admin1code"),
    }


def _local_search(query):
    cities, countries, index = _data()
    query_parts = query.split(",", 1)
    name = normalize(query_parts[0])
    qualifier = normalize(query_parts[1]) if len(query_parts) == 2 else ""
    country_codes = {c["iso"] for c in countries.values()
                     if normalize(c["name"]) == (qualifier or name) or normalize(c["iso"]) == (qualifier or name)}
    if code := _COUNTRY_ALIASES.get(qualifier or name):
        country_codes.add(code)
    if qualifier and not country_codes:
        return []
    rows = index.get(name, [])
    if not rows and not country_codes and _RUSSIAN.search(query_parts[0]):
        # A common chat form is accusative, e.g. «добавь Прагу».
        suffixes = {"у": ("а",), "ю": ("я", "ь"), "и": ("ь", "я")}
        for end in suffixes.get(name[-1:], ()):
            if rows := index.get(name[:-1] + end, []):
                break
    country_only = bool(not qualifier and country_codes and not rows)
    if country_only:
        rows = [row for row in cities.values() if row["countrycode"] in country_codes]
    if country_codes:
        rows = [row for row in rows if row["countrycode"] in country_codes]
    ordered = sorted(rows, key=lambda r: (not qualifier and normalize(r["name"]) != name
                                          and not _RUSSIAN.search(query_parts[0]), -r["population"], r["geonameid"]))
    return [{**_record(r, countries, query_parts[0]), "country_suggestion": country_only}
            for r in ordered[:12]]


@lru_cache(maxsize=1)
def _saved_country_names() -> dict[str, str]:
    _, countries, _ = _data()
    names = {normalize(label): code for code, country in countries.items()
             for label in (code, country["name"])}
    for locale in ("en", "ru"):
        names.update({normalize(label): code for code, label in Locale.parse(locale).territories.items()
                      if code in countries})
    return {**names, **_COUNTRY_ALIASES}


@lru_cache(maxsize=2048)
def local_city_country(destination: str, country_hint: str = "") -> str | None:
    """Resolve a saved city without network calls or a guess for an ambiguous name."""
    if not destination:
        return None
    country_names = _saved_country_names()
    _, _, qualifier = destination.partition(",")
    # Explicit destinations and countries already selected in the form cover
    # regions and smaller places outside the local city index.
    for label in (qualifier, country_hint, destination):
        if code := country_names.get(normalize(label)):
            return code

    choices = [city for city in _local_search(destination) if not city["country_suggestion"]]
    if not choices:
        return None
    requested = normalize(destination)
    exact = [city for city in choices if normalize(city["name"]) == requested]
    choices = exact or choices
    first = max(choices, key=lambda city: city["population"])
    other_populations = [city["population"] for city in choices if city["country_code"] != first["country_code"]]
    if not other_populations or first["population"] >= 5 * max(1, *other_populations):
        return first["country_code"]
    return None


async def search_cities(query):
    query = query.strip()
    if not query:
        return []
    found = await asyncio.to_thread(_local_search, query)
    if found:
        return found
    try:
        rows = await asyncio.wait_for(_osm({"q": query, "limit": 8, "addressdetails": 1,
                                            "featuretype": "settlement"}), 4)
    except TimeoutError:
        return []
    result = []
    for row in rows:
        address = row.get("address") or {}
        if (row.get("addresstype") not in _SETTLEMENT and row.get("type") not in _SETTLEMENT
                or not address.get("country_code") or not row.get("osm_id")):
            continue
        coords = {"lat": row.get("lat"), "lon": row.get("lon")}
        if not valid_coords(coords):
            continue
        lat, lon = float(coords["lat"]), float(coords["lon"])
        tz = await asyncio.to_thread(lambda lat=lat, lon=lon: _zones().timezone_at(lat=lat, lng=lon))
        try:
            ZoneInfo(tz or "")
        except (ValueError, ZoneInfoNotFoundError):
            continue
        name = row.get("name") or row.get("display_name", "").split(",")[0]
        country = address.get("country", address["country_code"])
        if not name:
            continue
        result.append({"key": f'osm:{row.get("osm_type", "")}:{row["osm_id"]}', "name": name,
                       "country": country, "country_code": address["country_code"].upper(),
                       "region": address.get("state"), "tz": tz, "lat": lat, "lon": lon,
                       "provider": name if address["country_code"] == "ru" else f"{name}, {country}",
                       "query": f"{name}, {country}", "population": 0})
    return list({c["key"]: c for c in result}.values())


@lru_cache(maxsize=1)
def _idea_country_labels():
    return Locale.parse("ru").territories


@lru_cache(maxsize=1)
def _city_spellings():
    return sorted(_data()[2])


def _idea_city(row):
    country = _idea_country_labels().get(row["country_code"], row["country"])
    return {"name": row["name"], "country": country, "label": country, "lat": row["lat"], "lon": row["lon"]}


def _local_idea_destinations(query, resolve):
    name, _, qualifier = query.partition(",")
    key = normalize(name)
    if not key:
        return []
    cities, countries, index = _data()
    country_names = _saved_country_names()
    results = []
    codes = set()
    if not qualifier:
        for label, code in country_names.items():
            if label == key or (not resolve and len(key) >= 3 and label.startswith(key)):
                codes.add(code)
        exact = country_names.get(key)
        for code in sorted(codes, key=lambda code: (code != exact, _idea_country_labels().get(code, code)))[:4]:
            label = _idea_country_labels().get(code, countries[code]["name"])
            hubs = sorted((row for row in cities.values() if row["countrycode"] == code),
                          key=lambda row: -row["population"])[:3]
            if hubs:
                results.append({"name": label, "country": label, "label": "Страна", "kind": "country",
                                "hubs": [_idea_city(_record(row, countries)) for row in hubs]})
    if resolve:
        exact_cities = _local_search(query)
        return results + [_idea_city(row) for row in exact_cities if not row["country_suggestion"]]

    filter_code = country_names.get(normalize(qualifier)) if qualifier else None
    if qualifier and not filter_code:
        return results
    spellings = _city_spellings()
    candidates = {}
    russian_query = bool(_RUSSIAN.search(key))
    start = bisect_left(spellings, key)
    stop = bisect_left(spellings, key + chr(0x10FFFF)) if len(key) >= 3 else start + 1
    for spelling in spellings[start:stop]:
        if not spelling.startswith(key) or len(key) < 3 and spelling != key:
            break
        for row in index[spelling]:
            if filter_code and row["countrycode"] != filter_code:
                continue
            # A locality can have many aliases with the same prefix. Prefer a
            # Russian completion to a mixed-script label such as «Калугæ».
            mixed_script = russian_query and bool(re.search(r"[^а-яё0-9_ ]", spelling))
            priority = (spelling != key, mixed_script, spelling)
            previous = candidates.get(row["geonameid"])
            if not previous or priority < previous[0]:
                candidates[row["geonameid"]] = (priority, row, spelling)
    ordered = sorted(candidates.values(), key=lambda entry: (entry[2] != key, -entry[1]["population"]))
    return results + [_idea_city(_record(row, countries, spelling)) for _, row, spelling in ordered[:10]]


async def idea_destinations(query, *, resolve=False):
    choices = await asyncio.to_thread(_local_idea_destinations, query, resolve)
    if choices or not resolve:
        return choices
    return [_idea_city(row) for row in await search_cities(query) if not row.get("country_suggestion")]


async def resolve_city(query, key=None, *, strict=True):
    # The locality search result can be selected even when its alternate name differs
    # from the label the user picked.
    if key and key.startswith("gn:"):
        cities, countries, _ = await asyncio.to_thread(_data)
        if row := cities.get(key[3:]):
            return _record(row, countries, query.split(",", 1)[0])
    choices = await search_cities(query)
    if key:
        return next((city for city in choices if city["key"] == key), None)
    if not choices:
        return None
    # A bare country produces city suggestions; it is never itself a stop.
    first = choices[0]
    if first.get("country_suggestion"):
        return None
    if strict and len(choices) > 1 and first["population"] < 5 * max(1, choices[1]["population"]):
        return None
    return first


def suggest_order(stops, origin=None, estimate=None):
    """Nearest-next proposal using coordinates only. Preserve the given order on ties."""
    remaining = list(stops)
    point = origin or remaining.pop(0)["city"]
    itinerary = [] if origin else [stops[0]]
    while remaining:
        i = min(range(len(remaining)), key=lambda j: (estimate or distance)(point, remaining[j]["city"]))
        stop = remaining.pop(i)
        itinerary.append(stop)
        point = stop["city"]
    return itinerary
