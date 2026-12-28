"""Deterministic day planning for an ordered chain, using UTC for comparisons."""
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.route_template_data import travel_estimate, valid_coords, visit_minutes

UTC = UTC


def instant(value, zone):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        local = ZoneInfo(zone)
        dt = dt.replace(tzinfo=local)
        if dt.astimezone(UTC).astimezone(local).replace(tzinfo=None) != dt.replace(tzinfo=None):
            raise ValueError("Такого местного времени нет из-за перевода часов.")
    return dt.astimezone(UTC)


def local_dt(day, clock, city):
    return datetime.combine(day, clock, ZoneInfo(city["tz"])).astimezone(UTC)


def leg_times(leg):
    travel = leg.get("travel") or leg.get("schedule")
    if not travel or not (travel.get("departure_at") and travel.get("arrival_at")):
        return None
    departure = instant(travel["departure_at"], leg["origin"]["tz"])
    arrival = instant(travel["arrival_at"], leg["destination"]["tz"])
    if arrival <= departure:
        raise ValueError("Прибытие должно быть позже отправления.")
    mode = travel.get("mode")
    ground = {"avia": 55, "rail": 30, "etrain": 20, "bus": 20}.get(mode, 0)
    check = {"avia": 120, "rail": 30, "etrain": 15, "bus": 20}.get(mode, 0)
    return departure, arrival, departure - timedelta(minutes=ground + check), arrival + timedelta(minutes=ground)


def intervals(stops, start):
    result = {}
    next_day = start
    for stop in stops:
        last = next_day + timedelta(days=stop["days"] - 1)
        result[stop["id"]] = (next_day, last)
        next_day = last + timedelta(days=1)
    return result


def planned_departure(leg, spans, start):
    # A transfer normally begins on the first day of the next stay.
    if leg["to_stop_id"]:
        return spans[leg["to_stop_id"]][0]
    return spans[leg["from_stop_id"]][1] if leg["from_stop_id"] else start


def lodging_dates(stop, spans, legs, stops):
    """For an intermediate visit the next stop's first date is the usual check-out date."""
    first, last = spans[stop["id"]]
    position = next(i for i, row in enumerate(stops) if row["id"] == stop["id"])
    departure = next((leg for leg in legs if leg["from_stop_id"] == stop["id"]), None)
    if position + 1 < len(stops):
        last = spans[stops[position + 1]["id"]][0]
    travel = (departure or {}).get("travel")
    if travel and travel.get("departure_at"):
        last = _day(instant(travel["departure_at"], stop["city"]["tz"]), stop["city"])
    return first, last


def _clock(dt, city):
    return dt.astimezone(ZoneInfo(city["tz"])).strftime("%H:%M")


def _day(dt, city):
    return dt.astimezone(ZoneInfo(city["tz"])).date()


def _transfer_event(leg, day, text, clock=None, city=None):
    travel = leg.get("travel") or leg.get("schedule") or {}
    return {"id": f'{leg["id"]}:{text}', "kind": "transport", "leg_id": leg["id"],
            "date": day.isoformat(), "title": f'{text} · {leg["origin"]["name"]} → {leg["destination"]["name"]}',
            "time": clock, "tz": city["tz"] if city else None,
            "source": travel.get("source", "unknown"), "detail": travel.get("number") or
            (f'Около {travel["duration_min"]} мин' if travel.get("duration_min") and clock is None else None)}


def _pin_event(pin, day, stop, marker=None):
    item = {**pin, "date": day.isoformat(), "kind": "place", "tz": stop["city"]["tz"]}
    if marker:
        item["warning"] = marker
    return item


def _conflict(key, message, **fields):
    return {"key": key, "message": message, **fields}


def build_timeline(stops, legs, pins, start_date, catalog, *, pace=None, interests=()):
    if not stops:
        return [], []
    # With no travel dates we still show numbered days. Their temporary dates
    # never leave the planner or start a transport search.
    start = start_date or date(2000, 1, 3)
    spans = intervals(stops, start)
    end = spans[stops[-1]["id"]][1]
    incoming = {leg["to_stop_id"]: leg for leg in legs if leg["to_stop_id"]}
    outgoing = {leg["from_stop_id"]: leg for leg in legs if leg["from_stop_id"]}
    times, conflicts = {}, []
    events, cities = defaultdict(list), defaultdict(list)
    for leg in legs:
        nominal = planned_departure(leg, spans, start)
        try:
            t = leg_times(leg)
        except (ValueError, TypeError):
            t = None
        if not t:
            events[nominal].append(_transfer_event(leg, nominal, "Время уточняется"))
            continue
        times[leg["id"]] = t
        dep, arr = _day(t[0], leg["origin"]), _day(t[1], leg["destination"])
        events[dep].append(_transfer_event(leg, dep, "Отправление", _clock(t[0], leg["origin"]), leg["origin"]))
        events[arr].append(_transfer_event(leg, arr, "Прибытие", _clock(t[1], leg["destination"]), leg["destination"]))
        if (dep < start or dep > end or arr < start or arr > end):
            conflicts.append(_conflict(f'{leg["id"]}:dates', "Переезд выходит за пределы дат поездки.",
                                       leg_id=leg["id"]))

    by_stop = defaultdict(list)
    for pin in pins:
        by_stop[pin["stop_id"]].append(pin)

    used = defaultdict(set)
    target = {"relaxed": 3, "moderate": 4, "packed": 5, "active": 5}.get(pace, 4)
    for stop in stops:
        stop_id, city = stop["id"], stop["city"]
        first, last = spans[stop_id]
        inbound, outbound = incoming.get(stop_id), outgoing.get(stop_id)
        arrive = times.get((inbound or {}).get("id"))
        leave = times.get((outbound or {}).get("id"))
        ready = arrive[3] if arrive else None
        cutoff = leave[2] if leave else None
        leave_day = _day(leave[0], city) if leave else None
        if ready and cutoff and ready >= cutoff:
            conflicts.append(_conflict(f"{stop_id}:connection",
                                       f'Переезды через {city["name"]} пересекаются с учётом пересадок.',
                                       leg_id=outbound["id"], alternate_leg_id=inbound["id"]))

        stay = stop.get("stay") or {}
        check_in = date.fromisoformat(stay["check_in"]) if stay.get("check_in") else None
        check_out = date.fromisoformat(stay["check_out"]) if stay.get("check_out") else None
        check_in_time = time.fromisoformat(stay.get("check_in_time") or "14:00")
        check_out_time = time.fromisoformat(stay.get("check_out_time") or "12:00")
        check_in_anchor = local_dt(check_in, check_in_time, city) if check_in else None
        check_out_anchor = local_dt(check_out, check_out_time, city) if check_out else None
        if check_in_anchor and ready:
            check_in_anchor = max(check_in_anchor, ready)
        if check_out_anchor and cutoff:
            check_out_anchor = min(check_out_anchor, cutoff - timedelta(minutes=20))
        _, hotel_last = lodging_dates(stop, spans, legs, stops)
        if stay and (
            check_in and check_in < first or check_out and check_out > hotel_last
            or check_in_anchor and _day(check_in_anchor, city) != check_in
            or check_out_anchor and _day(check_out_anchor, city) != check_out
            or check_in_anchor and cutoff and check_in_anchor + timedelta(minutes=20) > cutoff
            or check_in_anchor and check_out_anchor and check_in_anchor >= check_out_anchor
        ):
            conflicts.append(_conflict(f"{stop_id}:stay", f'Переезд конфликтует с проживанием в {city["name"]}.',
                                       stop_id=stop_id, leg_id=(outbound or inbound or {}).get("id")))

        flexible = [r for r in catalog.get(city["key"], []) if valid_coords(r)]
        words = [str(x).casefold() for x in interests if x]
        flexible.sort(
            key=lambda r: -sum(w in (str(r.get("category", "")) + " " + r["title"]).casefold() for w in words)
        )
        reserved_keys = {p.get("place_id") for p in by_stop[stop_id]}
        stop_last = max(last, min(end, leave_day or last), min(end, check_out or last))
        for offset in range((stop_last - first).days + 1):
            day = first + timedelta(days=offset)
            if city["key"] not in [c["key"] for c in cities[day]]:
                cities[day].append(city)
            low = local_dt(day, time(9, 30), city)
            high = local_dt(day, time(18, 30), city)
            if ready:
                low = max(low, ready)
            if cutoff:
                high = min(high, cutoff)
            uncertain = (bool(inbound and not arrive and day == first)
                         or bool(outbound and not leave and (day > last or not outbound["to_stop_id"] and day == last)))
            blocks = []
            for label, anchor in (("Заезд", check_in_anchor), ("Выезд", check_out_anchor)):
                if not anchor or _day(anchor, city) != day:
                    continue
                finish = anchor + timedelta(minutes=20)
                blocks.append((anchor, finish))
                events[day].append({"id": f"{stop_id}:{label}", "kind": "stay", "stop_id": stop_id,
                                    "title": f'{label} · {stay["name"]}', "time": _clock(anchor, city),
                                    "photo": stay.get("photo") if label == "Заезд" else None,
                                    "date": day.isoformat(), "tz": city["tz"],
                                    "detail": "Время ориентировочное" if stay.get("approximate") else None})
            wanted = []
            for pin in by_stop[stop_id]:
                fixed_date = date.fromisoformat(pin["fixed_date"]) if pin.get("fixed_date") else None
                if fixed_date:
                    pin_day = fixed_date
                else:
                    pin_day = min(first + timedelta(days=pin["day"] - 1), last)
                if pin_day != day and not (offset == 0 and not first <= pin_day <= stop_last):
                    continue
                if pin.get("time"):
                    at = local_dt(pin_day, time.fromisoformat(pin["time"]), city)
                    finish = at + timedelta(minutes=pin.get("duration") or 60)
                    clashes = (pin_day != day or at < low or finish > high
                               or any(at < b and finish > a for a, b in blocks))
                    if clashes:
                        conflicts.append(_conflict(f'{pin["id"]}:time',
                                                   f'«{pin["title"]}» пересекается с переездом или другим событием.',
                                                   pin_id=pin["id"], stop_id=stop_id))
                    blocks.append((at, finish))
                    events[day].append(_pin_event(pin, day, stop, "Требуется согласование" if clashes else
                                                  "Время переезда уточняется" if uncertain else None))
                else:
                    wanted.append(pin)
            anchor = low
            previous = None
            seen = used[city["key"]]
            available = wanted + [r for r in flexible if r["id"] not in seen and r["id"] not in reserved_keys]
            for j, row in enumerate(available):
                is_pin = j < len(wanted)
                if not is_pin and uncertain and j >= len(wanted) + target:
                    break
                duration = timedelta(minutes=row.get("duration") or visit_minutes(row))
                travel_min = travel_estimate(previous, row)[0] if previous and valid_coords(row) else 0
                at = anchor + timedelta(minutes=travel_min)
                for a, b in sorted(blocks):
                    # Allow for arriving at and departing from a fixed stop.
                    if at < b + timedelta(minutes=15) and at + duration + timedelta(minutes=15) > a:
                        at = b + timedelta(minutes=max(15, travel_min))
                timed = not uncertain and at + duration <= high
                if not timed and not is_pin and not uncertain:
                    continue
                if timed:
                    anchor = at + duration
                elif not is_pin and j >= len(wanted) + target:
                    break
                found = {**row, "kind": "place", "stop_id": stop_id, "date": day.isoformat(),
                         "time": _clock(at, city) if timed else None, "tz": city["tz"]}
                if not timed:
                    found["warning"] = "Время уточняется" if uncertain else "Нужно перенести"
                events[day].append(found)
                if timed and valid_coords(row):
                    previous = row
                if not is_pin:
                    seen.add(row["id"])
                    if sum(e["kind"] == "place" and e.get("stop_id") == stop_id and not e.get("manual")
                           for e in events[day]) >= target:
                        break

    days = []
    # Always return the trip's whole calendar. A real overnight transfer outside
    # that calendar remains visible as a conflict until the user adjusts it.
    for index in range((end - start).days + 1):
        day = start + timedelta(days=index)
        day_events = events[day]
        for item in day_events:
            if not start_date:
                item["date"] = None
        day_events.sort(key=lambda x: (not x.get("time"), local_dt(day, time.fromisoformat(x["time"]),
                         {"tz": x["tz"]}) if x.get("time") and x.get("tz") else datetime.max.replace(tzinfo=UTC)))
        days.append({"number": index + 1, "date": day.isoformat() if start_date else None,
                     "cities": cities[day], "items": day_events})
    return days, conflicts
