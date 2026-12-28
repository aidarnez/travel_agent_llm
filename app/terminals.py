'''Resolve transport terminals when the provider only supplies a label or a code.'''
import re

from app.route_template_data import norm, valid_coords

# WGS84 airport locations, never substitute a city centre for an unknown IATA code.
_AIRPORTS = {
    "KZN": (55.60844, 49.29824),  # https://www.uralairlines.ru/airports/kzn/
}


def airport_point(details, title):
    for field in ("iata", "iata_code", "airport_code", "code"):
        code = str(details.get(field) or "").strip().upper()
        if re.fullmatch("[A-Z]{3}", code):
            return _AIRPORTS.get(code)
    for code in re.findall(r"\b[A-Z]{3}\b", title):
        if code in _AIRPORTS:
            return _AIRPORTS[code]
    return None


# Public station buildings (WGS84), keyed by city and terminal, never by city alone.
# Sources: ru.wikipedia.org, station pages, section «Координаты».
_STATIONS = {
    ("санкт-петербург", "московский вокзал"): (59.92861, 30.36250),
    ("санкт-петербург", "ладожский вокзал"): (59.93194, 30.44083),
    ("казань", "казань-пассажирская"): (55.78806, 49.09972),
    ("казань", "казань-2"): (55.84306, 49.08056),
    ("москва", "казанский вокзал"): (55.77333, 37.65639),
    ("москва", "ленинградский вокзал"): (55.77611, 37.65528),
    ("москва", "восточный вокзал"): (55.80278, 37.74639),
}
_ALIASES = {"казань-1": "казань-пассажирская", "восстание-пассажирская": "казань-2",
            "санкт-петербург-главный": "московский вокзал"}
_CODES = {"2004001": "московский вокзал", "2004006": "ладожский вокзал",
          "2060500": "казань-пассажирская", "2060961": "казань-2", "2000003": "казанский вокзал"}
_resolved = {}


def station_key(title, city):
    name = norm(title)
    code = re.search(r"\((\d{7})\)", name)
    name = re.sub(r"\s*\(\d{7}\)", "", name)
    parts = re.split(r"\s+[—–-]\s+", name, maxsplit=1)
    city = norm(city) or (parts[0] if len(parts) > 1 else "")
    station = parts[-1].strip()
    if city == "казань" and station in ("казань пасс", "казань-пасс", "казань пасс."):
        station = "казань-пассажирская"
    elif (city, station) not in _STATIONS and station not in _ALIASES:
        station = station.removeprefix(city + " ").strip()
    if code and station in (city, ""):
        station = _CODES.get(code[1], "")
    return city, _ALIASES.get(station, station)


def terminal_point(title, city):
    key = station_key(title, city)
    return _STATIONS.get(key) or _resolved.get(key)


def fill_event_points(meta, city):
    '''Read-time repair for old schedules without modifying a saved revision.'''
    from app.scheduling.service import normalize_ticket
    choices = meta.get("ticket_choice") or {}
    if not choices or not meta.get("schedule"):
        return meta
    days = []
    for day in meta["schedule"]["days"]:
        events = []
        for event in day["events"]:
            if event.get("kind") in ("arrival", "departure") and not event.get("coordinates"):
                inbound = event["kind"] == "arrival"
                ticket = normalize_ticket(choices.get("outbound" if inbound else "return"), inbound, [], city)
                if ticket and ticket.point.coordinates:
                    event = {**event, "coordinates": list(ticket.point.coordinates)}
            events.append(event)
        days.append({**day, "events": events})
    return {**meta, "schedule": {**meta["schedule"], "days": days}}


async def lookup_station(city, title):
    from app.places import _osm
    key = station_key(title, city)
    city, name = key
    if not city or not name or name == city:
        return None
    if known := terminal_point(title, city):
        return known
    rows = await _osm({"q": f"{name}, {city}", "limit": 6, "namedetails": 1, "addressdetails": 1})
    for row in rows:
        if row.get("type") not in {"station", "train_station", "halt"} or not valid_coords(row):
            continue
        aliases = [row.get("name"), *(row.get("namedetails") or {}).values()]
        if name not in {norm(s) for s in aliases} or city not in norm(row.get("display_name")):
            continue
        if len(_resolved) >= 512:
            _resolved.clear()
        _resolved[key] = float(row["lat"]), float(row["lon"])
        return _resolved[key]
