"""Local changes to a published itinerary. Keep the saved order except for requested insertions."""

import re
from collections import Counter
from dataclasses import replace

from app.hybrid.preferences import limits, permits
from app.route_edit_data import EditError

from .config import MEALS, pace_for
from .logistics import windows
from .optimizer import build_schedule, metrics
from .scheduler import break_key, schedule_day
from .schemas import BreakOverride
from .timeline import trip_clock
from .travel_time import DistanceMatrix, Leg


def role(row):
    data = row["data"]
    if data.get("meal") or data.get("hybrid_role") == "event":
        return None
    if data.get("hybrid_role") in ("museum", "walk"):
        return data["hybrid_role"]
    label = str(data.get("place_type") or data.get("category") or "")
    return "museum" if re.search("музе|галере|museum|gallery", label + " " + row["title"], re.I) else "walk"


def check_preferences(before, current, days, rules, explicit=()):
    notes = []
    old = {x["id"]: x for x in before["items"]}
    for d in sorted(days):

        def counts(rows, d=d):
            c = Counter(role(x) for x in rows if x["day"] == d and x["kind"] in ("place", "activity"))
            c["visits"] = c["museum"] + c["walk"]
            return c

        was, now = counts(old.values()), counts(current.values())
        for key, label in (("museum", "музеев"), ("walk", "прогулок"), ("visits", "мест")):
            if key in rules and now[key] > max(was[key], rules[key]):
                # Scope exceptions to named additions and transfers, never the whole brief.
                incoming = [
                    i
                    for i, r in current.items()
                    if r["day"] == d
                    and (i not in old or old[i]["day"] != d)
                    and role(r)
                    and (key == "visits" or role(r) == key)
                ]
                if not incoming or not set(incoming).issubset(explicit):
                    raise EditError(f"День {d} превысит ваш лимит {label} ({rules[key]}). Можно заменить одно из мест.")
                notes.append(f"В день {d} будет больше {label}, чем в анкете ({now[key]} вместо {rules[key]}).")
        for i, row in current.items():
            if (
                row["day"] == d
                and i not in old
                and not permits(dict(title=row["title"], role=role(row), label=row["data"].get("place_type")), rules)
            ):
                if i not in explicit:
                    raise EditError(f"«{row['title']}» противоречит пожеланиям поездки. Выберите другое место.")
                notes.append(f"Для «{row['title']}» сделал исключение из пожеланий анкеты.")
    return notes


def travel(source, old):
    points = {v.id: v.point for v in source.visits}
    matrix = DistanceMatrix(
        [*points.values(), *(b.point for b in (source.hotel, source.arrival, source.departure) if b)]
    )
    # Only reuse a generated estimate for its original pair of unchanged coordinates.
    known = {}
    for i, row in old.items():
        if i not in points or not points[i].coordinates:
            continue
        data = row["data"]
        if (row["lat"], row["lon"]) != points[i].coordinates:
            continue
        leg = data.get("hybrid_leg") or {}
        origin = known.get((row["day"], leg.get("origin")))
        if origin and type(leg.get("minutes")) is int and 0 < leg["minutes"] < 1440:
            walk = leg.get("mode") == "walk"
            matrix.legs[origin, points[i]] = Leg(
                leg["minutes"], leg.get("km"), "Пешком" if walk else "Городской транспорт · оценка", walk
            )
        if data.get("hybrid_uid"):
            known[row["day"], data["hybrid_uid"]] = points[i]
    return matrix


def orders(visits, flexible):
    # Keep before_id, replacements and manually chosen order intact. A bounded
    # beam also handles multiple additions without factorial search.
    options = [tuple(v for v in visits if v.id not in flexible)]
    for v in visits:
        if v.id in flexible:
            trials = [seq[:j] + (v,) + seq[j:] for seq in options for j in range(len(seq) + 1)]
            if len(trials) > 192:
                trials = [trials[j * (len(trials) - 1) // 191] for j in range(192)]
            options = trials
    return options


def local_day(source, day, window, pace, matrix, old, rows, flexible, rules):
    wall = trip_clock(source, day.number)
    previous = {}
    for v in day.visits:
        row = old.get(v.id)
        if row and row["day"] == day.number and row["start_time"]:
            hh, mm = map(int, str(row["start_time"]).split(":")[:2])
            previous[v.id] = wall.elapsed(60 * hh + mm)
    parked = {v.id for v in day.visits if v.pending_placement}

    # Existing flexible pauses do not require travel to an unknown address.
    def physical(v):
        return None if v.source == "pause" and v.meal and not v.point.coordinates else v.point

    def bounds(v):
        lo = max(window.start, wall.elapsed(v.slot_start) or 0)
        hi = window.end - v.duration
        if v.opens is not None:
            lo = max(lo, wall.elapsed(v.opens))
        if v.closes is not None:
            hi = min(hi, wall.elapsed(v.closes) - v.duration)
        if v.agent_museum:
            lo = max(lo, wall.elapsed(v.not_before))
        if rules.get("morning") and role(rows[v.id]) == "museum" and v.id not in rules["late"]:
            hi = min(hi, wall.elapsed(720) - 1)
        if v.meal in MEALS and v.locked_time is None:
            low, high, _, _ = MEALS[v.meal]
            lo = max(lo, wall.elapsed(low))
            hi = min(hi, wall.elapsed(high) - 1)
        if v.locked_time is not None:
            fixed = wall.elapsed(v.locked_time, fold=v.fixed_fold, strict=True)
            if fixed is None:
                return 1, 0
            lo, hi = max(lo, fixed), min(hi, fixed)
        return lo, hi

    def targets(seq):
        # Propagate deadlines backwards, then project saved starts into the
        # feasible range. No convenience gap may consume actual travel time.
        point = window.start_point
        legs = []
        for v in seq:
            dest = physical(v)
            legs.append(matrix(point, dest).minutes)
            point = dest or point
        end = window.end - matrix(point, window.end_point).minutes
        latest = {}
        for v, leg in reversed(list(zip(seq, legs, strict=False))):
            low, high = bounds(v)
            start = min(high, end - v.duration)
            if start < low:
                return
            latest[v.id] = start
            end = start - leg
        for keep in (True, False):
            stamps = {}
            cursor = window.start
            for v, leg in zip(seq, legs, strict=False):
                earliest = max(bounds(v)[0], cursor + leg)
                target = previous.get(v.id, wall.elapsed(v.preferred_time)) if keep else None
                start = max(earliest, min(target or earliest, latest[v.id]))
                if start > latest[v.id]:
                    break
                stamps[v.id] = wall.local_minute(start)
                cursor = start + v.duration
            else:
                yield stamps

    best = None
    for order in orders(day.visits, flexible):
        active = [v for v in order if v.id not in parked]
        for stamps in (*targets(active), {}):
            # Temporary constraints are used for feasibility only, never persisted.
            trial = tuple(replace(v, point=physical(v), locked_time=stamps.get(v.id, v.locked_time)) for v in order)
            result = schedule_day(source, day.number, trial, window, pace, matrix)
            if set(result.unscheduled) - parked or any(w.hard for w in result.warnings):
                continue
            times = {e.visit_id: e.start for e in result.events if e.visit_id is not None}
            if any(not bounds(v)[0] <= times[v.id] <= bounds(v)[1] for v in active):
                continue
            shifts = [abs(times[i] - start) for i, start in previous.items() if i in times]
            score = (sum(shifts), max(shifts, default=0), result.travel_minutes)
            if best is None or score < best[0]:
                result.visits = order
                best = score, result
            if not sum(shifts):
                break
    if best:
        return best[1]
    if rules.get("morning") and any(role(rows[v.id]) == "museum" for v in day.visits):
        raise EditError(f"Не удалось совместить все посещения в день {day.number} с утренними музеями и дорогой.")
    raise EditError(
        f"В день {day.number} не удалось разместить все остановки с учётом дороги, еды и закреплённого времени."
    )


def reschedule_edit(source, before, rows, days, flexible, *, operations=(), allow_late=False, notices=None):
    old = {x["id"]: x for x in before["items"]}
    rules = limits(before["meta"].get("brief") or {})
    explicit = {
        op.get("created_id") if op["action"] in ("add", "replace") else op.get("item_id")
        for op in operations
        if op.get("explicit")
    }
    notes = check_preferences(before, rows, days, rules, explicit)
    # An accepted afternoon visit must survive subsequent, unrelated edits.
    rules["late"] = {
        i
        for i, r in old.items()
        if r["start_time"]
        and str(r["start_time"])[:5] >= "12:00"
        and i in rows
        and r["day"] == rows[i]["day"]
        and role(r) == "museum"
    }
    rules["late"].update(op["item_id"] for op in operations if op["action"] == "time" and op.get("explicit"))
    if allow_late:
        rules["morning"] = False
    if notices is not None:
        notices.extend(notes)
    hybrid = bool(before["meta"].get("hybrid"))
    matrix = travel(source, old)
    if hybrid or rules.get("no_dinner"):
        # Do not invent a second meal or reintroduce absent meals on a published day.
        changes = dict(source.breaks)
        prior = {d["day"]: d for d in (before["meta"].get("schedule") or {}).get("days", [])}
        for d in days:
            for kind in MEALS:
                absent = not any(e["kind"] == kind for e in prior.get(d, {}).get("events", []))
                if (hybrid and absent) or (kind == "dinner" and rules.get("no_dinner")):
                    changes.setdefault(break_key(source, d, kind), BreakOverride(deleted=True))
        source = replace(source, breaks=changes)
    result = build_schedule(source, matrix=matrix)
    pace = pace_for(source.pace)
    windows_by_day = windows(source, pace, matrix)
    for j, day in enumerate(result.days):
        if day.number in days and day.number <= source.days:
            result.days[j] = local_day(
                source, day, windows_by_day[day.number - 1], pace, matrix, old, rows, flexible, rules
            )
    result.warnings = [w for day in result.days for w in day.warnings]
    result.after = metrics(result.days)
    return result
