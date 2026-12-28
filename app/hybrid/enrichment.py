"""One shared request for feasible additions to the initial day schedules."""

from . import guide, personal
from .day_window import (
    activity_budget,
    activity_minutes,
    coverage_gaps,
    evening_ok,
    road_minutes,
    visit_minutes,
)
from .museum_hours import norm


def clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def insertion(db, b, day, i, blocks):
    """Insert only. Never remove or shorten an existing visit for extra minutes."""
    route = day["route"]
    ids = [p["id"] for p in route]
    target = db["preferred"][day["date"]]
    prev = coverage_gaps(route, target)
    idle = personal.rhythm(day)[1]
    road = road_minutes(route)
    offers = []
    for n in range(len(ids) + 1):
        order = ids[:n] + [i] + ids[n:]
        trial = personal.layout(db, day["date"], order, blocks)
        if trial is None:
            continue
        stops = trial["route"]
        stop = stops[n]
        extra = road_minutes(stops) - road
        duration = stop["end"] - stop["start"]
        if (
            activity_minutes(stops) > activity_budget(b)
            or extra > max(15, duration * 0.6)
            or (stop["start"] >= 1080 and not evening_ok(stop))
            or (trial["rides"] > day["rides"] and trial["rides"] >= 2)
        ):
            continue
        missing, early, tail = coverage_gaps(stops, target)
        adjacent, wait = personal.rhythm(trial)
        if adjacent or missing > prev[0] or early > prev[1] or wait > idle + 15:
            continue
        # Avoid pushing existing stops into a later part of the day just to pad it.
        existing = stops[:n] + stops[n + 1 :]
        if any(q["start"] - p["start"] > 30 for p, q in zip(route, existing, strict=False)):
            continue
        score = 90 * missing + early + tail + wait + extra - duration
        offers.append((score, n, extra, trial))
    return min(offers) if offers else None


def opportunities(db, b, days, picks, remaining=None):
    """Only spend a request when there are real choices after local scheduling."""
    used = {norm(p["title"]) for d in days for p in d["route"]}
    available = [
        (i, p) for i, p in db["points"].items()
        if p["role"] in ("walk", "museum")
        and p["source"] not in ("personal", "pause")
        and p.get("coordinates") and i in db["ix"]
        and norm(p["title"]) not in used
        and personal.permits(p, db["rules"])
    ]
    result = {}
    for j, day in enumerate(days, 1):
        route = day["route"]
        shortfall = b["visit_minutes"][j - 1][0] - visit_minutes(route)
        if shortfall < 30 or activity_minutes(route) + 30 > activity_budget(b):
            continue
        if b.get("pace") == "relaxed" and sum(
            p["day"] == j - 1 and p["priority"] > 1
            and db["points"][i]["role"] in ("museum", "walk")
            for i, p in picks.items()
        ) <= 1:
            continue
        start, end = db["preferred"][day["date"]]
        free = []
        for stop in route:
            limit = min(end, stop["start"] - stop["travel_min"])
            if limit - start >= 40:
                free.append([clock(start), clock(limit)])
            start = max(start, stop["end"] + stop.get("exit_min", 0))
        if end - start >= 40:
            free.append([clock(start), clock(end)])
        if not free:
            continue
        candidates = []
        for i, p in available:
            if remaining and remaining() <= 4:
                return {}
            best = insertion(db, b, day, i, {})
            if best:
                score, n, extra, trial = best
                stop = trial["route"][n]
                candidates.append((score, [i, p["title"][:80], p["role"], clock(stop["start"]),
                                           stop["end"] - stop["start"], extra]))
        if candidates:
            result[j] = dict(
                day=j, missing_minutes=shortfall, gaps=free,
                route=[[personal.public_name(p)[:80], clock(p["start"]), clock(p["end"])]
                       for p in route],
                options=[v for _, v in sorted(candidates)[:8]],
            )
    return result


def apply(db, b, days, requested, answer, blocks, opts, chosen, tips):
    """Validate model IDs again against the post-review itinerary and live closures."""
    used = {norm(p["title"]) for d in days for p in d["route"]}
    added = []
    for j, row in guide.numbered(answer, requested):
        allowed = {v[0] for v in requested[j]["options"]}
        for i in guide.ids(row.get("ids"), allowed, 2):
            p = db["points"][i]
            if norm(p["title"]) in used:
                continue
            day = days[j - 1]
            if visit_minutes(day["route"]) >= b["visit_minutes"][j - 1][0]:
                break
            trial = insertion(db, b, day, i, blocks)
            if trial is None:
                continue
            _, n, extra, updated = trial
            if isinstance(row.get("tips"), dict):
                tips[i] = guide.text(row["tips"].get(i), 160)
            days[j - 1] = updated
            opts[chosen[j - 1]] = [[q["id"] for q in updated["route"]], updated["km"]]
            used.add(norm(p["title"]))
            stop = updated["route"][n]
            added.append(dict(day=j, id=i, minutes=stop["end"] - stop["start"], detour=extra))
    return added
