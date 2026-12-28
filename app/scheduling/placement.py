'''Compare insertions with the same travel, meal and booking rules as the saved day.'''
from dataclasses import replace

from .config import MEALS, pace_for
from .logistics import windows
from .optimizer import hard_constraints
from .scheduler import schedule_day
from .timeline import trip_clock
from .travel_time import DistanceMatrix


def hhmm(minute):
    return f"{minute//60:02}:{minute%60:02}" if minute is not None else None


def preview(source, ordered, draft, index, automatic=False, meal=None):
    number = draft.day
    wall = trip_clock(source, number)
    pace = pace_for(source.pace)
    matrix = DistanceMatrix([draft.point, *(v.point for v in ordered),
                             *(x.point for x in (source.hotel,source.arrival,source.departure) if x)])
    # Only this day's points are in the preview matrix. Include the provisional
    # fixed time when moving check-in, just as on the subsequent save.
    source = replace(source, visits=tuple(ordered))
    window = windows(source, pace, matrix)[number-1]

    def evaluate(visits):
        return schedule_day(source, number, visits, window, pace, matrix)

    baseline = evaluate(ordered)
    old = {e.visit_id:e.start for e in baseline.events if e.visit_id}
    requested = None
    if not automatic:
        visits = (*ordered[:index], draft, *ordered[index:])
        changed = replace(source, visits=visits)
        requested = schedule_day(changed, number, visits, windows(changed, pace, matrix)[number-1], pace, matrix)
    best = None
    targets = [None]
    if draft.kind == "restaurant":
        targets = [MEALS[k][2] for k in ([meal] if meal else ["lunch", "dinner"])]
    # Also try the actual free intervals. A flexible visit may otherwise get
    # scheduled early and displace an existing stop before a long break.
    gaps = {}
    for pos, event in enumerate(baseline.events):
        if event.kind != "free_time" or event.end - event.start < draft.duration:
            continue
        following = next((e.visit_id for e in baseline.events[pos+1:] if e.visit_id), None)
        idx = next((i for i, v in enumerate(ordered) if v.id == following), len(ordered))
        gaps.setdefault(idx, []).append(wall.local_minute(event.start))
    for i in range(len(ordered)+1):
        if i>50 and i!=len(ordered):
            continue
        for target in dict.fromkeys([*targets, *gaps.get(i, [])]):
            proposed = replace(draft, locked_time=None, locked_day=False, preferred_time=target,
                               slot_start=target, position=i, check_in_side=None)
            day = evaluate([*ordered[:i], proposed, *ordered[i:]])
            event = next((e for e in day.events if e.visit_id==draft.id), None)
            if not event or hard_constraints([day])-hard_constraints([baseline]):
                continue
            if draft.kind == "restaurant" and target in targets:
                local = wall.local_minute(event.start)
                if not any(lo<=local<hi and t==target for lo,hi,t,_ in MEALS.values()):
                    continue
            lost = len(set(old).intersection(day.unscheduled))
            shifts = sum(abs(e.start-old[e.visit_id]) for e in day.events if e.visit_id in old)
            cost = (lost, day.overload, day.travel_minutes + shifts/12, event.start)
            if best is None or cost<best[0]:
                best = cost, day, dict(before_item_id=ordered[i].id if i<len(ordered) else None,
                    slot_start=hhmm(target), preferred_time=hhmm(target), start=hhmm(wall.local_minute(event.start)),
                    end=hhmm(wall.local_minute(event.end)), travel_min=day.travel_minutes, lost=lost)
    if best and not best[0][0]:
        return requested or best[1], best[2]
    return requested or evaluate([*ordered[:index], draft, *ordered[index:]]), None
