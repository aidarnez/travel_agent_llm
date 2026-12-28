from dataclasses import replace
from datetime import timedelta

from .config import CHECK_IN_MINUTES, EDITABLE_BREAKS, FREE_TIME_THRESHOLD, MEALS
from .schemas import Day, Event, Warning
from .timeline import trip_clock


def break_key(trip, day, kind, instance=1):
    scope = (trip.start + timedelta(days=day - 1)).isoformat() if trip.start else "relative"
    return f"{scope}:{day}:{kind}:{instance}"


def breaks(trip, day, visits, window, pace, matrix, clock, fixed, warnings, covered):
    if not visits and not any(e.booking_id for e in window.anchors) and not window.start_point:
        return []
    result = []
    for kind, (low, high, target, title) in MEALS.items():
        if any(b.day == day and b.kind == kind for b in trip.blocks):
            continue
        key = break_key(trip, day, kind)
        change = trip.breaks.get(key)
        if change and change.deleted:
            continue
        if kind in covered:
            continue
        duration = change.duration if change and change.duration else getattr(pace, kind)
        in_hotel = bool(kind == "breakfast" and trip.hotel and trip.hotel.breakfast and window.start_point)
        point = trip.hotel.point if in_hotel else None
        if in_hotel:
            title = "Завтрак в отеле"
        low, high, target = (clock.elapsed(value) for value in (low, high, target))
        explicit = change and change.start is not None
        earliest = window.start
        if kind == "breakfast" and earliest == clock.elapsed(pace.start):
            earliest -= duration
        start_override = clock.elapsed(change.start, strict=True) if explicit else None
        if explicit and (start_override is None or start_override < earliest or start_override + duration > window.end):
            warnings.append(
                Warning("OUTSIDE_DAY_WINDOW", day, f"Перерыв «{title}» выходит за доступное время.", hard=True)
            )
            continue
        for start in (
            [start_override]
            if explicit
            else sorted(
                range(max(low, earliest), min(high, window.end) - duration + 1, 15), key=lambda x: (abs(x - target), x)
            )
        ):
            event = Event(key, kind, day, start, start + duration, title, point)
            following = next(
                (e for e in sorted(window.anchors, key=lambda e: e.start) if e.point and e.start >= event.end), None
            )
            buffer_ok = (
                following is None
                or event.end + max((matrix(point or v.point, following.point).minutes for v in visits), default=0)
                <= following.start
            )
            if explicit or (
                buffer_ok and all(event.end <= e.start or event.start >= e.end for e in (*window.anchors, *result))
            ):
                if explicit or all(
                    fixed[v.id] is None or event.end <= fixed[v.id] or event.start >= fixed[v.id] + v.duration
                    for v in visits
                ):
                    result.append(event)
                    break
    return result


def _schedule_day(trip, day, visits, window, pace, matrix, covered, *, returning=None):
    result = Day(day, tuple(visits), warnings=list(window.warnings), available=max(0, window.end - window.start))
    wall = trip_clock(trip, day)
    fixed_times = {v.id: wall.elapsed(v.locked_time, fold=v.fixed_fold, strict=True) for v in visits}
    selected_breaks = breaks(trip, day, visits, window, pace, matrix, wall, fixed_times, result.warnings, covered)
    anchors = sorted([*window.anchors, *selected_breaks], key=lambda e: (e.start, e.end, e.id))
    anchor_index = 0
    clock = min(window.start, anchors[0].start) if anchors else window.start
    point = window.start_point
    previous_visit = False
    last_id = f"{day}:start"
    active_minutes = 0
    rest_number = 0
    breakfast_end = None

    def warning(code, message, ids=(), hard=False, required=None, available=None):
        result.warnings.append(Warning(code, day, message, ids, hard, required, available))

    def append(event):
        nonlocal clock, point, last_id, active_minutes
        leg = matrix(point, event.point)
        if clock + leg.minutes > event.start:
            return False
        if leg.minutes:
            result.events.append(
                Event(
                    f"{day}:transfer:{last_id}>{event.id}",
                    "transfer",
                    day,
                    event.start - leg.minutes,
                    event.start,
                    leg.title,
                    estimated=True,
                    distance_km=leg.km,
                )
            )
            result.travel_minutes += leg.minutes
            result.distance_km = None if leg.km is None or result.distance_km is None else result.distance_km + leg.km
            if leg.km is None:
                warning(
                    "MISSING_COORDINATES",
                    "Время переезда оценено без координат.",
                    (event.visit_id,) if event.visit_id is not None else (),
                )
        result.events.append(event)
        if (
            event.kind in MEALS
            or event.kind == "rest"
            or (event.kind == "restaurant" and event.end - event.start >= 45)
        ):
            active_minutes = 0
        elif event.visit_id is not None:
            active_minutes += event.end - event.start + (leg.minutes if leg.walking else 0)
        clock = event.end
        if event.point is not None:
            point, last_id = event.point, event.id
        return True

    def take_anchor():
        nonlocal anchor_index, previous_visit
        event = anchors[anchor_index]
        anchor_index += 1
        if event.kind == "luggage_pickup" and not any(e.kind == "luggage_drop" for e in result.events):
            return
        if event.kind == "check_in" and returning is not None:
            # The anchor reserved the last possible slot. Register upon actual return,
            # without waiting at the hotel until the end of the reception window.
            start = max(returning.start, clock + matrix(point, event.point).minutes)
            if start <= event.start:
                event = replace(event, start=start, end=start + CHECK_IN_MINUTES)
        if event.generated and event.kind in EDITABLE_BREAKS and event.id not in trip.breaks:
            physical = next((e for e in anchors[anchor_index:] if e.point), None)
            if physical and event.end + matrix(event.point or point, physical.point).minutes > physical.start:
                return
        if append(event):
            if event.point:
                previous_visit = False
        elif not event.generated or event.kind not in EDITABLE_BREAKS or event.id in trip.breaks:
            warning(
                "TRAVEL_TIME_CONFLICT" if clock <= event.start else "OVERLAPPING_EVENTS",
                f"Не удаётся вовремя выполнить «{event.title}».",
                hard=True,
            )

    for index, visit in enumerate(visits):
        if visit.point is not None and visit.point.coordinates is None:
            warning("MISSING_COORDINATES", "Для места не найдены координаты.", (visit.id,))
        if visit.fixed_date and (not trip.start or trip.start + timedelta(days=day - 1) != visit.fixed_date):
            result.unscheduled.append(visit.id)
            warning("BOOKING_DATE_MISMATCH", "Дата экскурсии не совпадает с днём посещения.", (visit.id,), True)
            continue
        fixed = fixed_times[visit.id]
        if visit.locked_time is not None and fixed is None:
            result.unscheduled.append(visit.id)
            warning("OUTSIDE_DAY_WINDOW", "Этого местного времени нет в день перевода часов.", (visit.id,), True)
            continue
        next_fixed = next((v for v in visits[index + 1 :] if fixed_times[v.id] is not None), None)
        next_time = fixed_times[next_fixed.id] if next_fixed else None
        opens = wall.elapsed(visit.opens) if visit.opens is not None else window.start
        closes = wall.elapsed(visit.closes) if visit.closes is not None else window.end
        # A slot after a break is a lower bound. Travel and fixed bookings can still delay it.
        slot_start = wall.elapsed(visit.slot_start) if fixed is None else None
        preferred = wall.elapsed(visit.preferred_time, strict=True)
        if preferred is None and visit.meal in MEALS:
            preferred = wall.elapsed(MEALS[visit.meal][2])
        remaining = visits[index + 1 :]
        needed, available = visit.duration, 0
        while True:
            anchor = anchors[anchor_index] if anchor_index < len(anchors) else None
            leg = matrix(point, visit.point)
            departure_point = visit.point or point
            gap = pace.gap if previous_visit else 0
            earliest = max(window.start, opens, clock + leg.minutes + gap, slot_start or 0)
            if fixed is None and visit.agent_meal and visit.meal == "lunch":
                earliest = max(earliest, wall.elapsed(720), (breakfast_end or 0) + 150)
            if fixed is None and visit.agent_museum:
                earliest = max(earliest, wall.elapsed(visit.not_before))
            start = earliest if fixed is None else fixed
            limit = window.end
            target = window.end_point
            if anchor and anchor.start <= limit:
                limit, target = anchor.start, anchor.point
            fixed_ahead = fixed is None and next_time is not None and start < next_time < limit
            if fixed_ahead:
                limit, target = next_time, next_fixed.point
            # An addressless break leaves the location unchanged. Keep enough time
            # after it to reach the next physical commitment.
            if anchor and limit == anchor.start and target is None:
                upcoming = next((e for e in anchors[anchor_index + 1 :] if e.point), None)
                if upcoming and anchor.end + matrix(departure_point, upcoming.point).minutes > upcoming.start:
                    limit = min(limit, anchor.start - matrix(departure_point, upcoming.point).minutes)
            onward = matrix(departure_point, target).minutes + (pace.gap if fixed_ahead else 0)
            # A convenience buffer must not make an explicitly selected gap
            # unusable. Never shorten either physical travel leg.
            if fixed is not None or (visit.manual and slot_start is not None):
                if fixed_ahead:
                    onward -= pace.gap
                if (start + visit.duration + onward > limit or start < earliest) and gap:
                    earliest = max(window.start, opens, clock + leg.minutes, slot_start or 0)
                    start = earliest if fixed is None else fixed
            available = max(0, limit - earliest)
            needed = visit.duration + onward
            # Prefer a supplied time when doing so preserves the flexible capacity
            # of this gap. Otherwise use the earliest feasible slot.
            if (
                fixed is None
                and preferred is not None
                and earliest < preferred <= earliest + (120 if visit.meal in MEALS else 45)
            ):
                following_duration = 0
                if remaining and fixed_times[remaining[0].id] is None:
                    following_duration = (
                        remaining[0].duration + matrix(departure_point, remaining[0].point).minutes + pace.gap
                    )
                if preferred + needed + following_duration <= limit:
                    start = preferred
            if (
                start >= earliest
                and start + needed <= limit
                and start + visit.duration <= closes
                and (next_time is None or fixed is not None or start < next_time)
            ):
                meal_soon = anchor and anchor.kind in MEALS and anchor.start - start <= pace.rest + 30
                if (
                    active_minutes >= pace.active_limit
                    and not meal_soon
                    and visit.kind != "restaurant"
                    and fixed is None
                    and start + pace.rest + needed <= limit
                    and start + pace.rest + visit.duration <= closes
                ):
                    rest_number += 1
                    key = break_key(trip, day, "rest", rest_number)
                    rest_start = max(clock, start - leg.minutes)
                    rest = gap_event(
                        trip, result, key, "rest", "Отдых", rest_start, limit - needed - leg.minutes, pace.rest, wall
                    )
                    if rest:
                        append(rest)
                        start = max(start, clock + leg.minutes)

                event = Event(
                    f"visit:{visit.id}",
                    visit.kind,
                    day,
                    start,
                    start + visit.duration,
                    visit.title,
                    visit.point,
                    visit.id,
                    generated=False,
                    estimated=visit.duration_estimated,
                )
                if append(event):
                    if visit.agent_meal and visit.meal == "breakfast":
                        breakfast_end = event.end
                    previous_visit = True
                    break
            # Do not consume the next fixed booking's anchors on a failed insertion.
            if anchor and (
                anchor.start <= fixed if fixed is not None else next_time is None or anchor.start < next_time
            ):
                take_anchor()
                continue
            result.unscheduled.append(visit.id)
            if (
                visit.opens is not None
                and start < opens
                or visit.closes is not None
                and start + visit.duration > closes
            ):
                warning(
                    "OUTSIDE_OPENING_HOURS",
                    f"«{visit.title}» не помещается в часы работы.",
                    (visit.id,),
                    fixed is not None,
                    visit.duration,
                    max(0, closes - earliest),
                )
            elif fixed is not None:
                blockers = tuple(
                    e.visit_id
                    for e in result.events
                    if e.visit_id is not None and fixed < e.end and fixed + visit.duration > e.start
                )
                if window.start > wall.elapsed(pace.start) and fixed < window.start:
                    code = "ARRIVAL_CONFLICT"
                elif window.end < wall.elapsed(pace.end) and fixed + visit.duration > window.end:
                    code = "DEPARTURE_CONFLICT"
                elif fixed < wall.elapsed(pace.start) or fixed + visit.duration > wall.elapsed(pace.end):
                    code = "OUTSIDE_DAY_WINDOW"
                else:
                    code = "LOCKED_TIME_CONFLICT"
                warning(
                    code,
                    "Закреплённое посещение не помещается в расписание.",
                    (*blockers, visit.id),
                    True,
                    needed,
                    available,
                )
            else:
                warning(
                    "INSUFFICIENT_TIME",
                    "Для посещения и дороги не хватает времени.",
                    (visit.id,),
                    False,
                    needed,
                    available,
                )
            break

    while anchor_index < len(anchors):
        take_anchor()
    if window.end_point is not None and not window.end_booking and point != window.end_point:
        end = clock + matrix(point, window.end_point).minutes
        if end <= max(window.end, clock) and end <= window.day_length:
            append(
                Event(
                    f"{day}:hotel_return",
                    "hotel_return",
                    day,
                    end,
                    end,
                    "Возвращение в отель",
                    window.end_point,
                    booking_id=trip.hotel.key,
                )
            )
        else:
            warning("TRAVEL_TIME_CONFLICT", "Возвращение в отель выходит за доступное время.", hard=True)
    if window.start_point:
        departure = next(
            (i for i, e in enumerate(result.events) if e.point is not None and e.point != window.start_point), None
        )
        if departure is not None:
            if departure and result.events[departure - 1].kind == "transfer":
                departure -= 1
            start = result.events[departure].start
            result.events.insert(
                departure,
                Event(
                    f"{day}:hotel_departure",
                    "hotel_departure",
                    day,
                    start,
                    start,
                    "Выход из отеля",
                    window.start_point,
                    booking_id=trip.hotel.key,
                ),
            )
    result.used = sum(e.end - e.start for e in result.events if e.visit_id is not None or e.kind == "transfer")
    if result.unscheduled:
        # Compare total required minutes to each day's usable window. A different
        # order can change the time a single placement fails without changing load.
        required = sum(v.duration for v in visits) + result.travel_minutes
        required += max(0, len(visits) - 1) * pace.gap
        occupied = sum(
            max(0, min(e.end, window.end) - max(e.start, window.start))
            for e in result.events
            if e.visit_id is None and e.kind != "transfer"
        )
        result.overload = max(0, required + occupied - result.available)
    return result


def restaurant_meal(visit, minute):
    if visit.meal == "snack":
        return None
    if visit.meal in MEALS:
        return visit.meal
    return next(
        (kind for kind, (low, high, _, _) in MEALS.items() if minute is not None and low <= minute < high), None
    )


def _plan_checkin(trip, day, visits, window, pace, matrix, covered):
    registration = next((e for e in window.anchors if e.kind == "check_in"), None)
    if registration and window.end_point == registration.point and not window.end_booking:
        before = [v for v in visits if v.check_in_side == "before"]
        after = [v for v in visits if v.check_in_side == "after"]
        # A request to go out again takes priority over the default of
        # registering on the final return. Preserve the displayed check-in.
        if before or after:
            wall = trip_clock(trip, day)
            limit = min(window.end, window.registration_limit or wall.length)
            start = registration.start

            def at(minute):
                moved = replace(registration, start=minute, end=minute + CHECK_IN_MINUTES)
                trial = replace(window, anchors=[moved if e is registration else e for e in window.anchors])
                return _schedule_day(trip, day, visits, trial, pace, matrix, covered)

            if before and limit >= registration.end:
                # Reserve the latest legal check-in once to find the return time
                # from the requested stop, then fit the rest around that time.
                probe = at(limit - CHECK_IN_MINUTES)
                last = next((e for e in probe.events if e.visit_id == before[-1].id), None)
                if last:
                    start = max(start, last.end + matrix(last.point, registration.point).minutes)
            if after and after[0].slot_start is not None:
                start = max(start, wall.elapsed(after[0].slot_start) - CHECK_IN_MINUTES)
            for block in sorted(window.anchors, key=lambda e: e.start):
                if block is not registration and start < block.end and start + CHECK_IN_MINUTES > block.start:
                    start = block.end
            if start + CHECK_IN_MINUTES <= limit:
                trial = at(start)
                if not any(w.hard for w in trial.warnings):
                    return trial
            return _schedule_day(trip, day, visits, window, pace, matrix, covered)
    # Default to registering on the final return after an early bag drop.
    if (
        registration
        and window.end_point == registration.point
        and not window.end_booking
        and any(e.kind == "luggage_drop" and e.start < registration.start for e in window.anchors)
    ):
        end = min(window.end, trip_clock(trip, day).elapsed(trip.hotel.latest))
        if end > registration.end:
            later = replace(registration, start=end - CHECK_IN_MINUTES, end=end)
            late_window = replace(window, anchors=[later if e is registration else e for e in window.anchors])
            candidate = _schedule_day(trip, day, visits, late_window, pace, matrix, covered, returning=registration)
            last_stop = next((e for e in reversed(candidate.events) if e.point), None)
            if (
                not any(w.hard for w in candidate.warnings)
                and not candidate.unscheduled
                and last_stop
                and last_stop.kind == "check_in"
            ):
                return candidate
    return _schedule_day(trip, day, visits, window, pace, matrix, covered)


def schedule_day(trip, day, visits, window, pace, matrix, *, decorate=True):
    # Keep manually parked places visible without reserving breaks or consuming travel time.
    original = tuple(visits)
    # A flexible meal without a venue happens at the current position.
    visits = tuple(
        replace(v, point=None) if v.source == "pause" and v.meal and v.point and not v.point.coordinates else v
        for v in original
        if not v.pending_placement
    )
    restaurants = {v.id: v for v in visits if v.kind == "restaurant"}
    anticipated = {
        restaurant_meal(v, v.locked_time if v.locked_time is not None else v.preferred_time)
        for v in restaurants.values()
    } - {None}
    wall = trip_clock(trip, day)
    # Pace sets a suggested finish, not a curfew. Explicit evening choices may
    # use the remaining local day, up to the departure buffer at the latest.
    if any(
        v.manual
        and (
            v.check_in_side
            or (v.locked_time is not None and v.locked_time + v.duration >= pace.end)
            or (v.slot_start is not None and v.slot_start >= pace.end - 120)
        )
        for v in visits
    ):
        window = replace(window, end=window.latest_end)
    if trip.blocks:
        window = replace(window, anchors=list(window.anchors), warnings=list(window.warnings))
        for block in trip.blocks:
            if block.day != day:
                continue
            start = wall.elapsed(block.start, strict=True)
            earliest = window.start
            if block.kind == "breakfast" and earliest == wall.elapsed(pace.start):
                earliest -= min(block.duration, pace.breakfast)
            if start is None or start < earliest or start + block.duration > window.end:
                window.warnings.append(
                    Warning(
                        "OUTSIDE_DAY_WINDOW", day, f"Блок «{block.title}» выходит за доступное время дня.", hard=True
                    )
                )
                continue
            window.anchors.append(
                Event(block.key, block.kind, day, start, start + block.duration, block.title, generated=False)
            )
    result = _plan_checkin(trip, day, visits, window, pace, matrix, anticipated)
    if restaurants:

        def covered(output):
            return {
                restaurant_meal(restaurants[e.visit_id], wall.local_minute(e.start))
                for e in output.events
                if e.visit_id in restaurants
            } - {None}

        actual = covered(result)
        if actual != anticipated:
            result = _plan_checkin(trip, day, visits, window, pace, matrix, actual)
            actual = covered(result)
        # If reserving the generic block would put it next to a meal that
        # occupied the same window, keep the chosen physical restaurant.
        result.events[:] = [e for e in result.events if not e.generated or e.kind not in actual]
    if decorate:
        add_gaps(trip, result, pace, wall)
        terminal_end = next((e.end for e in window.anchors if e.kind == "departure"), wall.length)
        verify_intervals(result, matrix, wall, terminal_end=terminal_end)
    result.visits = original
    result.unscheduled.extend(v.id for v in original if v.pending_placement)
    return result


def add_gaps(trip, result, pace, wall):
    extras = []
    active, free_number = 0, 0
    rest_number = sum(e.kind == "rest" for e in result.events)
    for previous, current in zip(result.events, result.events[1:], strict=False):
        if current.start > wall.length:
            continue
        gap = current.start - previous.end
        if (
            previous.kind in MEALS
            or previous.kind == "rest"
            or (previous.kind == "restaurant" and previous.end - previous.start >= 45)
        ):
            active = 0
        elif previous.visit_id is not None or (previous.kind == "transfer" and previous.title == "Пешком"):
            active += previous.end - previous.start
        start = previous.end
        meal_near = previous.kind in MEALS or current.kind in MEALS or current.kind == "restaurant"
        if gap >= pace.rest:
            active = 0
        if active >= pace.active_limit and gap >= min(pace.rest, 10) and not meal_near:
            rest_number += 1
            key = break_key(trip, result.number, "rest", rest_number)
            event = gap_event(trip, result, key, "rest", "Отдых", start, current.start, min(pace.rest, gap), wall)
            if event:
                extras.append(event)
                start, active = event.end, 0
        if current.start - start > FREE_TIME_THRESHOLD:
            free_number += 1
            key = break_key(trip, result.number, "free_time", free_number)
            event = gap_event(
                trip, result, key, "free_time", "Свободное время", start, current.start, current.start - start, wall
            )
            if event:
                extras.append(event)
    result.events.extend(extras)
    result.events.sort(key=lambda e: (e.start, e.end))


def gap_event(trip, result, key, kind, title, start, end, duration, wall):
    change = trip.breaks.get(key)
    if change:
        if change.deleted:
            return None
        requested = wall.elapsed(change.start, strict=True) if change.start is not None else start
        duration = change.duration or duration
        if requested is None or requested < start or requested + duration > end:
            result.warnings.append(
                Warning(
                    "OVERLAPPING_EVENTS",
                    result.number,
                    f"Перерыв «{title}» не помещается в выбранный интервал.",
                    hard=True,
                )
            )
            return None
        start = requested
    return Event(key, kind, result.number, start, start + duration, title)


def verify_intervals(result, matrix, wall, *, terminal_end=0):
    previous = None
    point = None
    visits = {visit.id: visit for visit in result.visits}
    scheduled = []
    for event in result.events:
        # Only the final journey and boarding buffer may cross local midnight.
        limit = max(terminal_end, wall.length) if event.kind in ("transfer", "departure") else wall.length
        if not 0 <= event.start <= event.end <= limit or (previous and previous.end > event.start):
            raise ValueError(f"Overlapping or invalid interval for {event.id}")
        if event.point:
            required = matrix(point, event.point).minutes
            if required and (
                not previous
                or previous.kind != "transfer"
                or previous.end != event.start
                or previous.end - previous.start < required
            ):
                raise ValueError(f"Missing transfer for {event.id}")
            point = event.point
        if event.visit_id is not None:
            visit = visits[event.visit_id]
            scheduled.append(visit.id)
            if (
                event.end - event.start != visit.duration
                or (
                    visit.locked_time is not None
                    and wall.elapsed(visit.locked_time, fold=visit.fixed_fold, strict=True) != event.start
                )
                or ((visit.locked_day or visit.locked_time is not None) and visit.day != event.day)
            ):
                raise ValueError(f"Visit constraints changed for {visit.id}")
        previous = event
    if sorted([*scheduled, *result.unscheduled]) != sorted(visits):
        raise ValueError("Selected visits were changed")
