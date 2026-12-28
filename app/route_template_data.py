"""Deterministic catalog itinerary builder using catalog and user favorites."""

import math
import re
from urllib.parse import urlsplit

TEMPLATE_ID = "city_catalog_v6"
DAYS = (
    (
        "Красная площадь и Кремль",
        ((20, "09:30", 45), (1, "10:30", 150), (2, "14:00", 45), (3, "15:00", 60), (21, "16:15", 45), (8, "17:15", 60)),
    ),
    ("Арбат и искусство", ((9, "10:00", 90), (7, "12:00", 120), (16, "15:00", 45), (24, "16:15", 75))),
    ("ВДНХ и космическая Москва", ((19, "10:00", 120), (6, "13:00", 150), (14, "16:30", 90))),
)
MOSCOW = {"москва", "moscow"}


def eligible(brief, message):
    """Fast path for simple new-trip form; preserve LLM for custom requests."""
    if set(brief) != {"destination", "days"}:
        return False
    city = str(brief["destination"]).strip().casefold()
    days = brief["days"]
    if not city or not isinstance(days, int) or not 1 <= days <= 60:
        return False
    return bool(re.fullmatch(re.escape(city) + rf"\s*,\s*{days}\s+(?:день|дня|дней)\.?", message.strip().casefold()))


def attraction_id(number):
    return f"moscow_{number:03d}"


def norm(value):
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def valid_coords(row):
    try:
        lat, lon = float(row["lat"]), float(row["lon"])
        # Match the Web Mercator map and the browser's coordinate check.
        return (
            math.isfinite(lat)
            and math.isfinite(lon)
            and (lat != 0 or lon != 0)
            and abs(lat) <= 85.051129
            and abs(lon) <= 180
        )
    except (KeyError, TypeError, ValueError):
        return False


DAY_START, DAY_END = 9 * 60 + 30, 18 * 60 + 30
LUNCH_START, LUNCH_END = 13 * 60, 14 * 60
MAX_STOPS = 6


def distance(a, b):
    """Great-circle distance (km), not a mapped road distance."""
    lat1, lat2 = map(math.radians, (float(a["lat"]), float(b["lat"])))
    dlat = lat2 - lat1
    dlon = math.radians(float(b["lon"]) - float(a["lon"]))
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1, max(0, h))))


def travel_estimate(a, b):
    if a is None:
        return 0, 0.0
    km = distance(a, b)
    # Approximate detour plus walking/transit allowance; no routing API.
    minutes = 5 + km * 1.25 / 4 * 60 if km <= 1.8 else 15 + km * 1.35 / 18 * 60
    return math.ceil(minutes / 5) * 5, round(km, 2)


def visit_minutes(row):
    explicit = row.get("visit_minutes")
    if isinstance(explicit, int) and 15 <= explicit <= 240:
        return explicit
    category = norm(row.get("category"))
    for substr, duration in (
        ("зоопарк", 180),
        ("океанариум", 150),
        ("музей", 120),
        ("планетарий", 90),
        ("спорт", 120),
        ("природ", 120),
        ("парк", 90),
        ("театр", 90),
        ("смотров", 45),
        ("храм", 45),
        ("улиц", 60),
        ("архитект", 45),
    ):
        if substr in category:
            return duration
    return 75


def time_string(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def slot(row, previous, end):
    travel, km = travel_estimate(previous, row)
    start = end + travel
    duration = visit_minutes(row)
    if start + duration > DAY_END or (previous is not None and travel > 90):
        return None
    return start, duration, travel, km


def safe_url(url):
    try:
        return (
            url
            if isinstance(url, str)
            and len(url) <= 1024
            and urlsplit(url).scheme in ("https", "http")
            and urlsplit(url).hostname
            else None
        )
    except ValueError:
        return None


def item(row, start, duration, travel=0, km=0):
    return dict(
        title=str(row["title"])[:255],
        location_name=str(row["title"])[:255],
        description=str(row["description"]) if row.get("description") else None,
        start_time=start,
        lat=float(row["lat"]),
        lon=float(row["lon"]),
        url=safe_url(row.get("url")),
        category="sight",
        duration_minutes=duration,
        attraction_id=row.get("catalog_id"),
        estimated_travel_min=travel,
        estimated_distance_km=km,
        wiki_url=safe_url(row.get("wiki_url")),
        photo=safe_url(row.get("photo")),
        photo_source=safe_url(row.get("photo_source")),
    )


def city_keys(city):
    key = norm(city)
    return MOSCOW if key in MOSCOW else {key}


INTEREST_WORDS = {
    "музеи": ("музе", "галере", "выставоч"),
    "история": ("кремл", "храм", "собор", "мечет", "монастыр", "памятник", "истор"),
    "природа": ("заповед", "природ", "пляж", "ботанич"),
    "архитектура": ("дворец", "усадьб", "башн", "архитект", "особняк"),
    "гастрономия": ("рынок", "кафе", "ресторан", "кухн", "гастро", "пекарн"),
    "отдых": ("пляж", "сквер", "курорт", "термальн", "санатор"),
    "приключения": ("веревочн", "рафтинг", "скалодром", "тропа", "поход"),
    "шопинг": ("магазин", "торгов", "рынок", "бутик", "аутлет"),
    "ночная жизнь": ("ночной клуб", "бар ", "дискотек", "караоке"),
    "фотография": ("смотров", "панорам", "фотограф", "видовая"),
    "пляжи": ("пляж",),
    "необычные места": ("необыч", "подземел", "катакомб", "стрит-арт"),
    "spa": ("спа-", "термальн", "банный", "сауна"),
    "спорт": ("стадион", "каток", "скейт", "велотрек", "бассейн"),
    "с детьми": ("зоопарк", "аквапарк", "аттракцион", "детск", "кукол", "кукольн", "океанариум"),
}


def assemble_data(rows, days=3, favorites=(), city="Москва", interests=(), pace="moderate", *, travel_days=()):
    if not isinstance(days, int) or not 1 <= days <= 60:
        return None
    by_id = {}
    seen = set()
    for row in rows:
        if valid_coords(row) and norm(row.get("title")) and row.get("id") is not None:
            identity = (norm(row["title"]), round(float(row["lat"]), 3), round(float(row["lon"]), 3))
            if identity in seen:
                continue
            seen.add(identity)
            key = str(row["id"])
            by_id[key] = {**row, "catalog_id": key}
    if not by_id:
        return None
    core = [attraction_id(n) for _, stops in DAYS for n, _, _ in stops] if norm(city) in MOSCOW else []
    preferred = []
    title_index = {norm(row["title"]): key for key, row in by_id.items()}
    for fav in favorites:
        if norm(fav.get("city")) not in city_keys(city):
            continue
        key = str(fav.get("place_key") or "")
        catalog_key = key.removeprefix("catalog:") if key.startswith("catalog:") else None
        match = catalog_key if catalog_key in by_id else title_index.get(norm(fav.get("title")))
        if match is None and not catalog_key:
            data = fav.get("data") or {}
            if fav.get("title") and valid_coords(data):
                match = "favorite:" + key
                by_id[match] = dict(
                    title=fav["title"],
                    description=data.get("desc"),
                    lat=data["lat"],
                    lon=data["lon"],
                    url=data.get("url"),
                    category=data.get("cat"),
                )
                title_index[norm(fav["title"])] = match
        if match in by_id and match not in preferred:
            preferred.append(match)
    # Ranked candidates remain available until they fit, favorites always take priority.
    terms = [norm(x) for x in interests if isinstance(x, str) and norm(x)]

    def relevance(k):
        category = norm(by_id[k].get("category"))
        title = norm(by_id[k].get("title"))
        walking = ("парк", "улиц", "набережн", "площад", "сквер", "прогул", "бульвар")
        return sum(
            t in category
            or t in title
            or (len(t) >= 4 and t[:4] in category)
            or (t == "природа" and re.search(r"\b(?:парк|сад|лес|озеро)\b", category + " " + title) is not None)
            or (t.startswith("прогул") and any(w in category or w in title for w in walking))
            or any(word in category or word in title for word in INTEREST_WORDS.get(t, ()))
            for t in terms
        )

    ranked = list(dict.fromkeys([k for k in core if k in by_id] + list(by_id)))
    external = any("quality_score" in r for r in by_id.values())
    ranked.sort(key=lambda k: (relevance(k), by_id[k].get("quality_score", 0) if external else 0), reverse=True)
    if external:
        ranked = ranked[: max(16, days * 10)]
    order = list(dict.fromkeys(preferred + ranked))
    priority = set(preferred)
    # Allow a longer visit to a museum explicitly saved by the traveller.
    for key in priority:
        row = by_id[key]
        if "музе" in norm(row.get("category")) and not row.get("visit_minutes"):
            row["visit_minutes"] = 180
    # Choose every day's geographic anchor before visiting any attraction. This prevents
    # several days starting in the same dense center merely because its places rank high.
    anchors = []
    if norm(city) in MOSCOW and days == 3 and not preferred and not interests:
        anchors = [k for k in map(attraction_id, (2, 9, 6)) if k in by_id]
    if not anchors:
        anchors = [order[0]]
    while len(anchors) < min(days, len(order)):
        candidates = [k for k in order if k not in anchors]
        separation = {k: min(distance(by_id[k], by_id[a]) for a in anchors) for k in candidates}

        # R7: якорь дня должен собрать вокруг себя хотя бы одного соседа — место, которое
        # ближе к нему, чем к уже выбранным якорям. Иначе изолированное место становится
        # днём из одного пункта; как обычный кандидат оно всё равно попадёт в ближайший кластер.
        def viable(key, candidates=candidates, separation=separation):
            return any(other != key and distance(by_id[key], by_id[other]) < separation[other] for other in candidates)

        # First spread out favorites and ranked highlights by at least 2 km. If the
        # catalog is compact, choose the most separated remaining candidate instead.
        far = [k for k in candidates if separation[k] >= 2]
        far_favorites = [k for k in far if k in priority]

        # A distant lone highlight is a poor base for a full day. Prefer
        # clusters with at least two nearby neighbours, unless explicitly saved.
        def has_neighbours(key, candidates=candidates):
            count = 0
            for other in candidates:
                if other != key and distance(by_id[key], by_id[other]) <= 2:
                    count += 1
                    if count == 2:
                        return True
            return False

        group = next((k for k in far if has_neighbours(k)), None)
        if terms and not far_favorites:
            # A compact, relevant neighbourhood beats a remote cluster of unrelated stops.
            def neighbourhood(k, candidates=candidates, separation=separation):
                neighbours = (
                    other
                    for other in candidates
                    if other != k and distance(by_id[k], by_id[other]) <= min(1.5, separation[other])
                )
                return sum(1 + bool(relevance(other)) for other in neighbours)

            nearby = [k for k in candidates if separation[k] >= 1 and relevance(k)]
            if nearby:
                # Bound the neighbourhood scan even for a large external catalog.
                group = max(nearby[:24], key=lambda k: min(5, neighbourhood(k)))
        next_anchor = (
            far_favorites[0]
            if far_favorites
            else group
            or next((k for k in candidates if separation[k] >= 1 and has_neighbours(k)), None)
            or max(candidates, key=lambda k: separation[k])
        )
        if not viable(next_anchor):
            spread = sorted(candidates, key=lambda k: separation[k], reverse=True)
            next_anchor = next((k for k in [*far_favorites, *far, *spread] if viable(k)), next_anchor)
        anchors.append(next_anchor)
    if travel_days and len(anchors) == days:
        # Give the first choice a full day where possible.
        slots = sorted(range(days), key=lambda i: i + 1 in travel_days)
        anchors = [key for _, key in sorted(zip(slots, anchors, strict=False))]
    clusters = {a: [] for a in anchors}
    for key in order:
        anchor = key if key in clusters else min(anchors, key=lambda a: distance(by_id[key], by_id[a]))
        clusters[anchor].append(key)
    result = []
    used = set()
    base_limit = {"relaxed": 3, "moderate": 4, "packed": 5}.get(pace, 4)
    for i in range(days):
        if i >= len(anchors):
            result.append(
                dict(
                    day=i + 1,
                    title="Свободный день",
                    items=[
                        dict(
                            kind="note",
                            title="Свободное время",
                            description="День для отдыха или дополнительных мест по твоему выбору.",
                        )
                    ],
                )
            )
            continue
        anchor = anchors[i]
        # Only locations belonging to this cluster; other days retain their own anchors.
        local = [k for k in clusters[anchor] if k not in used]
        end, previous, items = DAY_START, None, []
        while local and len(items) < MAX_STOPS:
            feasible = []
            for rank, key in enumerate(local):
                if not items and key != anchor:
                    continue
                row = by_id[key]
                timing = slot(row, previous, end)
                if timing:
                    km = distance(by_id[anchor], row)
                    if len(items) >= base_limit - int(i + 1 in travel_days) and (
                        pace == "relaxed" or key not in priority
                    ):
                        continue
                    if terms and items and key not in priority and km > (3 if relevance(key) else 1.5):
                        continue
                    if travel_days and items and key not in priority and pace == "moderate":
                        # The template runs before hotel, meal and terminal anchors exist.
                        # Reserve room for them instead of filling the whole day with visits.
                        minutes = sum(x["duration_minutes"] for x in items) + timing[1]
                        if minutes > (240 if i + 1 in travel_days else 360):
                            continue
                    feasible.append((key, timing, rank, km))
            if not feasible:
                break

            # Interest matches may justify a detour, but not a cross-city
            # round trip. After a long visit, reserve time for breaks.
            def cost(option, previous=previous):
                key, timing, rank, km = option
                leg = distance(previous, by_id[key]) if previous else 0
                quality = by_id[key].get("quality_score", 0) / 50 if external else 0
                return (key not in priority, km + leg * 0.65 - min(1, relevance(key)) * 1.25 - quality, rank)

            key, timing, _, _ = min(feasible, key=cost)
            if items and key not in priority and timing[0] + timing[1] > DAY_END - 75:
                local.remove(key)
                continue
            start, duration, travel, km = timing
            row = by_id[key]
            items.append(item(row, time_string(start), duration, travel, km))
            used.add(key)
            local.remove(key)
            end, previous = start + duration, row
        result.append(dict(day=i + 1, title=f"{city}: {by_id[anchor]['title']}"[:255], items=items))
    return dict(title=f"{city} — маршрут по дням"[:255], destination=city, days=result)
