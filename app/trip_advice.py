"""Trip-scoped preferences and suggestions based on scheduled events."""

import re

from app.route_template_data import norm
from app.trip_answers import clock, day_facts


def preference_command(message):
    text = norm(message).strip(" .!?")
    if text in ("мои предпочтения", "покажи мои предпочтения", "что ты запомнил"):
        return "show"
    if text in ("сбрось предпочтения", "забудь мои предпочтения"):
        return "clear"
    changes = {}
    excluding = False
    for part in re.split(r",\s*| и ", re.sub(r"^(?:я |запомни[: ,]+)", "", text)):
        if excluding and part in ("кофейни", "музеи", "рестораны", "парки", "кафе"):
            part = "исключи " + part
        excluding = bool(re.match(r"(?:не люблю|исключи|не предлагай) ", part))
        if re.fullmatch(r"(?:не люблю|исключи|не предлагай) кофейни", part):
            changes["skip_coffee"] = True
        elif m := re.fullmatch(r"(?:не люблю|исключи|не предлагай) (музеи|рестораны|парки|кафе)", part):
            changes.setdefault("exclude", []).append(m[1])
        elif part in ("можно кофейни", "снова предлагай кофейни"):
            changes["skip_coffee"] = False
        elif m := re.fullmatch(
            r"(?:люблю|предпочитаю|хочу) (местную|татарскую|итальянскую|грузинскую|русскую) кухню", part
        ):
            changes["cuisine"] = m[1]
        elif m := re.fullmatch(r"(?:на обед (?:оставляй|выделяй)|обычно обедаю) (\d+) мин(?:ут[уы]?)?", part):
            if not 15 <= int(m[1]) <= 240:
                return "invalid"
            changes["lunch_minutes"] = int(m[1])
        elif m := re.fullmatch(r"(?:люблю гулять|комфортно гулять|хочу гулять) (?:не больше |до )?(\d+) минут", part):
            if not 1 <= int(m[1]) <= 480:
                return "invalid"
            changes["walk_minutes"] = int(m[1])
        elif m := re.fullmatch(
            r"(?:начинай день|предпочитаю начинать день) (?:не раньше |с |в )([01]?\d|2[0-3]):([0-5]\d)", part
        ):
            changes["start"] = int(m[1]) * 60 + int(m[2])
        else:
            return None
    return changes


def preferences(trip):
    return ((trip.meta or {}).get("_dialog") or {}).get("preferences") or {}


def update(state, command):
    if command == "invalid":
        return "Укажите от 15 до 240 минут для обеда или от 1 до 480 минут для прогулки."
    prefs = dict(state.get("preferences") or {})
    if command == "clear":
        prefs.clear()
    elif isinstance(command, dict):
        if "exclude" in command:
            command = {**command, "exclude": sorted(set(prefs.get("exclude", []) + command["exclude"]))}
        prefs.update(command)
    if command != "show":
        state["preferences"] = prefs
        if state.get("last") == "places":
            for key in (
                "last",
                "options",
                "option_requests",
                "place_tasks",
                "places",
                "seen",
                "recommended_option",
                "pending_place",
                "pending_search",
                "request_preview_pending",
                "preview_pending",
                "allow_after_food",
            ):
                state.pop(key, None)
    parts = []
    if prefs.get("skip_coffee"):
        parts.append("без кофеен")
    if prefs.get("exclude"):
        parts.append("исключены " + ", ".join(prefs["exclude"]))
    if "cuisine" in prefs:
        parts.append("предпочитаю " + prefs["cuisine"] + " кухню")
    if "lunch_minutes" in prefs:
        parts.append(f"обед {prefs['lunch_minutes']} мин")
    if "start" in prefs:
        parts.append("начало дня с " + clock(prefs["start"]))
    if "walk_minutes" in prefs:
        parts.append(f"прогулки до {prefs['walk_minutes']} мин")
    if not parts:
        return "Для этой поездки предпочтений нет."
    return (
        "Для этой поездки учитываю: "
        + ", ".join(parts)
        + ". Учту при новом поиске и в подсказках к плану. Расписание не изменено. Сброс — «Сбрось предпочтения»."
    )


def suggest(trip, schedule):
    prefs = preferences(trip)
    items = {r.id: r.data or {} for r in trip.items}
    days = (schedule or {}).get("days", [])
    counts = []
    for day in days:
        facts = day_facts(day)
        n = day["day"]
        events = sorted(
            (e for e in day.get("events", []) if type(e.get("start")) is int and type(e.get("end")) is int),
            key=lambda e: e["start"],
        )
        visits = [e for e in events if e.get("visit_id") is not None]
        if not visits:
            continue
        counts.append((len(visits), n))
        prefix = f"\nДень {n}. "
        if visits[0]["start"] < prefs.get("start", 0):
            return (
                prefix
                + f"Первое посещение в {clock(visits[0]['start'])}, раньше желаемого начала в {clock(prefs['start'])}."
            )
        last = None
        for e in visits:
            data = items.get(e["visit_id"], {})
            if data.get("hybrid_role") == "walk" and e["end"] - e["start"] > prefs.get("walk_minutes", 1440):
                return (
                    prefix
                    + f"«{e.get('title', 'Прогулка')}» дольше желаемых {prefs['walk_minutes']} мин. Можно сократить."
                )
            category = data.get("category")
            if category and category == last and category in ("museum", "музей", "cafe", "кафе", "restaurant"):
                return prefix + "Два однотипных посещения подряд. Можно заменить одно из них прогулкой."
            last = category
        for meal, label, low, high in (("lunch", "обед", 660, 960), ("dinner", "ужин", 1020, 1380)):
            if any(
                e.get("kind") == meal
                or items.get(e.get("visit_id"), {}).get("meal") == meal
                or (
                    low <= e["start"] < high
                    and (
                        e.get("kind") == "restaurant"
                        or items.get(e.get("visit_id"), {}).get("category") in ("food", "restaurant", "cafe")
                    )
                )
                for e in events
            ):
                continue
            gaps = [
                e
                for e in events
                if e.get("kind") in ("free_time", "rest")
                and not e.get("visit_id")
                and low <= e["start"] < high
                and e["end"] - e["start"] >= 30
            ]
            minimum = prefs.get("lunch_minutes", 30) if meal == "lunch" else 30
            if len(gaps) == 1 and gaps[0]["end"] - gaps[0]["start"] >= minimum:
                gap = gaps[0]
                kind = "место" if "кафе" in prefs.get("exclude", []) or prefs.get("skip_coffee") else "кафе"
                return (
                    prefix + f"На {label} место не выбрано. Есть перерыв {clock(gap['start'])}–{clock(gap['end'])}. "
                    f"Напишите «Найди {kind} на {label} в свободный перерыв в день {n}»."
                )
        leg = facts["longest_transfer"]
        if leg and leg["minutes"] >= 60:
            return (
                prefix
                + f"Переезд в {clock(leg['start'])} займёт около {leg['minutes']} мин. Можно поискать место ближе."
            )
        if facts["visit_minutes"] >= 300 and facts["rest_minutes"] < 30:
            return prefix + "На посещения отведено не меньше пяти часов. Стоит выделить перерыв."
    if counts and max(counts)[0] - min(counts)[0] >= 3:
        return (
            f"\nВ день {max(counts)[1]} запланировано {max(counts)[0]} посещений, "
            f"в день {min(counts)[1]} — {min(counts)[0]}. Можно перераспределить нагрузку."
        )
    return ""
