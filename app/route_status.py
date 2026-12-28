"""Render only observations from persisted schedule data."""


def concerns(trip):
    schedule = trip.meta.get("schedule") or {}
    missing = {n for day in schedule.get("days", []) for n in day.get("unscheduled", [])}
    issues = [
        w
        for w in schedule.get("warnings", [])
        if w.get("hard") or w.get("code") in ("INSUFFICIENT_TIME", "MISSING_COORDINATES", "OUTSIDE_OPENING_HOURS")
    ]
    return missing, issues


def status(trip):
    missing, issues = concerns(trip)
    warnings = (trip.meta.get("hybrid") or {}).get("warnings") or []
    notes = []
    if issues:
        notes.append(f"Конфликтов в расписании — {len(issues)}. {issues[0].get('message', '')}")
    if missing:
        titles = [i.title for i in trip.items if i.id in missing]
        examples = ", ".join(titles[:2]) + (" и другие" if len(titles) > 2 else "")
        notes.append(f"Без времени — {len(missing)} ({examples}). Можно добавить день или сократить визиты.")
    if warnings:
        notes.append(f"Замечаний при планировании — {len(warnings)}.")
    return " ".join(notes)


def summary(trip):
    from app.trip_advice import suggest

    problem = status(trip)
    days = (trip.meta.get("brief") or {}).get("days", 0)
    title = "План требует проверки" if problem else "Маршрут составлен"
    return (
        f"{title}. {trip.destination} · дней — {days}, остановок — {len(trip.items)}. "
        + problem
        + " Время в пути ориентировочное. Часы работы подтверждены не для всех мест."
    ).replace("  ", " ") + ("" if problem else suggest(trip, trip.meta.get("schedule")))
