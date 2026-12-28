"""Rank only map and catalog evidence. Never fetch arbitrary URLs or use model coordinates."""

import re
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from app import nearby_places, perf, place_search, route_edit, trip_context
from app.chat_consultation import answer_question
from app.config import get_settings
from app.route_edit_data import same_place
from app.route_template_data import norm, valid_coords

INVALID = re.compile(
    r"^(?:битва |сражение |история |население |список |биография |"
    r"исторические события|административное деление|battle of |history of |list of |"
    r"ужин с |обед с |осмотр города|прогулка по городу|завтрак$|обед$|ужин$)"
)
CATEGORIES = {
    "кафе": ("кофейн", "кафе", "coffee", "cafe", "café"),
    "ресторан": ("restaurant", "ресторан", "бистро"),
    "еда": ("еда", "food", "ресторан", "restaurant", "кафе", "cafe", "café", "бистро", "столовая"),
    "аквапарк": ("аквапарк", "water park", "water_park", "aquapark"),
    "музей": ("музе", "museum"),
    "парк": ("парк", "park", "garden", "сад"),
}


def key(name):
    return " ".join(re.findall(r"\w+", norm(name)))


def visitable(row):
    name = key(row.get("title"))
    return bool(
        name
        and not INVALID.search(name)
        and valid_coords(row)
        and not any(isinstance(row.get(k), bool) for k in ("lat", "lon"))
        and norm(row.get("category"))
        not in {
            "person",
            "event",
            "administrative",
            "country",
            "city",
            "state",
            "биография",
            "историческое событие",
            "событие",
            "административная единица",
        }
    )


def point(row):
    return float(row["lat"]), float(row["lon"])


def excluded_category(category, exclusions):
    # Match the start of category words, keeping stems such as "музе" and "кофейн".
    words = re.findall(r"[^\W_]+", category)
    names = {"музеи": "музей", "рестораны": "ресторан", "парки": "парк", "кафе": "кафе"}
    for label in exclusions:
        if label not in names:
            continue
        if label == "парки" and re.search(r"\bwater[ _-]+park\b", category):
            continue
        if any(word.startswith(CATEGORIES[names[label]]) for word in words):
            return True
    return False


def rank(rows, turn, center, path, excluded, anchor=None, prefs=None):
    prefs = prefs or {}
    query, kind = key(turn.query), key(turn.kind)
    terms = next((v for v in CATEGORIES.values() if any(w in kind for w in v)), (kind,))
    result = []
    for r in rows:
        if not visitable(r) or not r.get("id"):
            continue
        name = key(r["title"])
        loc = point(r)
        if name in excluded or place_search.km(center, loc) > 45:
            continue
        text = norm(" ".join(str(r.get(k) or "") for k in ("category", "title", "description", "address")))
        if kind and not any(w in text for w in terms):
            continue
        if turn.feature and not any(w[:5] in text for w in key(turn.feature).split() if len(w) >= 4):
            continue
        if (
            prefs.get("skip_coffee")
            and not query
            and re.search(r"кофейн|coffee|кофе с собой", norm(str(r.get("category")) + " " + name))
        ):
            continue
        category = norm(r.get("category"))
        if not query and excluded_category(category, prefs.get("exclude", [])):
            continue
        cuisine = prefs.get("cuisine", "")
        evidence = norm(str(r.get("cuisine") or "") + " " + str(r.get("description") or ""))
        preferred = bool(cuisine and cuisine[:-2] in evidence and kind in ("кафе", "еда", "ресторан"))
        exact = name == query
        similarity = SequenceMatcher(None, name, query).ratio() if query else 0
        if query and query != kind and query not in name and similarity < 0.79:
            continue
        radius = min(turn.radius_km, turn.max_distance_km) if turn.max_distance_km is not None else turn.radius_km
        if anchor and place_search.km(loc, anchor) > radius:
            continue

        def dist(p, loc=loc):
            return place_search.km(loc, p)

        cost = min(map(dist, path), default=dist(center))
        if len(path) > 1:
            cost = min(dist(a) + dist(b) - place_search.km(a, b) for a, b in zip(path, path[1:], strict=False))
        result.append(((not exact, not preferred, -similarity, dist(anchor) if anchor else cost), r))
    unique = []
    for _, row in sorted(result, key=lambda x: x[0]):
        if any(
            row["id"] == p["id"]
            or (key(row["title"]) == key(p["title"]) and place_search.km(point(row), point(p)) < 0.12)
            for p in unique
        ):
            continue
        unique.append(row)
    return unique[: turn.count]


async def find(session, trip, turn, day, seen, message, *, retry=False):
    city = trip.destination
    purpose = re.fullmatch(
        r"(кафе|ресторан|заведение|место)(?:\s+(?:на|для))?\s+(обед\w*|ужин\w*|завтрак\w*)", key(turn.query)
    )
    if purpose:
        turn.kind = purpose[1] if purpose[1] in ("кафе", "ресторан") else "еда"
        turn.meal = next(
            name
            for stem, name in (("обед", "lunch"), ("ужин", "dinner"), ("завтрак", "breakfast"))
            if purpose[2].startswith(stem)
        )
        turn.query = ""
    if key(turn.feature) in ("обед", "на обед", "для обеда", "ужин", "завтрак"):
        turn.feature = ""
    if key(turn.query) in CATEGORIES and not turn.kind:
        turn.kind, turn.query = turn.query, ""
    brief = {**(trip.meta.get("brief") or {}), "destination": city}
    from app.hybrid.world import city_info

    hit = await place_search.optional(city_info(brief), None)
    if not hit or not valid_coords(hit):
        return [], "Не удалось подтвердить город. Уточните населённый пункт и страну."
    center = point(hit)
    links = place_search.URL.findall(message)
    pin = host = None
    if links:
        link = links[0].rstrip(".,;")
        if len(links) != 1 or not place_search.parse_url(link):
            return [], "Нужна одна ссылка на объект."
        target = place_search.parse_url(await place_search.optional(place_search.expand(link), link))
        if not target:
            return [], "Не удалось проверить адрес ссылки."
        pin, term = place_search.map_target(target)
        if pin:
            pin = tuple(map(float, pin))
            if not valid_coords(dict(zip(("lat", "lon"), pin, strict=False))) or place_search.km(center, pin) > 45:
                return [], "Метка за пределами города. Уточните адрес."
        if term and not place_search.PAIR.fullmatch(term):
            turn.query, turn.kind = term[:150], ""
        elif not pin:
            host = target.hostname.removeprefix("www.")
    rows = await route_edit._candidates(
        session, city, (), [turn.query] if turn.query else [], country=brief.get("country")
    )
    if host:
        rows = [p for p in rows if (urlsplit(p.get("url") or "").hostname or "").removeprefix("www.") == host]
        if len(rows) != 1:
            return [], "Сайт не удалось связать с одной карточкой. Пришлите название и адрес."
        turn.query = rows[0]["title"]
    if pin:
        rows = [p for p in rows if visitable(p) and place_search.km(pin, point(p)) < 0.12]
        if len(rows) != 1:
            return [], "Не могу однозначно связать метку и заведение. Как оно называется?"
        turn.query = rows[0]["title"]
    path = [
        (x.lat, x.lon)
        for x in sorted(trip.items, key=lambda x: x.position)
        if x.day == day and x.lat is not None and x.lon is not None
    ]
    excluded = set(seen)
    visits = [dict(title=x.title, lat=x.lat, lon=x.lon, data=getattr(x, "data", {})) for x in trip.items]
    anchor = None
    reference = turn.near or getattr(turn, "after", "")
    if reference:
        try:
            saved = trip_context.landmark(trip, reference, day)
        except trip_context.ContextError as exc:
            return [], str(exc)
        hotel = trip.meta.get("hotel_choice") or {}
        if saved:
            anchor = point(saved)
        elif "отел" in norm(reference) and valid_coords(hotel):
            anchor = point(hotel)
        else:
            matches = [r for r in rows if visitable(r) and key(r["title"]) == key(reference)]
            if not matches:
                matches = await place_search.optional(nearby_places.resolve_address(city, reference), [])
                matches = [r for r in matches if key(r["title"]) == key(reference) and visitable(r)]
            if len(matches) != 1:
                return [], "Не удалось однозначно найти ориентир. Уточните его адрес."
            anchor = point(matches[0])

    if not anchor and getattr(turn, "meal", None):
        anchor = nearby_places.meal_center(trip, day, turn.meal)

    def results():
        available = [r for r in rows if visitable(r) and not any(same_place(v, r) for v in visits)]
        from app.trip_advice import preferences

        return rank(available, turn, center, path, excluded, anchor, preferences(trip))

    found = results()
    if not links and len(found) < turn.count:
        kind = next((k for k, v in CATEGORIES.items() if any(w in norm(turn.kind) for w in v)), None)
        if kind in ("кафе", "ресторан", "еда", "аквапарк"):
            providers = (
                ["cafe", "restaurant"]
                if kind == "еда"
                else [{"кафе": "cafe", "ресторан": "restaurant", "аквапарк": "water_park"}[kind]]
            )
            origin = tuple(round(x, 2) for x in (anchor or (path[-1] if path else center)))
            for provider in providers:
                rows.extend(
                    await place_search.optional(
                        nearby_places._fetch(f"dining2:{provider}:{origin}", origin, provider), []
                    )
                )
            found = results()
        if len(found) < turn.count:
            query = (
                "Найди конкретные места в городе "
                + city
                + ": "
                + " ".join((turn.kind, turn.query, turn.feature, turn.near))
            )
            if retry:
                query += ". Подбери другие заведения с точным адресом рядом с маршрутом"
                query += {"lunch": " для обеда", "breakfast": " для завтрака", "dinner": " для ужина"}.get(
                    turn.meal, ""
                )
            if seen:
                query += ". Исключи " + ", ".join(seen[-12:])
            answer = await place_search.optional(
                answer_question(trip, [], query, search_places=True, selected_day=day),
                None,
                get_settings().chat_web_search_timeout_seconds + 7,
            )
            if answer:
                rows.extend(p for p in answer[1] if key(p["city"]) == key(city))
                found = results()
    perf.event("place_search_result", count=len(found), anchored=anchor is not None, day=day)
    return (
        found,
        "" if found else "Новых совпадений с подтверждёнными координатами нет. Уточните адрес или соседний район.",
    )
