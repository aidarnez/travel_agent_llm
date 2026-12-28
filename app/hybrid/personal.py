"""Time-window insertion for interactive three-day plans. All appointment times are local."""

import json
import re
from collections import Counter
from datetime import date
from functools import lru_cache
from math import ceil, isfinite
from pathlib import Path
from random import Random

from app.scheduling.config import MAX_SELECTED_PLACES

from . import mobility
from .calendar_route import PinConflict, dates, practical_info, safe_tip
from .day_window import (
    ACTIVITIES,
    MEALS,
    activity_budget,
    activity_minutes,
    coverage_gaps,
    evening_ok,
    last_activity,
    preferred,
    road_minutes,
    visit_minutes,
    visit_targets,
)
from .dining import describe, lunch_penalty
from .geo import metres
from .museum_hours import RULES, norm
from .preferences import duration_floor, limits, permits
from .venue_checks import attach, load_snapshot, lunch

GALLERY = json.loads((Path(__file__).parent / "gallery.json").read_bytes())
THEMES = (
    "Архитектура",
    "Музеи",
    "Природа",
    "История",
    "Прогулки",
    "Гастрономия",
    "Фотография",
    "С детьми",
)
CATEGORIES = {"museum": "Музеи", "walk": "Прогулки", "meal": "Гастрономия"}
PATTERNS = {
    "С детьми": "зоопарк|аквапарк|аттракцион|детск|кукол|океанариум|zoo|aquarium|children|playground",
    "Природа": "сад|парк|park|garden|公园|сквер",
    "История": "музей|museum|собор|храм|мемориал|historic|форт|истори|monument|мечеть|博物馆",
    "Архитектура": "здание|манеж|мост|building|собор|башн|дворец|дом |храм|форт|мечеть|квартал",
    "Фотография": "храм|вид|мечеть|набережн|площад|bridge|башня|monument|скульптур|парк|海",
}


class InvalidPlan(ValueError):
    pass


def themes(p):
    return [
        t
        for t in THEMES
        if CATEGORIES.get(p["role"]) == t or (t in PATTERNS and re.search(PATTERNS[t], p["title"], re.I))
    ]


def trip_bounds(tickets, days=3):
    if not isinstance(tickets, dict) or set(tickets) - {"outbound", "return"}:
        raise InvalidPlan("Проверьте билеты.")
    start, finish = 0, days * 1440
    for side, leg in tickets.items():
        if (
            not isinstance(leg, dict)
            or set(leg) - {"mode", "time", "buffer", "offset"}
            or type(leg.get("offset", 0)) is not int
            or leg.get("mode") not in ("avia", "rail", "other")
        ):
            raise InvalidPlan("Укажите транспорт.")
        at, reserve = leg.get("time"), leg.get("buffer")
        if type(at) is not int or type(reserve) is not int or not 0 <= at < 1440 or not 0 <= reserve <= 360:
            raise InvalidPlan("Укажите местное время и запас от 0 до 360 минут.")
        if side == "outbound":
            start = leg.get("offset", 0) * 1440 + at + reserve
        else:
            finish = (days - 1) * 1440 + leg.get("offset", 0) * 1440 + at - reserve
    if finish <= start:
        raise InvalidPlan("Между прибытием и отъездом нет времени. Проверьте билеты и запас на дорогу.")
    def clamp(n):
        return max(0, min(1440, n))
    return [(clamp(start - j * 1440), clamp(finish - j * 1440)) for j in range(days)]


def parse(k, data, center, *, days=3, catalog=None):
    if not isinstance(data, dict):
        raise InvalidPlan("Проверьте анкету.")
    tickets = data.get("tickets", {})
    bounds = trip_bounds(tickets, days)
    interests = data.get("interests", [])
    picks = data.get("picks", [])
    extras = data.get("extras", [])
    if not all(isinstance(a, list) for a in (interests, picks, extras)) or any(
        not isinstance(t, str) or len(t) > 80 for t in interests
    ):
        raise InvalidPlan("Проверьте выбранные интересы.")
    known = {p["uid"]: p for p in (catalog if catalog is not None else GALLERY[k])}
    if len(extras) + len(picks) > MAX_SELECTED_PLACES:
        raise InvalidPlan(f"Можно выбрать до {MAX_SELECTED_PLACES} мест и событий.")
    if any(not isinstance(i, str) or i not in known for i in picks):
        raise InvalidPlan("Одно из выбранных мест недоступно. Обновите подборку.")
    required = [dict(known[i]) for i in dict.fromkeys(picks)]
    for pos, raw in enumerate(extras):
        if not isinstance(raw, dict):
            raise InvalidPlan("Проверьте добавленные места.")
        title = raw.get("title", "")
        addr = raw.get("address", "")
        xy = raw.get("coords")
        role = raw.get("role")
        if (
            role not in ("custom", "event")
            or not isinstance(title, str)
            or not 1 <= len(title.strip()) <= 100
            or not isinstance(addr, str)
            or len(addr) > 250
        ):
            raise InvalidPlan("Укажите название места или события до 100 символов.")
        if xy is not None and (
            not isinstance(xy, list)
            or len(xy) != 2
            or not all(type(v) in (int, float) and isfinite(v) for v in xy)
            or metres(center, xy) > 50000
        ):
            raise InvalidPlan("Проверьте расположение на карте выбранного города.")
        p = dict(
            uid="own-" + str(pos),
            title=title.strip(),
            address=addr.strip(),
            coordinates=xy,
            role=role,
            source="personal",
        )
        if role == "event":
            day, a, z = [raw.get(t) for t in ("day", "start", "end")]
            if not all(type(t) is int for t in (day, a, z)) or not (0 <= day < days and 0 <= a < z <= 1440):
                raise InvalidPlan("Окончание события должно быть позже начала в тот же день.")
            if a < bounds[day][0] or z > bounds[day][1]:
                raise InvalidPlan(
                    "Событие «" + p["title"] + "» не помещается между прибытием и отъездом с учётом дороги."
                )
            if any(q.get("day") == day and a < q["fixed"] + q["duration"] and q["fixed"] < z for q in required):
                raise InvalidPlan("Два события пересекаются. Измените время одного из них.")
            p.update(day=day, fixed=a, duration=z - a)
        else:
            duration = raw.get("duration", 60)
            if type(duration) is not int or not 10 <= duration <= 480:
                raise InvalidPlan("Укажите длительность от 10 до 480 минут.")
            p.update(duration=duration)
        required.append(p)
    return dict(
        interests=list(dict.fromkeys(interests)),
        required=required,
        bounds=bounds,
        tickets=tickets,
    )


def add_required(points, form, k, b):
    by_uid = {p["uid"]: p for p in points.values()}
    rows = load_snapshot(k)[0] if form.get("use_snapshot", k in GALLERY) else {}
    for p in form["required"]:
        if p["uid"] in by_uid:
            continue
        p = dict(p)
        if p["role"] in ("meal", "museum") and not p.get("rule") and not p.get("unverified") and not p.get("venue"):
            row = rows.get(p["uid"])
            if not row or not attach(k, p, row, dates(b)):
                raise InvalidPlan("Не удалось проверить расписание места «" + p["title"] + "».")
        i = str(len(points))
        points[i] = dict(p, id=i, category=p["role"])

    # Use the same checked OSM snapshot and distance matrix for morning stops.
    from .photon_search import AREAS

    if not rows:
        return
    anchors = AREAS[k]
    used = {p["uid"] for p in points.values()}
    candidates = []
    for uid, row in rows.items():
        role, name, lat, lon, raw, meta = row
        if role != "meal" or uid in used or not name or not raw or lat is None or lon is None:
            continue
        if not any(c.isalpha() for c in name) or meta.get("breakfast") == "no":
            continue
        if re.search(
            r"barbecue|pub|hookah|beer|cocktail|alcohol|кальян|пивной",
            name + " " + (meta.get("cuisine") or ""),
            re.I,
        ):
            continue
        dist, j = min((metres([lat, lon], a), j) for j, a in enumerate(anchors))
        if dist > 2200:
            continue
        preferred = bool(
            re.search(
                "breakfast|coffee|bakery|pancake|кофе|пекар|завтрак|кондитер|блинн|булочн",
                name + " " + (meta.get("cuisine") or ""),
                re.I,
            )
        )
        if (
            not preferred
            and meta.get("breakfast") != "yes"
            and re.search(
                "shawarma|kebab|burger|шаурм|шаверм|бургер|лаваш|пицц|суши",
                name + " " + (meta.get("cuisine") or ""),
                re.I,
            )
        ):
            continue
        candidates.append((dist - 450 * preferred - 350 * (meta.get("breakfast") == "yes"), j, uid))
    per_area = Counter()
    calendar = dates(b)
    for _, j, uid in sorted(candidates):
        if len(points) >= 99 or sum(per_area.values()) >= 12:
            break
        if per_area[j] >= ceil(12 / len(anchors)):
            continue
        row = rows[uid]
        i = str(len(points))
        p = dict(
            id=i,
            uid=uid,
            role="meal",
            title=row[1],
            coordinates=list(row[2:4]),
            source="osm",
            category="meal",
        )
        if not attach(k, p, row, calendar):
            continue
        if not any(visit(dict(p, role="breakfast"), day, 0, {}) for day in calendar):
            continue
        points[i] = dict(p, role="breakfast")
        per_area[j] += 1


def public_name(p):
    return {"custom": "Личное место", "event": "Личное событие"}.get(p["role"], p["title"])


def travel(db, p, q):
    if p is None or q["source"] == "pause" or p["source"] == "pause":
        return 0, 0
    if not p["coordinates"] or not q["coordinates"]:
        return 30, 0
    m = db["matrix"][db["ix"][p["id"]]][db["ix"][q["id"]]]
    if m is None:
        return 2000, 0
    return 5 * ceil(m / 300) + 5, m


def visit(p, day, earliest, blocks, *, walk_end=None):
    role = p["role"]
    if role == "event":
        return (p["fixed"], p["fixed"] + p["duration"]) if earliest <= p["fixed"] else None
    a = max(480 if walk_end and role == "walk" else 570, earliest, p.get("not_before", 0))
    if role == "museum":
        if (p.get("rule"), day) in blocks:
            return
        rule = RULES.get(p.get("rule"))
        if p.get("unverified"):
            windows = [(600, 1050, 915)]
        elif rule:
            window = rule.window(date.fromisoformat(day))
            if not window:
                return
            windows = [window]
        else:
            windows = [(lo, r, r) for lo, r in p["venue"]["windows"].get(day) or ()]
        for lo, hi, last in windows:
            start = max(a, lo)
            duration = p.get("duration", 135)
            if start <= last and start + duration <= min(hi, 1170):
                return start, start + duration
        return
    if role in MEALS:
        lo, latest, duration = {
            "breakfast": (480, 600, 45),
            "meal": (720, 870, 75),
            "dinner": (1080, 1230, 60),
        }[role]
        for start in range(max(lo, earliest), latest + 1, 5):
            if (
                p["source"] == "pause"
                or (status := lunch(p, day, start, start + duration)) in ("hours", "kitchen")
                or (status == "unknown" and p.get("unverified"))
            ):
                return start, start + duration
        return
    z = a + p.get("duration", 40)
    latest = 1260 if p.get("not_before") == 1080 else 1170
    if walk_end is not None and evening_ok(p):
        latest = walk_end
    if z <= latest:
        return a, z


def layout(db, day, ids, blocks):
    end, limit = db["bounds"][day]
    target = db.get("preferred", {}).get(day)
    sections = db.get("sections", {}).get(day)
    if sections is not None:
        from .connections import Point, leg
    part = 0
    rules = db.get("rules", {})
    counts = Counter()
    meters = rides = ride_meters = 0
    last_ride = None
    previous = None
    route = []
    meals = set()
    breakfast_end = lunch_end = None
    for i in ids:
        p = db["points"][i]
        if rules and p["role"] in ("walk", "museum"):
            role = p["role"]
            counts[role] += 1
            counts["visits"] += 1
            if (
                not permits(p, rules)
                or counts[role] > rules.get(role, 999)
                or counts["visits"] > rules.get("visits", 999)
            ):
                return
        if p["role"] in MEALS:
            if p["role"] in meals:
                return
            meals.add(p["role"])
        while True:
            dt, delta = travel(db, previous, p)
            entry = leave = None
            ride_time = None
            if (
                db.get("transit")
                and previous
                and delta
                and p["role"] != "dinner"
                and (p["role"] not in MEALS or p["uid"] in db.get("required", ()))
            ):
                ride_time = mobility.ride(delta, meters, rides)
                if ride_time:
                    dt = ride_time
            if sections is not None:
                if part >= len(sections):
                    return
                lo, limit, origin, destination = sections[part]
                location = previous if p["source"] == "pause" else p
                point = (
                    Point(
                        location["uid"],
                        tuple(location["coordinates"]) if location["coordinates"] else None,
                    )
                    if location
                    else origin
                )
                if not previous and location:
                    entry = leg(origin, point)
                    dt = entry.minutes
                leave = leg(point, destination)
                end = max(end, lo)
            earliest = end + dt
            if p["role"] == "meal" and breakfast_end is not None:
                earliest = max(earliest, breakfast_end + 150)
            if p["role"] == "dinner" and lunch_end is not None:
                earliest = max(earliest, lunch_end + 150)
            flexible = target and p["uid"] not in db.get("required", ()) and p["role"] != "event"
            if flexible:
                earliest = max(earliest, target[0])
            slot = visit(p, day, earliest, blocks, walk_end=target[1] if flexible else None)
            if slot and flexible and slot[1] > target[1]:
                return
            if slot and slot[1] + (leave.minutes if leave else 0) <= limit:
                break
            if sections is None:
                return
            part += 1
            previous = None
        if ride_time:
            # Don't shuttle between two areas for one brief stop.
            if last_ride is not None and slot[0] - dt - last_ride < 60 and p["uid"] not in db.get("required", ()):
                return
            last_ride = slot[0]
            rides += 1
            ride_meters += delta
            meters += mobility.ACCESS
        else:
            meters += delta
        if meters > mobility.WALK_LIMIT:
            return
        start, end = slot
        if rules.get("morning") and p["role"] == "museum" and start >= 720:
            return
        if (
            p["role"] in MEALS
            and p["source"] != "pause"
            and delta > mobility.MIN_RIDE
            and p["uid"] not in db.get("required", ())
        ):
            return
        if p["role"] == "meal":
            lunch_end = end
        if p["role"] == "breakfast":
            if "meal" in meals:
                return
            breakfast_end = end
        stop = dict(
            p,
            kind=p["role"],
            start=start,
            end=end,
            travel_min=dt,
            leg_km=entry.km if entry else delta / 1000,
        )
        if ride_time:
            stop.update(
                leg_title="Городской транспорт · оценка",
                leg_mode="transit",
                leg_from=previous["uid"],
            )
        elif previous and previous["coordinates"] and p["coordinates"] and p["source"] != "pause":
            stop.update(leg_mode="walk", leg_title="Пешком", leg_from=previous["uid"])
        if sections is not None:
            if route and route[-1]["section"] == part:
                route[-1].pop("exit_min", None)
            stop.update(
                section=part,
                leg_title=entry.title if entry else stop.get("leg_title"),
                exit_min=leave.minutes,
                exit_title=leave.title,
                exit_km=leave.km,
            )
        route.append(stop)
        if p["source"] != "pause":
            previous = p
    # Start nearer the first visit, still respecting actual opening windows.
    if sections is None and len(route) > 1 and route[0]["role"] == "breakfast":
        breakfast, second = route[:2]
        latest_end = min(second["start"] - second["travel_min"], 600)
        for v in route[1:]:
            if v["role"] == "meal":
                latest_end = min(latest_end, v["start"] - 150)
        if latest_end > breakfast["end"]:
            later = visit(breakfast, day, latest_end - 45, blocks)
            if later and later[1] <= latest_end:
                breakfast.update(start=later[0], end=later[1])
    return dict(
        date=day,
        route=route,
        km=meters / 1000,
        rides=rides,
        transit_km=ride_meters / 1000,
        breaks=[],
    )


def rhythm(d):
    """Rank feasible days by consecutive meals and idle time after actual travel."""
    consecutive = idle = 0
    for a, b in zip(d["route"], d["route"][1:], strict=False):
        consecutive += int(a["role"] == "breakfast" and b["role"] == "meal")
        free = b["start"] - a["end"] - b["travel_min"]
        idle += max(0, free - 30)
    return consecutive, idle


def improve_morning(group, points, evaluate, required):
    # Move real visits, preserving the rest of the order. Fixed events and
    # time windows are revalidated by layout for every trial.
    def score(d):
        adjacent, idle = rhythm(d)
        lunch_last = int(d["route"][-1]["role"] == "meal")
        late = sum(max(0, p["start"] - 825) for p in d["route"] if p["role"] == "meal")
        missing, early, tail = d.get("gaps", (0, 0, 0))
        return (
            adjacent,
            missing + early // 45,
            lunch_last,
            idle // 45,
            d["km"] + (idle + tail + d.get("road", 0)) / 50 + late / 25,
        )

    best = group
    initial = evaluate(group)
    if not initial or not group or score(initial)[:4] == (0, 0, 0, 0):
        return group
    best_score = score(initial)
    for _ in range(2):
        current = best
        lunch = next((n for n, i in enumerate(current) if points[i]["role"] == "meal"), None)
        if lunch is None:
            break
        if lunch == len(current) - 1:
            for n in range(lunch):
                if points[current[n]]["role"] not in ("museum", "walk", "custom"):
                    continue
                trial = current[:n] + current[n + 1 :] + [current[n]]
                candidate = evaluate(trial)
                if candidate and score(candidate) < best_score:
                    best, best_score = trial, score(candidate)
        for n in range(lunch + 1, len(current)):
            if points[current[n]]["role"] not in ("museum", "walk", "custom"):
                continue
            for k in range(lunch + 1):
                if k == 0 and points[current[0]]["role"] == "breakfast":
                    continue
                trial = current[:k] + [current[n]] + current[k:n] + current[n + 1 :]
                candidate = evaluate(trial)
                if candidate and score(candidate) < best_score:
                    best, best_score = trial, score(candidate)
        if current is best or best_score[:4] == (0, 0, 0, 0):
            break
    if best_score[0]:
        # An isolated morning with no reachable visit is better left free.
        for role in ("breakfast", "meal"):
            trial = [i for i in best if points[i]["role"] != role or points[i]["uid"] in required]
            if len(trial) < len(best) and evaluate(trial):
                return trial
    return best


def proposals(db, b, form, *, picks=None, blocks=None):
    picks = picks or {}
    guided = form.get("guided", set())
    db["sections"] = form.get("sections", {})
    db["rules"] = limits(b)
    db["transit"] = mobility.allowed(b)
    pts = db["points"]
    days = dates(b)
    db["bounds"] = dict(zip(days, form.get("bounds", [(0, 1440)] * len(days)), strict=False))
    targets = preferred(b, form)
    db["preferred"] = dict(zip(days, targets, strict=False))
    pauses = {}
    next_id = max(map(int, pts), default=-1) + 1
    for j in range(len(days)):
        for role in MEALS:
            uid = f"pause-{role}-{j}"
            i = next((v for v, p in pts.items() if p["uid"] == uid), str(next_id))
            next_id += 1
            pauses[j, role] = i
            pts[i] = dict(
                uid=uid,
                id=i,
                role=role,
                source="pause",
                coordinates=None,
                title="Перерыв без выбора заведения",
            )
    required = {p["uid"] for p in form["required"]}
    db["required"] = required
    forced = [i for i, p in pts.items() if p["uid"] in required]
    if len(forced) != len(required):
        raise InvalidPlan("Не удалось найти выбранное место.")
    if any(not permits(pts[i], db["rules"]) for i in forced):
        raise InvalidPlan("Обязательное место противоречит ограничениям поездки. Проверьте выбор и пожелания.")
    for point in pts.values():
        floor = duration_floor(point)
        if floor:
            point["duration"] = max(floor, point.get("duration", 0))
    events = [[i for i in forced if pts[i].get("day") == j] for j in range(len(days))]
    for group in events:
        group.sort(key=lambda i: pts[i]["fixed"])
    prefs = set(form["interests"])
    if b.get("children"):
        prefs.add("С детьми")
    weight = {i: len(set(themes(p)) & prefs) + p.get("match", 0) for i, p in pts.items()}
    rng = Random(17)

    # Large selections produce many candidate orders, each with a full day of stops.
    @lru_cache(maxsize=4096)
    def cached_layout(j, ids):
        result = layout(db, days[j], ids, blocks or {})
        if result is not None:
            result["gaps"] = coverage_gaps(result["route"], targets[j])
            result["road"] = road_minutes(result["route"])
        return result

    def check(j, ids):
        return cached_layout(j, tuple(ids))

    opts, rows, seen = {}, [], set()
    budget = activity_budget(b)
    goals = visit_targets(b, form)
    relaxed = b.get("pace") == "relaxed"
    for attempt in range(max(2, min(16, 64 // len(days)))):
        plan = [list(g) for g in events]
        if any(check(j, g) is None for j, g in enumerate(plan)):
            raise InvalidPlan(
                "Между событиями не хватает времени на дорогу или превышен лимит в 3,5 км пешком за день."
            )
        chosen = set(forced)
        used_names = {norm(pts[i]["title"]) for i in chosen}

        def offer(i, limit=None, *, append_only=False, max_extra=None, extend=False, plan=plan, attempt=attempt):
            p = pts[i]
            trials = []
            for j, g in enumerate(plan):
                if limit is not None and j != limit:
                    continue
                prior = check(j, g)
                for n in [len(g)] if append_only else range(len(g) + 1):
                    order = g[:n] + [i] + g[n:]
                    d = check(j, order)
                    if d is None:
                        continue
                    extra = d["km"] - prior["km"]
                    detour = d["road"] - prior["road"]
                    stop = d["route"][n]
                    duration = stop["end"] - stop["start"]
                    missing, early, tail = d["gaps"]
                    pick = picks.get(i)
                    if i not in forced:
                        if p["role"] in MEALS:
                            # A meal must not displace a usable morning or require
                            # a ride from the restaurant to reach the first visit.
                            if early > prior["gaps"][1] or d["rides"] > prior["rides"]:
                                continue
                            if detour > 35:
                                continue
                        elif (
                            (not pick or pick["priority"] < 12)
                            and last_activity(prior["route"])
                            and detour > max(30, duration)
                        ):
                            continue
                    adjacent, idle = rhythm(d)
                    if p["role"] in ACTIVITIES and i not in forced and activity_minutes(d["route"]) > budget:
                        continue
                    if max_extra is not None and extra > max_extra:
                        continue
                    if extend:
                        if detour > max(15, duration * 0.6):
                            continue
                        if d["rides"] > prior["rides"] and (not pick or d["rides"] >= 2):
                            continue
                        # A reserve must improve the actual distribution of visits.
                        old_missing, old_early, old_tail = prior["gaps"]
                        if missing > old_missing or early > old_early:
                            continue
                        if (
                            missing == old_missing
                            and early == old_early
                            and idle + tail >= rhythm(prior)[1] + old_tail
                            and (i not in picks or visit_minutes(prior["route"]) >= goals[j][0])
                        ):
                            continue
                        if d["route"][n]["start"] >= 1080 and not evening_ok(p):
                            continue
                    if (
                        p["role"] == "dinner"
                        and i not in forced
                        and (
                            not n
                            or d["route"][n]["start"] - d["route"][n - 1]["end"] - d["route"][n]["travel_min"] > 90
                        )
                    ):
                        continue
                    ride_cost = (d["rides"] - prior["rides"]) * 2 + (d["transit_km"] - prior["transit_km"]) * 0.3
                    score = (
                        extra
                        + ride_cost
                        + len(g) * 0.6
                        + adjacent * 15
                        + idle / 38
                        + detour / 15
                        + max(0, detour) / duration * 2
                        + (missing - prior["gaps"][0]) * 4
                        + (early - prior["gaps"][1]) / 15
                    )
                    if p["role"] == "dinner" and n + 1 < len(order) and d["route"][n + 1]["role"] == "walk":
                        score -= 1.5
                    if extend:
                        score += tail / 60 - duration / 60
                    if pick:
                        score += 12 * (j != pick["day"])
                        when = d["route"][n]["start"]
                        if pick.get("slot") == "morning" and when >= 720:
                            score += 4
                    for v in d["route"]:
                        if v["role"] == "meal":
                            score += max(0, v["start"] - 810) * 0.012
                    if p["role"] == "museum" and n and g and pts[g[n - 1]]["role"] != "event":
                        score += 0.5
                    trials.append((score + (rng.random() * 0.35 if attempt else 0), j, order))
            return min(trials, default=None)

        def accept(i, trial, plan=plan, chosen=chosen, used_names=used_names):
            _, j, order = trial
            plan[j] = order
            chosen.add(i)
            used_names.add(norm(pts[i]["title"]))
            return True

        def insert(i, *args, **kwargs):
            trial = offer(i, *args, **kwargs)
            return trial is not None and accept(i, trial)

        ordered = [i for i in forced if pts[i]["role"] != "event"]
        if attempt:
            rng.shuffle(ordered)
        else:
            ordered.sort(key=lambda i: pts[i]["role"] not in ("museum", "meal"))
        if not all(insert(i) for i in ordered):
            continue

        def fill(
            j,
            role,
            *,
            append_only=False,
            max_extra=None,
            extend=False,
            plan=plan,
            chosen=chosen,
            attempt=attempt,
            used_names=used_names,
        ):
            g = plan[j]
            pool = [
                i
                for i, p in pts.items()
                if p["role"] == role
                and p["source"] != "pause"
                and i not in chosen
                and p.get("coordinates")
                and i in db["ix"]
                and (extend or i not in picks or picks[i]["day"] == j)
                and (
                    not extend
                    or j not in guided
                    or i in picks
                    or weight[i] > 0
                    or (
                        not relaxed
                        and any(tag in themes(p) for tag in ("История", "Архитектура", "Природа", "Фотография"))
                    )
                )
            ]

            def rank(i):
                existing = [q for q in g if pts[q]["coordinates"]]
                near = min([travel(db, pts[q], pts[i])[1] for q in existing], default=0)
                return (
                    lunch_penalty(pts[i])
                    - (2 if picks.get(i, {}).get("day") == j else 0)
                    + near / 900
                    - weight[i] * 1.3
                    + (0 if pts[i].get("rule") or pts[i]["source"] == "remanso" else 0.35)
                    + rng.random() * (1.4 if attempt else 0.18)
                )

            for i in sorted(pool, key=rank):
                if norm(pts[i]["title"]) in used_names:
                    continue
                if insert(i, j, append_only=append_only, max_extra=max_extra, extend=extend):
                    return True
            return False

        def use_reserve(j, allowance, chosen=chosen, used_names=used_names):
            # Compare actual insertions, including both access and onward travel.
            # The day preference in offer also applies to shared alternatives.
            offers = []
            for i, pick in picks.items():
                p = pts[i]
                if (
                    i in chosen
                    or pick["priority"] != 1
                    or p["role"] not in ACTIVITIES
                    or not p.get("coordinates")
                    or i not in db["ix"]
                    or norm(p["title"]) in used_names
                ):
                    continue
                trial = offer(i, j, max_extra=allowance, extend=True)
                if trial:
                    offers.append((trial[0], i, trial))
            if not offers:
                return False
            _, i, trial = min(offers)
            return accept(i, trial)

        def arrange_meals(j, attempt=attempt, plan=plan):
            for role in ("meal", "breakfast"):
                # Compare schedules that reserve breakfast first with variants
                # that give the available morning to visits and backups first.
                if role == "breakfast" and picks and attempt % 2:
                    continue
                if any(pts[x]["role"] == role for x in plan[j]):
                    continue
                if not fill(j, role):
                    insert(pauses[j, role], j)
            plan[j] = improve_morning(plan[j], pts, lambda ids: check(j, ids), required)
            # Avoid a stand-alone breakfast hours before the first activity.
            g = plan[j]
            stops = check(j, g)["route"]
            if (
                len(stops) >= 2
                and stops[0]["source"] == "pause"
                and stops[0]["role"] == "breakfast"
                and stops[1]["start"] - stops[0]["end"] > 90
            ):
                plan[j] = g[1:]

        # Resolve the whole trip together. A filler must not steal another day's
        # headline. Earlier insertions always see every fixed appointment.
        order = rng.sample(range(len(days)), len(days))
        for i, pick in sorted(picks.items(), key=lambda pair: -pair[1]["priority"]):
            j = pick["day"]
            p = pts[i]
            if i in chosen or norm(p["title"]) in used_names:
                continue
            if not p.get("coordinates") or i not in db["ix"]:
                continue
            # First secure all primary visits. Place optional meals only
            # after that, and keep backups available for real gaps.
            if p["role"] in MEALS or (pick["priority"] == 1 and p["role"] in ACTIVITIES):
                continue
            insert(i, j)

        # Reserve one attraction per day before spending scarce inventory on extras.
        if len(days) > 6:
            for j in order:
                if any(pts[i]["role"] in ("walk", "museum", "custom") for i in plan[j]):
                    continue
                first = "museum" if ("Музеи" in prefs and j % 2 == 0) else "walk"
                if not fill(j, first):
                    fill(j, "walk" if first == "museum" else "museum")
        for j in order:

            def count(role, plan=plan, j=j):
                return sum(pts[i]["role"] == role for i in plan[j])

            if j in guided and any(count(r) for r in ("museum", "walk", "custom", "event")):
                arrange_meals(j)
                continue

            museum = not count("museum") and ("Музеи" in prefs or not prefs or j == attempt % len(days))
            if picks and any(pts[i]["role"] in ("walk", "museum") for i in plan[j]):
                museum = False
            if museum:
                fill(j, "museum")
            if not count("walk") and not count("museum") and not count("custom"):
                fill(j, "walk")
            arrange_meals(j)
            if museum and not count("museum"):
                fill(j, "museum")
            if not picks and not count("walk"):
                fill(j, "walk")
            plan[j] = improve_morning(plan[j], pts, lambda ids, j=j: check(j, ids), required)

        # Give every day first choice of its guide's suggestions before spending
        # the remaining inventory. Never extend a day with food alone.
        for j in order:
            goal = targets[j][1]
            current = check(j, plan[j])
            if not last_activity(current["route"]):
                continue
            # Each successful insert consumes one unique point. Preserve quiet days.
            proposed = sum(
                pick["day"] == j and pick["priority"] > 1 and pts[i]["role"] in ACTIVITIES for i, pick in picks.items()
            )
            quiet = relaxed and j in guided and proposed <= 1
            if not quiet:
                while True:
                    current = check(j, plan[j])
                    route = current["route"]
                    missing, early, tail = current["gaps"]
                    if activity_minutes(route) >= budget or (
                        not missing
                        and not early
                        and not tail
                        and rhythm(current)[1] <= 60
                        and visit_minutes(route) >= goals[j][0]
                    ):
                        break
                    # Once primary stops are assigned, unused alternatives from any
                    # day can fill a hole. The full path still has to fit 3.5 km.
                    allowance = 2.8 if len([p for p in route if p["role"] in ACTIVITIES]) < 2 else 1.6
                    if use_reserve(j, allowance):
                        continue
                    if fill(j, "walk", max_extra=allowance, extend=True):
                        continue
                    if (
                        "Музеи" in prefs
                        and not any(p["role"] == "museum" for p in route)
                        and fill(j, "museum", max_extra=1.2, extend=True)
                    ):
                        continue
                    break

            if picks and attempt % 2 and not any(pts[i]["role"] == "breakfast" for i in plan[j]):
                if not fill(j, "breakfast"):
                    insert(pauses[j, "breakfast"], j)

            if goal >= 1140 and not db["rules"].get("no_dinner"):
                # Match the venue after choosing the final sequence.
                if not any(pts[i]["role"] == "dinner" for i in plan[j]):
                    insert(pauses[j, "dinner"], j)
                # Prefer a short, nearby activity after dinner when the last
                # real stop is still more than two hours from the day target.
                route = check(j, plan[j])["route"]
                if (
                    route[-1]["role"] == "dinner"
                    and goal - last_activity(route) > 120
                    and goal - route[-1]["end"] >= 40
                    and not relaxed
                ):
                    fill(j, "walk", append_only=True, max_extra=0.9, extend=True)
        signature = tuple(tuple(g) for g in plan)
        if signature in seen:
            continue
        seen.add(signature)
        codes = []
        cost = 0
        for j, g in enumerate(plan):
            d = check(j, g)
            code = "d" + str(len(opts))
            opts[code] = [g, round(d["km"], 2)]
            adjacent, idle = rhythm(d)
            cost -= sum(picks[i]["priority"] * 3 for i in g if i in picks and picks[i]["day"] == j)
            cost += adjacent * 15 + idle / 35 + 2 * d["rides"] + d["road"] / 15
            cost += d["km"] - sum(weight[i] for i in g) * 0.8 + max(0, 4 - len(g)) * 1.3
            cost += sum(1.8 for i in g if pts[i]["source"] == "pause")
            for role in ("meal", "breakfast"):
                if not any(pts[i]["role"] == role for i in g):
                    cost += 6
            codes.append(code)
        rows.append((cost, tuple(codes)))
    if not rows:
        if db["rules"].get("morning") and any(pts[i]["role"] == "museum" for i in forced):
            raise InvalidPlan(
                "Не удалось разместить обязательные места с посещением музеев до полудня. "
                "Измените даты или ограничение."
            )
        raise InvalidPlan(
            "Не удалось вместить все места с учётом расписаний и дороги. Уберите часть мест или добавьте дни."
        )

    # Without guide nominations, preserve the fallback's meal coverage.
    def coverage(row):
        return sum(len({pts[i]["role"] for i in opts[c][0]} & set(MEALS)) for c in row[1])

    def quality(row):
        schedules = [check(j, opts[c][0]) for j, c in enumerate(row[1])]
        days_quality = [rhythm(d) for d in schedules]
        retained = sum(
            picks[i]["priority"]
            for j, c in enumerate(row[1])
            for i in opts[c][0]
            if i in picks and picks[i]["day"] == j and pts[i]["role"] in ACTIVITIES and picks[i]["priority"] > 1
        )
        balance = 0
        for j, (d, (_, idle)) in enumerate(zip(schedules, days_quality, strict=False)):
            missing, early, tail = d["gaps"]
            balance += 90 * missing + early + tail + idle + d["road"]
            minutes = visit_minutes(d["route"])
            if picks:
                low, high = goals[j]
                balance += max(0, low - minutes) * 2 - min(minutes, high)
                meal = next((p for p in d["route"] if p["role"] == "meal"), None)
                if not meal:
                    balance += 90
                elif meal["source"] == "pause":
                    balance += 45
            else:
                balance -= minutes
        anchors = sum(
            1
            for j, c in enumerate(row[1])
            for i in opts[c][0]
            if i in picks and picks[i]["day"] == j and picks[i]["priority"] >= 12
        )
        return (
            sum(a for a, _ in days_quality),
            -anchors,
            # With no nominations, favor the complete meal plan before
            # distributing interchangeable walks among the available days.
            -coverage(row) if not picks else 0,
            balance - 5 * retained,
            -coverage(row),
            sum(
                1
                for j, c in enumerate(row[1])
                if opts[c][0] and pts[opts[c][0][-1]]["role"] == "meal" and db["bounds"][days[j]][1] >= 990
            ),
        )

    best = min(map(quality, rows))
    return opts, [r for r in sorted(rows) if quality(r) == best][:8]


def evening_walk(db, days, blocks, pins):
    """Retain an explicitly requested evening even when its nominated stop was cut."""
    if not db.get("rules", {}).get("evening_walk"):
        return
    if any(p["role"] == "walk" and p["start"] >= 1080 for d in days for p in d["route"]):
        return
    trials = []
    for d in days:
        if not d["route"]:
            continue
        p = d["route"][-1]
        if not evening_ok(p) or p["uid"] in pins:
            continue
        # Only move the final walk, never a fixed event or a timed indoor visit.
        i = p["id"]
        points = dict(db["points"])
        points[i] = dict(points[i], not_before=1080)
        candidate = layout(dict(db, points=points), d["date"], [q["id"] for q in d["route"]], blocks)
        if candidate:
            trials.append((rhythm(candidate)[1] - rhythm(d)[1], i))
    if trials:
        _, i = min(trials)
        db["points"][i] = dict(db["points"][i], not_before=1080)
        return True


def match_meals(db, b, opts, codes, blocks, picks):
    """Give priority to existing visits, never removing pins or reservations."""
    shortened = set()
    for role in ("meal", "dinner"):
        _match_break(db, b, opts, codes, blocks, picks, role, shortened)


def _meal_variants(db, base, picks, *, allow_trade):
    """Only trade one short optional walk per day after trying the complete day."""
    yield 0, base
    if not allow_trade:
        return
    pts = db["points"]
    if sum(pts[i]["role"] in ACTIVITIES for i in base) < 4:
        return
    optional = []
    for pos, i in enumerate(base):
        p = pts[i]
        if (
            p["role"] != "walk"
            or p["source"] == "personal"
            or p["uid"] in db.get("required", ())
            or p.get("not_before")
        ):
            continue
        priority = picks.get(i, {}).get("priority", 0)
        duration = p.get("duration", 40)
        if priority < 12 and duration <= 45:
            optional.append((duration + 5 * priority, pos))
    for loss, pos in sorted(optional)[:4]:
        yield loss, base[:pos] + base[pos + 1 :]


def _match_break(db, b, opts, codes, blocks, picks, role, shortened):
    pts = db["points"]
    used = {i for c in codes for i in opts[c][0]}
    names = {norm(pts[i]["title"]) for i in used}
    venues = [
        (i, p)
        for i, p in pts.items()
        if i not in used
        and p["role"] in ("meal", "dinner")
        and (role == "dinner" or p["role"] == "meal" or p.get("dinner_only"))
        and p["source"] not in ("pause", "personal")
        and p.get("coordinates")
        and i in db["ix"]
        and lunch_penalty(p) < 5
    ]
    for j, (day, c) in enumerate(zip(dates(b), codes, strict=False)):
        order = opts[c][0]
        at = next(
            (n for n, i in enumerate(order) if pts[i]["role"] == role and pts[i]["source"] == "pause"),
            None,
        )
        if at is None:
            continue
        before = layout(db, day, order, blocks)
        base = order[:at] + order[at + 1 :]
        offers = []
        for loss, variant in _meal_variants(db, base, picks, allow_trade=j not in shortened):
            if offers and loss > min(offers)[0][0]:
                break
            for i, p in venues:
                if norm(p["title"]) in names:
                    continue
                points = dict(pts)
                points[i] = dict(p, role=role)
                candidate_db = dict(db, points=points)
                guide_pick = picks.get(i, {})
                recommended = guide_pick.get("day") == j and (
                    (guide_pick.get("slot") == "evening") == (role == "dinner")
                )
                # Hotel anchors can split the midday window. Try lunch on either side.
                first = 0 if role == "meal" else max(1, at - 2)
                positions = range(first, len(variant) + 1)
                for pos in positions:
                    trial = variant[:pos] + [i] + variant[pos:]
                    d = layout(candidate_db, day, trial, blocks)
                    if (
                        not d
                        or d["rides"] > before["rides"]
                        or road_minutes(d["route"]) > road_minutes(before["route"]) + 35
                        or rhythm(d)[1] > rhythm(before)[1] + 45
                    ):
                        continue
                    stop = d["route"][pos]
                    if stop["leg_km"] is None or stop["leg_km"] > 1.5:
                        continue
                    if stop.get("leg_from"):
                        if stop["start"] - stop["travel_min"] - d["route"][pos - 1]["end"] > 90:
                            continue
                    elif role == "dinner" or not stop.get("leg_km"):
                        # Only a measured approach from a booking can replace a walking leg.
                        continue
                    score = (
                        loss,
                        bool(p.get("unverified")),
                        lunch_penalty(p)
                        + stop["leg_km"]
                        + (d["km"] - before["km"]) * 0.6
                        - 0.5 * recommended
                        + rhythm(d)[1] / 100
                        + 0.25 * abs(at - pos),
                    )
                    offers.append((score, i, trial, d["km"]))
        if offers:
            _, i, trial, km = min(offers)
            if len(trial) < len(order):
                shortened.add(j)
            pts[i] = dict(pts[i], role=role)
            names.add(norm(pts[i]["title"]))
            opts[c] = [trial, round(km, 2)]


def assemble(db, b, opts, codes, blocks, tips):
    result = []
    for day, c in zip(dates(b), codes, strict=False):
        d = layout(db, day, opts[c][0], blocks)
        if d is None:
            raise PinConflict("Расписание изменилось")
        for p in d["route"]:
            if p["role"] == "museum":
                p["opens_min"] = visit(p, day, 0, blocks)[0]
            if p["source"] == "pause":
                p.update(
                    why="Время для еды оставлено рядом с маршрутом. Подходящего заведения с "
                    "известными часами работы не нашлось.",
                    tip_source="logistics",
                )
            elif p.get("unverified"):
                tip = safe_tip(p, tips.get(p["id"], "")) if p["role"] == "museum" else ""
                warning = "Время ориентировочное. Проверьте часы работы перед посещением."
                p.update(
                    why=f"{tip} {warning}" if tip else warning,
                    tip_source="model" if tip else "logistics",
                )
            elif p["role"] == "breakfast":
                p.update(
                    why="Часы работы подходят по данным OpenStreetMap. Уточните утреннее меню и праздничный график.",
                    tip_source="logistics",
                )
            elif p["source"] == "personal":
                p["why"] = (
                    "Время задано вами." if p["role"] == "event" else "Ваше место. Уточните часы работы перед визитом."
                )
                if not p["coordinates"]:
                    p["why"] += " На каждый переход оставлено 30 минут. Расстояние не учтено."
                p["tip_source"] = "logistics"
            else:
                tip = safe_tip(p, tips.get(p["id"], ""))
                p.update(
                    why=tip or practical_info(p),
                    tip_source="model" if tip else "logistics",
                )

        describe(d["route"], day)
        result.append(d)
    return result


def correct(db, b, opts, codes, blocks, tips, issues, pins, decisions):
    pts = db["points"]
    edits, warnings = [], []
    chosen = list(codes)
    replaced = False
    for item in issues:
        if not isinstance(item, dict):
            continue
        i = str(item.get("id"))
        j = next((n for n, c in enumerate(chosen) if i in opts[c][0]), None)
        if j is None or pts[i]["source"] in ("personal", "pause"):
            continue
        p = pts[i]
        reason = str(item.get("why", ""))[:220]
        action = item.get("action")
        if action == "rewrite":
            tip = safe_tip(p, str(item.get("text", "")))
            if tip:
                tips[i] = tip
                edits.append(dict(action=action, id=i, why=reason))
            continue
        if action not in ("replace", "move"):
            warnings.append(reason)
            continue
        denial = "Нет совместимой замены с более коротким переходом."
        if p["uid"] in pins:
            denial = "Вы сохранили место в плане."
        elif replaced:
            denial = "Лимит в одну замену уже использован."
        elif action == "replace" and reason:
            day = dates(b)[j]
            old = opts[chosen[j]][0]
            present = set(x for c in chosen for x in opts[c][0])
            offers = []
            for v, q in pts.items():
                if v in present or q["role"] != p["role"] or q["source"] == "pause":
                    continue
                if any(norm(pts[x]["title"]) == norm(q["title"]) for x in present):
                    continue
                if lunch_penalty(q) > lunch_penalty(p):
                    continue
                ids = [v if x == i else x for x in old]
                d = layout(db, day, ids, blocks)
                if d and rhythm(d) <= rhythm(layout(db, day, old, blocks) or {"route": []}):
                    offers.append((d["km"], v, ids))
            if offers:
                km, v, ids = min(offers)
                gain = round(1000 * (opts[chosen[j]][1] - km))
                if gain >= 50:
                    chosen[j] = "revision"
                    opts["revision"] = [ids, km]
                    replaced = True
                    edits.append(dict(action="replace", id=i, why=reason))
                    decisions.append(
                        dict(
                            kind="replace",
                            title=p["title"],
                            replacement=pts[v]["title"],
                            reason="Оценка критика — " + reason,
                            fact=f"Путь короче на {gain} м.",
                        )
                    )
                    continue
        decisions.append(dict(kind="kept", title=p["title"], reason=denial))
    days = assemble(db, b, opts, chosen, blocks, tips)
    if evening_walk(db, days, blocks, pins):
        days = assemble(db, b, opts, chosen, blocks, tips)
    if not pins <= {p["uid"] for d in days for p in d["route"]}:
        raise PinConflict("Не сохранились выбранные места")
    return days, edits, warnings, chosen
