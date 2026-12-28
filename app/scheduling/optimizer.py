from collections import Counter
from dataclasses import replace
from time import monotonic

from .config import MEALS, pace_for
from .logistics import windows
from .scheduler import schedule_day
from .schemas import Day, Metrics, ScheduleResult, Warning
from .travel_time import DistanceMatrix


def metrics(days):
    count = sum(len(day.unscheduled) for day in days)
    return Metrics(
        sum(day.travel_minutes for day in days),
        None if any(day.distance_km is None for day in days) else round(sum(day.distance_km for day in days), 2),
        sum(len(day.visits) for day in days) - count,
        count,
        sum(bool(day.overload) for day in days),
    )


def positions(order):
    return {visit.id: (day, index) for day, visits in enumerate(order) for index, visit in enumerate(visits)}


def hard_constraints(days):
    return Counter((w.code, w.day, w.visit_ids) for day in days for w in day.warnings if w.hard)


def meal_cost(day):
    # Check actual visits, ignoring generated transfers, rest and hotel logistics.
    visits = {v.id: v for v in day.visits}
    previous = None
    penalty = 0
    for event in day.events:
        if event.visit_id not in visits:
            continue
        visit = visits[event.visit_id]
        meal = visit.meal if visit.agent_meal else None
        if meal == "lunch":
            penalty += 10 if previous == "breakfast" else 0
            penalty += 3 if event.start > 870 else 0
        if meal == "breakfast" and event.start > 630:
            penalty += 3
        previous = meal
    return penalty + int(previous == "lunch" and day.available >= 480)


def score(days, origin, order):
    loads = [day.used / day.available for day in days if day.available]
    selected = {v.id for day in days for v in day.visits if v.selected}
    # Keep explicit choices schedulable. Favour daytime for highlights and avoid
    # splitting nearby visits across days to save only a few minutes on transit.
    missed = sum(i in selected for d in days for i in d.unscheduled)
    late = sum(max(0, e.end - 17 * 60) for d in days for e in d.events if e.visit_id in selected)
    travel = sum(day.travel_minutes for day in days)
    if selected:
        travel += round(2 * sum(day.distance_km or 0 for day in days))
        travel += 25 * sum(origin[v.id][0] != i for i, visits in enumerate(order) for v in visits)
        travel += 45 * sum(max(0, len(visits) - 4) for visits in order)
        if loads:
            travel += round(120 * (max(loads) - min(loads)))
    return (
        sum(hard_constraints(days).values()),
        missed,
        sum(len(day.unscheduled) for day in days),
        sum(meal_cost(day) for day in days),
        sum(day.overload for day in days),
        travel + late,
        round(max(loads) - min(loads), 6) if loads else 0,
        sum(origin[i] != value for i, value in positions(order).items()),
    )


def movable(visit):
    return (
        not visit.agent_meal
        and not visit.pending_placement
        and visit.locked_time is None
        and visit.point.coordinates is not None
    )


def accepts_external(visits):
    # Missing coordinates delimit parts of the original route.
    return all(v.point.coordinates is not None for v in visits)


def candidates(order, selected, redistribute, matrix, bounds):
    for i in selected:
        visits = order[i]
        # Old routes can have lunch immediately after breakfast. Try a visit
        # from the afternoon without moving either meal to another day.
        for lunch, v in enumerate(visits):
            if not v.agent_meal or v.meal != "lunch" or v.locked_time is not None:
                continue
            for n in range(lunch):
                if movable(visits[n]):
                    yield {i: (*visits[:n], *visits[n + 1 : lunch + 1], visits[n], *visits[lunch + 1 :])}
            for n in range(lunch + 1, len(visits)):
                if movable(visits[n]):
                    yield {i: (*visits[:lunch], visits[n], *visits[lunch:n], *visits[n + 1 :])}
        for left in range(len(visits)):
            if not movable(visits[left]):
                continue
            for right in range(left + 1, len(visits)):
                if not movable(visits[right]):
                    break
                yield {i: (*visits[:left], *reversed(visits[left : right + 1]), *visits[right + 1 :])}
    if not redistribute:
        return
    for i in selected:
        visits = order[i]
        if not accepts_external(visits):
            continue
        for index, visit in enumerate(visits):
            if not movable(visit) or visit.locked_day:
                continue
            for j in selected:
                if i == j or not accepts_external(order[j]):
                    continue
                destination = order[j]

                def cost(k, destination=destination, j=j, visit=visit):
                    a = destination[k - 1].point if k else bounds[j].start_point
                    b = destination[k].point if k < len(destination) else bounds[j].end_point
                    return matrix(a, visit.point).minutes + matrix(visit.point, b).minutes - matrix(a, b).minutes

                for k in sorted(range(len(destination) + 1), key=cost):
                    yield {i: (*visits[:index], *visits[index + 1 :]), j: (*destination[:k], visit, *destination[k:])}
                if j > i:
                    for k, other in enumerate(destination):
                        if movable(other) and not other.locked_day:
                            yield {
                                i: (*visits[:index], other, *visits[index + 1 :]),
                                j: (*destination[:k], visit, *destination[k + 1 :]),
                            }


def clustered_order(order, current, bounds, matrix):
    """Build a geographically coherent candidate, preserving unknown-coordinate days."""
    usable = [i for i, visits in enumerate(order) if accepts_external(visits) and current[i].available > 0]
    if len(usable) < 2:
        return None
    routes = [list(visits) for visits in order]
    free = [v for i in usable for v in order[i] if movable(v) and not v.locked_day]
    if not free:
        return None
    centers = {}
    for i in usable:
        routes[i] = [v for v in order[i] if not movable(v) or v.locked_day]
        if routes[i]:
            centers[i] = routes[i][0].point
    remaining = free[:]
    for i in sorted((i for i in usable if i not in centers), key=lambda i: (-current[i].available, i)):
        if not remaining:
            break
        seed = max(
            remaining, key=lambda v: min((matrix(center, v.point).minutes for center in centers.values()), default=0)
        )
        remaining.remove(seed)
        centers[i] = seed.point
        routes[i].append(seed)
    for visit in sorted(remaining, key=lambda v: (-v.duration, v.day, v.position, v.id)):
        offers = []
        for i in usable:
            if i not in centers:
                centers[i] = visit.point
            route = routes[i]
            used = sum(v.duration for v in route)
            for k in range(len(route) + 1):
                a = route[k - 1].point if k else bounds[i].start_point
                b = route[k].point if k < len(route) else bounds[i].end_point
                delta = matrix(a, visit.point).minutes + matrix(visit.point, b).minutes - matrix(a, b).minutes
                ratio = (used + visit.duration + max(0, delta)) / current[i].available
                offers.append((max(0, ratio - 0.75), delta + matrix(centers[i], visit.point).minutes, ratio, i, k))
        _, _, _, i, k = min(offers)
        routes[i].insert(k, visit)
    return [tuple(route) for route in routes]


def suggest_days(days, evaluate):
    """Offer a different day only when insertion preserves its current plan coverage."""
    budget = 54
    candidates = sorted((d for d in days if d.available), key=lambda d: (d.used / d.available, d.number))
    for day in days:
        by_id = {v.id: v for v in day.visits}
        for i, warning in enumerate(day.warnings):
            if warning.code != "INSUFFICIENT_TIME" or not warning.visit_ids or budget <= 0:
                continue
            visit = by_id.get(warning.visit_ids[0])
            if visit is None or visit.locked_day or not movable(visit):
                continue
            options = []
            for target in candidates:
                if target.number == day.number or target.available < visit.duration or budget <= 0:
                    continue
                budget -= 1
                trial = evaluate(target.number - 1, (*target.visits, visit))
                if set(trial.unscheduled) <= set(target.unscheduled) and not hard_constraints(
                    [trial]
                ) - hard_constraints([target]):
                    options.append(target.number)
                    if len(options) == 2:
                        break
            if options:
                day.warnings[i] = replace(warning, suggested_days=tuple(options))


def reconcile_meals(grouped, bounds, blocks, redistribute):
    """Repair earlier cross-day optimization without deleting or moving reservations."""
    occupied = {(b.day - 1, b.kind) for b in blocks}
    duplicates = []
    for i, visits in enumerate(grouped):
        for v in visits:
            if not v.pending_placement and (
                not v.agent_meal or v.manual or v.selected or v.locked_day or v.locked_time is not None
            ):
                occupied.add((i, v.meal))
        for v in visits:
            if (
                not v.agent_meal
                or v.meal not in MEALS
                or v.pending_placement
                or v.manual
                or v.selected
                or v.locked_day
                or v.locked_time is not None
            ):
                continue
            if (i, v.meal) in occupied:
                duplicates.append((i, v))
            occupied.add((i, v.meal))
    for i, v in duplicates:
        low, high, target, _ = MEALS[v.meal]
        available = [
            j
            for j, window in enumerate(bounds)
            if redistribute
            and (j, v.meal) not in occupied
            and max(window.start, low) + v.duration <= min(window.end, high)
        ]
        if not available:
            # Keep the place accessible in the unscheduled section.
            grouped[i][grouped[i].index(v)] = replace(v, pending_placement=True)
            continue
        j = min(available, key=lambda day: abs(i - day))
        occupied.add((j, v.meal))
        grouped[i].remove(v)
        index = next(
            (n for n, other in enumerate(grouped[j]) if (other.preferred_time or 600) > target), len(grouped[j])
        )
        grouped[j].insert(index, replace(v, day=j + 1))
    return {i for i, _ in duplicates}


def build_schedule(trip, *, mode="reschedule", day=None, matrix=None):
    if (
        trip.days < 1
        or mode not in ("reschedule", "optimize_day", "optimize_trip")
        or (mode == "optimize_day" and (day is None or not 1 <= day <= trip.days))
    ):
        raise ValueError("Некорректный режим или день")
    if len({v.id for v in trip.visits}) != len(trip.visits):
        raise ValueError("Duplicate visit IDs")
    pace = pace_for(trip.pace)
    points = [v.point for v in trip.visits]
    points.extend(x.point for x in (trip.hotel, trip.arrival, trip.departure) if x)
    matrix = matrix if matrix is not None else DistanceMatrix(points)
    bounds = windows(trip, pace, matrix)
    grouped = [[] for _ in bounds]
    outside = {}
    for visit in sorted(trip.visits, key=lambda v: (v.day, v.position, v.id)):
        if 1 <= visit.day <= trip.days:
            grouped[visit.day - 1].append(visit)
        else:
            outside.setdefault(visit.day, []).append(visit)
    original = positions(grouped)
    repaired = reconcile_meals(grouped, bounds, trip.blocks, mode == "optimize_trip")
    order = [tuple(v) for v in grouped]

    def evaluate(i, visits, *, decorate=False):
        return schedule_day(trip, i + 1, visits, bounds[i], pace, matrix, decorate=decorate)

    outside_days = [
        Day(
            number,
            tuple(visits),
            warnings=[
                Warning("OUTSIDE_DAY_WINDOW", number, "День посещения вне поездки.", (v.id,), v.locked_day)
                for v in visits
            ],
            unscheduled=[v.id for v in visits],
        )
        for number, visits in outside.items()
    ]
    current = [evaluate(i, v) for i, v in enumerate(order)]
    before = metrics([*current, *outside_days])
    allowed_hard = hard_constraints(current)
    best_score = score(current, original, order)
    if mode != "reschedule":
        selected = [day - 1] if mode == "optimize_day" else list(range(trip.days))
        remaining = min(1600, max(240, len(trip.visits) * 32))
        deadline = monotonic() + (0.35 if mode == "optimize_day" else 2.4)
        if mode == "optimize_trip":
            clustered = clustered_order(order, current, bounds, matrix)
            if clustered:
                trial = [evaluate(i, v) if v != order[i] else current[i] for i, v in enumerate(clustered)]
                value = score(trial, original, clustered)
                if not hard_constraints(trial) - allowed_hard and value < best_score:
                    current, order, best_score = trial, clustered, value
        while remaining > 0 and monotonic() < deadline:
            best = None
            round_budget = min(remaining, max(100, remaining // 2))
            for change in candidates(order, selected, mode == "optimize_trip", matrix, bounds):
                if remaining <= 0 or (round_budget <= 0 and best is not None) or monotonic() >= deadline:
                    break
                remaining -= 1
                round_budget -= 1
                trial, trial_order = current.copy(), order.copy()
                for i, visits in change.items():
                    trial[i], trial_order[i] = evaluate(i, visits), visits
                if hard_constraints(trial) - allowed_hard:
                    continue
                value = score(trial, original, trial_order)
                if value < best_score:
                    best_score, best = value, (trial, trial_order)
            if best is None:
                break
            current, order = best
    days = [evaluate(i, v, decorate=True) for i, v in enumerate(order)] + outside_days
    suggest_days(days, evaluate)
    moved = sum(original[i] != slot for i, slot in positions(order).items())
    return ScheduleResult(
        days,
        [w for d in days for w in d.warnings],
        before,
        metrics(days),
        improved=bool(moved or repaired.intersection(selected)) if mode != "reschedule" else False,
        moved_places=moved,
    )
