"""Read-only resolution of days and landmarks shared by chat and place tools."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.route_template_data import norm, valid_coords


class ContextError(ValueError):
    pass


def day_number(trip, message, selected=None, *, today=None):
    text = norm(message)
    match = re.search(r"(?:день\s*(\d+)|(\d+)(?:-й|й)?\s+день)", text)
    number = int(match[1] or match[2]) if match else None
    if number is None:
        for stem, value in (("перв", 1), ("втор", 2), ("трет", 3), ("четверт", 4), ("пят", 5)):
            if re.search(rf"\b{stem}\w*\s+(?:день|дня|дне)\b", text):
                number = value
                break
    relative = re.search(r"\b(сегодня|завтра|послезавтра)\b", text)
    if number is None and relative:
        start = getattr(trip, "start_date", None)
        if not start:
            raise ContextError("Даты поездки пока не заданы. Какой день поездки вы имеете в виду?")
        zone = ((trip.meta or {}).get("schedule") or {}).get("timezone", "UTC")
        try:
            now = today or datetime.now(ZoneInfo(zone)).date()
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ContextError("Не удалось определить местную дату. Укажите номер дня поездки.") from None
        number = (now - start).days + 1 + {"сегодня": 0, "завтра": 1, "послезавтра": 2}[relative[1]]
    if number is None and re.search(r"вс[еюя]\w* поездк|весь маршрут|все дни", text):
        return None
    number = number if number is not None else selected
    if number is not None:
        brief_days = ((trip.meta or {}).get("brief") or {}).get("days")
        count = max(
            [
                1,
                brief_days if type(brief_days) is int else 1,
                *(x.day for x in trip.items),
                *(d["day"] for d in ((trip.meta or {}).get("schedule") or {}).get("days", [])),
            ]
        )
        if not 1 <= number <= count:
            raise ContextError(f"В этой поездке нет дня {number}. Укажите день от 1 до {count}.")
    return number


def visit_matches(trip, reference, day=None, *, focus=None):
    """Find saved visits even without coordinates; callers decide whether ambiguity is acceptable."""
    name = norm(reference).strip(' .?,!«»"')
    rows = [r for r in trip.items if (day is None or r.day == day) and r.kind in ("place", "activity")]
    if name in ("", "него", "нее", "ним", "ней", "там", "это место", "этого места", "его", "ее"):
        focus = focus if focus is not None else ((trip.meta or {}).get("_dialog") or {}).get("focus")
        return [r for r in rows if r.id == focus]
    exact = [r for r in rows if norm(r.title) == name]
    if exact:
        return exact
    words = [
        w
        for w in re.findall(r"\w+", name)
        if w not in ("этого", "этой", "этим", "этот", "этом", "эту", "посещения", "этой", "этого")
    ]
    return [r for r in rows if words and all(w[:4] in norm(r.title) for w in words)]


def landmark(trip, reference, day=None):
    """Return a saved landmark or None for an external name; never guess among matches."""
    name = norm(reference).strip(" .?,!")
    if not name:
        return None
    if re.search(r"\b(?:отел\w*|гостиниц\w*|жиль\w*)\b", name):
        hotel = (trip.meta or {}).get("hotel_choice") or {}
        if not valid_coords(hotel):
            raise ContextError("У выбранного отеля нет подтверждённых координат. Уточните адрес.")
        return dict(hotel, title=hotel.get("name") or hotel.get("title") or "Отель")
    matches = visit_matches(trip, reference, day)
    if not matches and name in ("него", "нее", "ним", "ней", "там", "это место", "этого места"):
        raise ContextError("Какое место вы имеете в виду? Укажите название.")
    if len(matches) > 1:
        raise ContextError(
            "Есть несколько подходящих мест: " + ", ".join(r.title for r in matches[:4]) + ". Уточните название."
        )
    if not matches:
        return None
    row = matches[0]
    result = dict(id=row.id, title=row.title, lat=row.lat, lon=row.lon, day=row.day)
    if not valid_coords(result):
        raise ContextError(f"У «{row.title}» нет подтверждённых координат. Уточните адрес.")
    return result


def question_context(trip, day=None):
    from app.trip_answers import day_facts

    schedule = (trip.meta or {}).get("schedule") or {}
    return {
        "selected_day": day,
        "facts_source": "saved_trip",
        "revision": (trip.meta or {}).get("_schedule_revision"),
        "hotel": {
            k: v
            for k, v in ((trip.meta or {}).get("hotel_choice") or {}).items()
            if k in ("name", "title", "address", "check_in", "check_out")
        },
        "days": [d for d in schedule.get("days", []) if day is None or d["day"] == day][:14],
        "day_metrics": [day_facts(d) for d in schedule.get("days", []) if day is None or d["day"] == day][:14],
        "active_place_tasks": ((trip.meta or {}).get("_dialog") or {}).get("place_tasks", []),
        "limitations": ["Время дороги ориентировочное.", "Часы работы требуют отдельной проверки."],
    }
