"""Resolve each destination in its own request. City snapshots only enrich known locations."""

import asyncio
import re
import sqlite3

import httpx

from app.db import SessionLocal
from app.multicity_geo import (
    _local_search,
    _saved_country_names,
    normalize,
    resolve_city,
)
from app.routers.catalog import places
from app.stay import local_time

from .calendar_route import dates
from .geo import CITIES, metres, osrm_url, shortlist
from .museum_hours import norm
from .personal import InvalidPlan, add_required, parse
from .photon_search import AREAS, discover
from .venue_checks import select_candidates


async def city_info(brief):
    name = brief["destination"]
    country = brief.get("country", "")
    code = await asyncio.to_thread(lambda: _saved_country_names().get(normalize(country))) if country else None
    query = name + (", " + (code or country) if country else "")
    local = await asyncio.to_thread(_local_search, query)
    hit = next((x for x in local if not x.get("country_suggestion")), None)
    if not hit:
        try:
            hit = await asyncio.wait_for(resolve_city(query, strict=False), 5)
        except (TimeoutError, httpx.HTTPError):
            hit = None
    return hit


async def catalog(brief):
    async with SessionLocal() as db:
        return await places(db, brief["destination"], brief.get("country"), external=True)


def tickets_for(trip, manual, zone=None):
    tickets = {}
    for side in ("outbound", "return"):
        entry = manual.get(side, {})
        ticket = (trip.meta.get("ticket_choice") or {}).get(side)
        if ticket:
            incoming = side == "outbound"
            moment = local_time(
                ticket, incoming, zone or trip.meta.get("timezone") or (trip.meta.get("brief") or {}).get("timezone")
            )
            if moment is None:
                raise InvalidPlan("В билете нет времени. Обновите предложения.")
            mode = ticket.get("mode", "other")
            mode = mode if mode in ("avia", "rail") else "other"
            tickets[side] = dict(
                mode=mode,
                time=moment.hour * 60 + moment.minute,
                buffer=entry.get("buffer", (90 if incoming else 180) if mode == "avia" else 45),
                offset=(moment.date() - (trip.start_date if incoming else trip.end_date)).days,
            )
        elif entry.get("time") is not None:
            tickets[side] = {a: entry.get(a) for a in ("mode", "time", "buffer")}
    return tickets


def catalog_point(p):
    cat = str(p.get("category") or "")
    text = cat + " " + p["title"]
    role = (
        "museum"
        if re.search("музе|museum|галере|gallery|博物", text, re.I)
        else "meal"
        if re.search("ресторан|кафе|restaurant|cafe|food", cat, re.I)
        else "walk"
    )
    return dict(
        uid=str(p["id"]),
        title=p["title"][:255],
        coordinates=[float(p["lat"]), float(p["lon"])],
        source="remanso",
        role=role,
        label=cat,
        address=p.get("address") or "",
        summary=p.get("description") or p.get("desc") or p.get("extract"),
        amenity="cafe" if re.search("кафе|cafe", cat, re.I) else "restaurant",
        photo=p.get("photo_s3") or p.get("photo"),
        wiki_url=p.get("wiki_url"),
    )


async def prepare(trip, body):
    brief = trip.meta["brief"]

    async def bounded(fn):
        try:
            return await asyncio.wait_for(fn(brief), 10)
        except (TimeoutError, httpx.HTTPError):
            return None

    city, rows = await asyncio.gather(bounded(city_info), bounded(catalog))
    from app.visit_search import visitable

    points = [catalog_point(p) for p in rows or [] if p.get("id") and visitable(p)]
    if not city and not points:
        raise InvalidPlan("Не удалось определить город. Выберите его из подсказок и уточните страну.")
    center = [float(city["lat"]), float(city["lon"])] if city else points[0]["coordinates"]
    if points and not any(metres(p["coordinates"], center) < 30000 for p in points):
        raise InvalidPlan("Не удалось однозначно определить город. Уточните страну.")
    k = next(
        (key for key, (_, _, xy) in CITIES.items() if metres(xy, center) < 15000),
        "world",
    )
    args = dict(
        tickets=tickets_for(trip, body.manual, (city or {}).get("tz")),
        picks=brief.get("place_ids", []),
        extras=body.extras,
        interests=brief.get("interests", []),
    )
    form = parse(k, args, center, days=brief["days"], catalog=points)
    b = {key: value for key, value in brief.items() if key not in ("place_ids", "origin", "region")}
    b.update(timezone=(city or {}).get("tz"), children=body.children)
    b["calendar"] = dates(b)
    form.update(center=center, catalog=points, brief=b, notices=[])
    if trip.meta.get("hotel_choice") or trip.meta.get("ticket_choice"):
        from .connections import booking_windows

        await asyncio.to_thread(booking_windows, trip, form)
    if not trip.start_date:
        form["notices"].append("Даты не выбраны. Часы работы и выходные нужно уточнить.")
    return k, form


def named_places(net, center, names, existing):
    """Only accept unambiguous exact matches with local coordinates and a POI type."""
    a, b = center
    known = {norm(p["title"]) for p in existing}
    for name in [q for q in names if norm(q) not in known][:2]:
        try:
            hits = (
                net.get(
                    "https://photon.komoot.io/api/",
                    params=dict(q=name, lat=a, lon=b, limit=5, bbox=f"{b - 0.45},{a - 0.35},{b + 0.45},{a + 0.35}"),
                    timeout=1.5,
                )
                .raise_for_status()
                .json()["features"]
            )
            matches = {}
            for hit in hits:
                tags = hit["properties"]
                title = tags.get("name")
                xy = hit["geometry"]["coordinates"][::-1]
                if not title or norm(title) != norm(name) or len(xy) != 2 or not metres(center, xy) < 30000:
                    continue
                kind = tags.get("osm_value")
                if kind not in (
                    "museum",
                    "gallery",
                    "cafe",
                    "restaurant",
                    "park",
                    "garden",
                    "viewpoint",
                    "monument",
                    "memorial",
                    "attraction",
                    "square",
                ):
                    continue
                uid = str(tags["osm_type"]) + str(tags["osm_id"])
                role = (
                    "museum" if kind in ("museum", "gallery") else "meal" if kind in ("restaurant", "cafe") else "walk"
                )
                matches[uid] = dict(uid=uid, title=title, coordinates=xy, role=role, source="photon", amenity=kind)
            if len(matches) == 1:
                known.add(norm(name))
                yield next(iter(matches.values()))
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            continue


def geography(net, k, metrics, brief, notify, form, get_profile=None):
    center = form["center"]
    old = form["catalog"]
    notify("catalog", points=old)
    extra, metrics["photon"] = discover(net, k, notify, center, undated=not brief.get("start_date"))
    if not extra:
        notify("local")
    profile = get_profile() if get_profile else {}
    queries = profile.get("search", [])
    extra.extend(named_places(net, center, queries, old + extra))
    candidates = old + extra
    enriched = []
    form["use_snapshot"] = False
    if k in CITIES and brief.get("start_date"):
        try:
            enriched = select_candidates(k, brief, old, extra, metrics, AREAS[k])
            form["use_snapshot"] = True
        except (sqlite3.Error, ValueError):
            form["notices"].append("Локальные расписания недоступны.")
    verified = {p["uid"]: p for p in enriched}
    pool = {}
    from app.visit_search import key as identity
    from app.visit_search import visitable

    pinned = {p["uid"] for p in form["required"]}
    seen = set()
    for p in sorted(candidates + enriched, key=lambda p: p["uid"] not in pinned):
        coords = p.get("coordinates") or []
        if len(coords) != 2 or not visitable(
            dict(title=p.get("title"), lat=coords[0], lon=coords[1], category=p.get("label"))
        ):
            continue
        if identity(p["title"]) in seen and p["uid"] not in pinned:
            continue
        if p["uid"] in pool or metres(center, p["coordinates"]) > 50000:
            continue
        point = dict(verified.get(p["uid"], p))
        seen.add(identity(p["title"]))
        if point["role"] != "walk" and p["uid"] not in verified:
            if form["use_snapshot"] and point.get("venue"):
                continue
            point["unverified"] = True
        pool[p["uid"]] = point
    for p in form["required"]:
        if p["source"] == "personal":
            continue
        if p["uid"] not in pool:
            raise InvalidPlan("Не удалось подтвердить расписание выбранного места «" + p["title"] + "».")
        p.update(pool[p["uid"]])
    if not pool and not form["required"]:
        raise InvalidPlan("В городе пока нет доступных мест. Добавьте свои точки или уточните город.")
    required = {p["uid"] for p in form["required"]}
    size = brief["days"]
    if form["use_snapshot"] and size <= 6:
        ranked = list(
            shortlist(
                k,
                [p for p in pool.values() if not p.get("unverified") and p["role"] != "breakfast"],
            ).values()
        )
    else:
        ranked = []
    names = {norm(q) for q in queries}
    seen = {p["uid"] for p in ranked}
    for uid, point in pool.items():
        if uid not in seen and norm(point["title"]) in names:
            ranked.append(point)
            seen.add(uid)
    for role, cap in [
        ("museum", max(10, size)),
        ("walk", max(24, size * 3)),
        ("meal", max(10, size)),
        ("breakfast", max(6, size)),
    ]:
        count = sum(p["role"] == role for p in ranked)
        for p in pool.values():
            if count >= cap:
                break
            if p["role"] != role or p["uid"] in seen or p["uid"] in required:
                continue
            if form["use_snapshot"] and p.get("unverified") and role != "museum":
                continue
            ranked.append(p)
            seen.add(p["uid"])
            count += 1
    pts = {str(i): dict(p, id=str(i)) for i, p in enumerate(ranked)}
    add_required(pts, form, k, brief)
    if not any(p["role"] in ("walk", "museum", "custom", "event") for p in pts.values()):
        raise InvalidPlan("Не нашлось мест для посещения. Добавьте свои точки или уточните город.")
    notify("shortlist", points=list(pts.values()))
    # Keep additional public restaurant candidates in the server distance matrix.
    # Do not change the guide's list, the selected IDs or the LLM input cost.
    seen = {p["uid"] for p in pts.values()}
    dining = [
        p
        for p in pool.values()
        if p["role"] == "meal" and p["uid"] not in seen and (not form["use_snapshot"] or not p.get("unverified"))
    ]
    room = min(20, max(0, 100 - len(pts)))
    # Cover several neighbourhoods instead of exhausting the allowance in the
    # first search centre returned by the provider.
    dining.sort(key=lambda p: (bool(p.get("unverified")), p["uid"]))
    stops = [p["coordinates"] for p in pts.values() if p["role"] in ("walk", "museum") and p["coordinates"]]
    if form.get("bookings"):
        hotel = form["bookings"][0].hotel
        if hotel and hotel.point.coordinates:
            stops.insert(0, hotel.point.coordinates)
    while room and dining and stops:
        previous_room = room
        for xy in stops:
            if not dining or not room:
                break
            p = min(dining, key=lambda row: metres(xy, row["coordinates"]))
            if metres(xy, p["coordinates"]) > 1500:
                continue
            dining.remove(p)
            i = str(len(pts))
            pts[i] = dict(p, id=i, role="dinner", dinner_only=True)
            room -= 1
        if room == previous_room:
            break
    located = [i for i, p in pts.items() if p.get("coordinates")]
    coords = [pts[i]["coordinates"] for i in located]
    try:
        if len(coords) > 100:
            raise ValueError()
        matrix = (
            net.get(osrm_url(coords), timeout=5).raise_for_status().json()["distances"] if len(coords) > 1 else [[0]]
        )
        if len(coords) > 1 and (len(matrix) != len(coords) or any(len(row) != len(coords) for row in matrix)):
            raise ValueError()
    except (httpx.HTTPError, ValueError, KeyError):
        matrix = [[metres(a, b) * 1.4 for b in coords] for a in coords]
        form["notices"].append("Пешеходные расстояния оценены по координатам. Проверьте переходы на карте.")
    notify("distances", count=len(pts))
    return dict(points=pts, ix={i: j for j, i in enumerate(located)}, matrix=matrix)
