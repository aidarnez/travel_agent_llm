"""Preferred local hours are subordinate to booked travel and fixed appointments."""

from .calendar_route import dates
from .preferences import duration_floor

HOURS = {"relaxed": (600, 1200), "moderate": (540, 1260), "active": (480, 1320)}
ACTIVITIES = ("walk", "museum", "custom")
MEALS = ("breakfast", "meal", "dinner")


def preferred(brief, form):
    start, end = HOURS.get(brief.get("pace"), HOURS["moderate"])
    result = []
    for day, (lo, hi) in zip(dates(brief), form.get("bounds", [(0, 1440)] * brief["days"]), strict=False):
        slots = form.get("sections", {}).get(day, [(lo, hi)])
        usable = [
            (max(start, lo, a), min(end, hi, b))
            for a, b, *_ in slots
            if max(start, lo, a) < min(end, hi, b)
        ]
        result.append((usable[0][0], usable[-1][1]) if usable else (lo, lo))
    return result


def evening_ok(p):
    # Avoid suggesting visits to daytime attractions as night walks.
    return p["role"] == "walk" and not duration_floor(p)


def reserve_dinners(points, picks, required):
    """Keep evening nominations out of lunch. Remaining venues stay available."""
    for i, p in points.items():
        if (
            p["role"] == "meal"
            and p["source"] != "pause"
            and p["uid"] not in required
            and picks.get(i, {}).get("slot") == "evening"
        ):
            p["role"] = "dinner"


def activity_minutes(route):
    # Count short stops as at least half an hour of attention when limiting fatigue.
    return sum(max(30, p["end"] - p["start"]) for p in route if p["role"] in ACTIVITIES)


def activity_budget(brief):
    minutes = {"relaxed": 300, "active": 510}.get(brief.get("pace"), 405)
    return minutes - 45 if brief.get("children") else minutes


def last_activity(route):
    return max((p["end"] for p in route if p["role"] in ACTIVITIES), default=0)


def coverage_gaps(route, target):
    """Score empty parts of the available day independently of meals and travel."""
    start, end = target
    visits = [p for p in route if p["role"] in ACTIVITIES]
    missing = 0
    for lo, hi in (
        (start, min(720, end)),
        (max(720, start), min(1080, end)),
        (max(1080, start), end),
    ):
        if hi - lo < 60:
            continue
        if not any(p["start"] < hi and p["end"] > lo for p in visits):
            missing += 1
    first = min((p["start"] for p in visits), default=end)
    # A breakfast or a transfer can take the first hour of a usable morning.
    early = max(0, min(720, first, end) - start - 60)
    tail = max(0, end - max(start, last_activity(route)) - 120)
    return missing, early, tail


def road_minutes(route):
    return sum(p["travel_min"] + p.get("exit_min", 0) for p in route)


VISIT_MINUTES = {"relaxed": (240, 300), "moderate": (300, 360), "active": (360, 480)}


def visit_targets(brief, form):
    """Scale soft goals to usable local hours, excluding booking gaps and appointments."""
    pace = brief.get("pace", "moderate")
    start, end = HOURS.get(pace, HOURS["moderate"])
    low, high = VISIT_MINUTES.get(pace, VISIT_MINUTES["moderate"])
    high = min(high, activity_budget(brief))
    targets = []
    for j, (day, (lo, hi)) in enumerate(zip(dates(brief), preferred(brief, form), strict=False)):
        slots = form.get("sections", {}).get(day, [(lo, hi)])
        free = 0
        for a, z, *_ in slots:
            a, z = max(lo, a), min(hi, z)
            free += max(0, z - a)
            for p in form.get("required", []):
                if p["role"] == "event" and p.get("day") == j:
                    t = p["fixed"]
                    free -= max(0, min(z, t + p["duration"]) - max(a, t))
        scale = max(0, min(1, free / (end - start)))
        targets.append([5 * round(m * scale / 5) for m in (low, high)])
    return targets


def visit_minutes(route):
    return sum(p["end"] - p["start"] for p in route if p["role"] in ACTIVITIES)
