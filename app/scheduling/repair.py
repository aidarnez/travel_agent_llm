"""Conservative automatic repairs. A candidate must remove issues without introducing any."""

from collections import Counter
from dataclasses import asdict, replace
from time import monotonic

from app.catalog_data import location_names, places_in_location
from app.hybrid.preferences import limits
from app.route_template_data import city_keys, norm, valid_coords

from .optimizer import build_schedule
from .timeline import trip_clock


async def restore_points(session, trip, source):
    """Match the catalog identity, original city and title. Never geocode a guess."""
    missing = {v.id for v in source.visits if v.point is not None and not v.point.coordinates}
    targets = {
        r.id: r
        for r in trip.items
        if r.id in missing
        and r.data.get("attraction_id")
        and not r.data.get("without_point")
        and not r.data.get("custom_place")
    }
    if not targets or not trip.destination:
        return source, {}
    cities = [c for c in await location_names(session) if norm(c) in city_keys(trip.destination)]
    if len(cities) != 1:
        return source, {}
    catalog = {
        (str(c["id"]), norm(c["title"])): (float(c["lat"]), float(c["lon"]))
        for c in await places_in_location(session, cities[0])
        if valid_coords(c)
    }
    found = {
        i: catalog[key] for i, r in targets.items() if (key := (str(r.data["attraction_id"]), norm(r.title))) in catalog
    }
    visits = tuple(
        replace(v, point=replace(v.point, coordinates=found[v.id])) if v.id in found else v for v in source.visits
    )
    return replace(source, visits=visits), found


def issues(schedule, scope=None):
    result = Counter()
    for w in schedule.get("warnings", []):
        if scope and w["day"] not in scope:
            continue
        result[w["day"], w["code"], tuple(w.get("visit_ids") or ())] += 1
    for d in schedule.get("days", []):
        if not scope or d["day"] in scope:
            result.update(("missing", i) for i in d.get("unscheduled", []))
    return result


def summary(result):
    return dict(
        warnings=[asdict(w) for w in result.warnings],
        days=[
            dict(day=d.number, unscheduled=d.unscheduled, events=[dict(id=e.id, visit_id=e.visit_id) for e in d.events])
            for d in result.days
        ],
    )


def persisted_issues(schedule, source):
    counts = issues(schedule)
    events = {e["id"] for day in schedule.get("days", []) for e in day.get("events", [])}
    counts.update(("block", b.key) for b in source.blocks if b.key not in events)
    meals = {v.id: v.meal for v in source.visits if v.agent_meal and v.meal}
    for day in schedule.get("days", []):
        daily = Counter(meals[e["visit_id"]] for e in day.get("events", []) if e.get("visit_id") in meals)
        for name, n in daily.items():
            if n > 1:
                counts[day["day"], "meal", name] += n - 1
    return counts


def repair(source, result, brief, only_day=None):
    from app.route_edit_data import EditError

    from .edits import check_preferences

    scope = {only_day} if isinstance(only_day, int) else only_day
    current = issues(summary(result), scope)
    if not current:
        return result
    pending = {v.id for v in source.visits if v.pending_placement}
    affected = {
        d.number
        for d in result.days
        if (not scope or d.number in scope) and (set(d.unscheduled) - pending or any(w.hard for w in d.warnings))
    }
    if not affected or any(d > source.days for d in affected):
        return result
    rules = limits(brief)
    original = {v.id: v for v in source.visits}

    def row(v, day):
        return dict(
            id=v.id,
            title=v.title,
            day=day,
            kind="place",
            data=dict(meal=v.meal, hybrid_role="museum" if v.agent_museum else None),
        )

    baseline = dict(items=[row(v, v.day) for v in source.visits])

    # A fixed activity can be stranded behind a flexible stop. Try chronological
    # order first, then the existing geographic optimizer within the allowed scope.
    def proposals():
        budget = 24
        deadline = monotonic() + 0.35
        for day in result.days:
            if day.number not in affected:
                continue
            visits = [original[v.id] for v in day.visits]
            for v in visits:
                if v.id not in day.unscheduled or v.pending_placement or budget <= 0 or monotonic() >= deadline:
                    continue
                # Try both sides of a fixed event without changing other visits' relative order.
                rest = [r for r in visits if r.id != v.id]
                for idx in range(len(visits)):
                    if idx == visits.index(v) or budget <= 0 or monotonic() >= deadline:
                        continue
                    order = [*rest[:idx], v, *rest[idx:]]
                    positions = {u.id: j for j, u in enumerate(order)}
                    candidate = tuple(
                        replace(u, position=positions[u.id]) if u.id in positions else u for u in source.visits
                    )
                    budget -= 1
                    yield build_schedule(replace(source, visits=candidate))
        protected = replace(
            source,
            visits=tuple(
                replace(v, locked_day=True) if v.manual or v.selected or v.fixed_date else v for v in source.visits
            ),
        )
        for number in sorted(affected)[:3]:
            yield build_schedule(protected, mode="optimize_day", day=number)
        if not scope:
            yield build_schedule(protected, mode="optimize_trip")

    def protected_order(d):
        return [
            v.id
            for v in d.visits
            if original[v.id].manual
            or original[v.id].locked_day
            or original[v.id].locked_time is not None
            or original[v.id].selected
        ]

    best = result
    for candidate in proposals():
        score = issues(summary(candidate), scope)
        if not score < current:
            continue
        # No implicit unlock, reservation move or removal of a saved point.
        rows = {v.id: row(v, d.number) for d in candidate.days for v in d.visits}
        if set(rows) != set(original):
            continue
        if any(
            protected_order(d) != protected_order(prev) for prev, d in zip(result.days, candidate.days, strict=False)
        ):
            continue
        try:
            check_preferences(baseline, rows, affected | {r["day"] for r in rows.values()}, rules)
        except EditError:
            continue
        if rules.get("morning") and any(
            original[e.visit_id].agent_museum and trip_clock(source, d.number).local_minute(e.start) >= 720
            for d in candidate.days
            for e in d.events
            if e.visit_id in original
        ):
            continue
        for d in candidate.days:
            d.visits = tuple(original[v.id] for v in d.visits)
        best, current = candidate, score
        if not current:
            break
    return best
