"""Small conversational affordances over saved visits and existing place search."""

import asyncio
import re

from app import perf, trip_context, visit_preview
from app.route_template_data import norm, valid_coords


def _subject(text):
    text = re.sub(
        r"\s+(?:на|во?|в течение)\s+(?:\d+(?:-й)?|перв\w*|втор\w*|трет\w*|четверт\w*|пят\w*)\s+д\w+.*$", "", text
    )
    text = re.sub(r"\s+(?:на\s+)?день\s+\d+.*$", "", text)
    return text.strip(' .?!«»"')[:150]


def classify(message, state):
    """Only unambiguous bounded phrases bypass the model. Unrelated requests pass through."""
    from app.turn import Turn

    text = norm(message).strip(" .?!")
    text = re.sub(r"^а\s+", "", text)
    if (
        state.get("last") == "places"
        and state.get("places")
        and re.fullmatch(
            r"(?:на |в |во )(?:день \d+|\d+(?:-й)? день|(?:первый|второй|третий|четвертый|пятый) день)", text
        )
    ):
        return Turn(actions=["refine_places"])
    # Saved schedule questions take precedence over a pending place clarification.
    from app.chat_consultation import schedule_answer
    from app.trip_answers import day_question

    if day_question(text) or schedule_answer({"days": []}, text) is not None:
        return Turn(actions=["question"])
    if (
        state.get("last") == "places"
        and state.get("options")
        and re.fullmatch(
            r"(?:давай )?(?:добавь|добавим|выбери|выберем) (?:его|ее|это|этот вариант|это место)"
            r"(?: (?:в свободное время|в свободный перерыв))?",
            text,
        )
    ):
        return Turn(actions=["choose"], number=state.get("recommended_option"))
    if not re.search(r"отел|гостиниц|билет|рейс|поезд", text) and re.match(
        r"^(?:сравни\b|како[ей]\b.*(?:вариант|из этих|из них)|что из (?:них|этого) удобнее|"
        r"какое (?:кафе|заведение|место) (?:самое )?(?:удобн\w*|ближе)\b)",
        text,
    ):
        numbers = []
        choices = re.sub(
            r"\b(?:день\s+\d+|(?:\d+(?:-й)?|(?:перв|втор|трет|четверт|пят)\w*)\s+(?:день|дня|дне))\b",
            "", text,
        )
        for token in re.findall(r"\b\d+\b|\b(?:перв|втор|трет|четверт|пят)\w*", choices):
            value = (
                int(token)
                if token.isdigit()
                else next(
                    i for i, stem in enumerate(("перв", "втор", "трет", "четверт", "пят"), 1) if token.startswith(stem)
                )
            )
            if value not in numbers:
                numbers.append(value)
        return Turn(actions=["compare_places"], option_numbers=numbers[:5])
    patterns = (
        ("after", r"что (?:у нас |запланировано )?после (.+)"),
        ("before", r"что (?:у нас |запланировано )?перед (.+)"),
        ("duration", r"сколько времени (?:у нас |запланировано |заложено )?(?:на |для )(?:посещение )?(.+)"),
        ("duration", r"как долго (?:мы )?(?:будем |планируем быть )?в (.+)"),
        ("time", r"(?:когда|во сколько) (?:мы )?(?:идем|пойдем|запланирован\w* посещение) (?:в )?(.+)"),
    )
    for kind, pattern in patterns:
        if match := re.fullmatch(pattern, text):
            return Turn(actions=["visit_question"], subject=_subject(match[1]), visit_question=kind)
    if state.get("last") == "places" and state.get("places"):
        if match := re.fullmatch(r"(?:проверь|проверим) (?:вариант )?(\d+) на (\d+) минут(?:ы)?", text):
            if 1 <= int(match[1]) <= 20 and 15 <= int(match[2]) <= 240:
                return Turn(actions=["preview"], number=int(match[1]), duration_minutes=int(match[2]))
        if re.fullmatch(
            r"(?:(?:давай |хочу |что-нибудь )?(?:другое|другие|еще)(?: варианты)?[, ]*)?"
            r"(?:но )?не дальше(?: (?:варианта )?\d+)?",
            text,
        ):
            number = re.search(r"\d+", text)
            return Turn(
                actions=["refine_places"],
                not_farther=True,
                number=int(number[0]) if number and 1 <= int(number[0]) <= 20 else None,
            )
        if re.fullmatch(r"(?:можно |давай )?(?:поближе|ближе)(?: и еще (?:\d|два|три|четыре|пять))?", text):
            return Turn(actions=["refine_places"], closer=True, **_count(text))
        if re.fullmatch(r"еще (?:\d|два|три|четыре|пять)(?: варианта| вариантов| места)?", text):
            return Turn(actions=["more"], **_count(text))
        if match := re.fullmatch(
            r"(?:лучше |давай |хочу )?(парк|музей|кафе|кофейню|ресторан)(?:,? а не [\w ]+)?", text
        ):
            kind = "кафе" if match[1] == "кофейню" else match[1]
            return Turn(actions=["refine_places"], kind=kind)
    # A clarification only accepts short references, never steals a fresh command.
    if re.fullmatch(r"[\w «»\"-]{1,100}", text) and not re.search(
        r"\b(?:найди|добавь|удали|почему|сколько|сравни|отмена|билет|отель|что|как|где|когда|зачем|давай|"
        r"какой|какое|какая|какие|можно|хочу)\b",
        text,
    ):
        if pending := state.get("pending_search"):
            field = "after" if pending.get("after") and not pending.get("near") else "near"
            return Turn.model_validate(
                {**pending, "actions": ["places"], field: re.sub(r"^(?:с|со|рядом с)\s+", "", text)}
            )
        if pending := state.get("pending_visit_question"):
            return Turn(actions=["visit_question"], subject=text, visit_question=pending["kind"])
    return None


def _count(text):
    match = re.search(r"\b(\d|два|три|четыре|пять)\b", text)
    if not match:
        return {}
    value = int(match[1]) if match[1].isdigit() else {"два": 2, "три": 3, "четыре": 4, "пять": 5}[match[1]]
    return {"count": max(1, min(5, value))}


def answer_visit(trip, intent, state, day):
    rows = trip_context.visit_matches(trip, intent.subject, day, focus=state.get("focus", -1))
    if len(rows) != 1:
        state["day"] = day
        state["pending_visit_question"] = dict(kind=intent.visit_question, day=day)
        if rows:
            return "Какое посещение вы имеете в виду: " + ", ".join(f"«{r.title}»" for r in rows[:5]) + "?"
        return "Не удалось определить посещение. Назовите место из маршрута и день."
    row = rows[0]
    state.pop("pending_visit_question", None)
    state.pop("pending_search", None)
    state.update(last="visit_question", focus=row.id, reference_ids=[row.id], day=row.day)
    schedule = next((d for d in ((trip.meta or {}).get("schedule") or {}).get("days", []) if d["day"] == row.day), {})
    event = next((e for e in schedule.get("events", []) if e.get("visit_id") == row.id), None)
    label = f"День {row.day}. «{row.title}»"
    if intent.visit_question == "duration":
        minutes = (
            event.get("duration") or (event.get("end", 0) - event.get("start", 0))
            if event
            else (row.data or {}).get("duration_min")
        )
        return (
            f"{label}: в плане выделено {minutes} мин."
            if type(minutes) is int and minutes > 0
            else f"{label}: длительность пока не указана."
        )
    if intent.visit_question == "time":
        start = event.get("start") if event else None
        if start is not None:
            stamp = f"{start // 60:02d}:{start % 60:02d}"
        else:
            stamp = row.start_time.strftime("%H:%M") if row.start_time else None
        return f"{label}: посещение запланировано на {stamp}." if stamp else f"{label}: время пока не назначено."
    ordered = sorted(
        (r for r in trip.items if r.day == row.day and r.kind in ("place", "activity")), key=lambda r: r.position
    )
    index = ordered.index(row) + (1 if intent.visit_question == "after" else -1)
    relation = "После" if intent.visit_question == "after" else "Перед"
    if not 0 <= index < len(ordered):
        return f"{label}. {relation} этим посещением других посещений в этот день нет."
    other = ordered[index]
    state["reference_ids"] = [row.id, other.id]
    stamp = f" в {other.start_time:%H:%M}" if other.start_time else " (время не назначено)"
    return f"День {row.day}. {relation} «{row.title}» — «{other.title}»{stamp}."


def prepare_search(trip, intent, state, day, message):
    """Resolve conversational references before the existing search; no new search service."""
    from app.turn import Turn

    text = norm(message)
    closer = intent.closer
    if "refine_places" in intent.actions:
        prior = state.get("places")
        if state.get("last") != "places" or not prior:
            return intent, "Сначала найдите места, затем можно уточнить поиск."
        data = dict(prior)
        for field in ("kind", "query", "near", "after", "feature", "day", "duration_minutes", "count"):
            if field in intent.model_fields_set:
                data[field] = getattr(intent, field)
        if intent.kind and intent.kind != prior.get("kind"):
            data.update(query="")
            if not food_category(intent.kind) or not food_category(prior.get("kind", "")):
                data["feature"] = intent.feature
        if intent.closer:
            data["radius_km"] = max(0.1, float(prior.get("radius_km", 2.5)) / 2)
        if prior.get("day") not in (None, day) or data.get("near") != prior.get("near"):
            data["max_distance_km"] = None
            if intent.not_farther:
                return intent, "Сначала найдите варианты для нового дня или ориентира."
        if intent.not_farther:
            limit, note = distance_limit(trip, state, prior, day, intent.number)
            if note:
                return intent, note
            data["max_distance_km"] = limit
        intent = Turn.model_validate({**data, "actions": ["places"]})
    # If two visits were mentioned, 'nearby' needs an explicit choice.
    implicit = bool(re.search(r"рядом|поблизости|неподалеку", text)) and not (intent.near or intent.after)
    pronoun = norm(intent.near) in ("него", "нее", "ним", "ней", "там", "это место")
    if implicit or pronoun:
        refs = [r for r in trip.items if r.day == day and r.id in state.get("reference_ids", [state.get("focus")])]
        if len(refs) != 1:
            state["pending_search"] = intent.model_dump()
            state["day"] = day
            names = ", ".join(f"«{r.title}»" for r in refs)
            return intent, "Рядом с каким местом искать" + (f": {names}?" if names else "?")
        intent.near = refs[0].title
    if closer and not (intent.near or intent.after):
        state["pending_search"] = intent.model_dump()
        state["day"] = day
        return intent, "К какому месту искать ближе? Укажите ориентир."
    if intent.near or intent.after:
        reference = intent.near or intent.after
        try:
            anchor = trip_context.landmark(trip, reference, day)
        except trip_context.ContextError as exc:
            state["pending_search"] = intent.model_dump()
            state["day"] = day
            return intent, str(exc)
        if anchor and intent.near:
            intent.near = anchor["title"]
    state.pop("pending_search", None)
    return intent, None


def food_category(kind):
    return norm(kind) in ("кафе", "кофейня", "ресторан", "еда", "food", "cafe", "restaurant")


def distance_limit(trip, state, prior, day, number=None):
    """Use the same saved landmark or meal anchor as search, without inventing distance."""
    from app import nearby_places, place_search

    options = state.get("options", [])
    index = (number or state.get("recommended_option") or (1 if len(options) == 1 else 0)) - 1
    if not 0 <= index < len(options):
        return None, "Не дальше какого варианта? Напишите «Не дальше варианта 2»."
    reference = prior.get("near") or prior.get("after") or prior.get("target")
    try:
        saved = trip_context.landmark(trip, reference, day) if reference else None
    except trip_context.ContextError as exc:
        return None, str(exc)
    anchor = (
        (saved["lat"], saved["lon"])
        if saved
        else nearby_places.meal_center(trip, day, prior["meal"])
        if prior.get("meal") and not reference
        else None
    )
    if not anchor or not valid_coords(options[index]):
        return None, "Для сравнения расстояний нужен ориентир из маршрута. Уточните, рядом с чем искать."
    distance = place_search.km(anchor, (options[index]["lat"], options[index]["lon"]))
    previous = prior.get("max_distance_km")
    return min(prior.get("radius_km", 2.5), previous if previous is not None else 2.5, distance), None


async def compare(trip, before, intent, state, day):
    """Compare only shown candidates; stable numbering and no implicit selection or write."""
    from app import place_search

    options = state.get("options", []) if state.get("last") == "places" else []
    numbers = intent.option_numbers or list(range(1, min(5, len(options)) + 1))
    numbers = list(dict.fromkeys(numbers))
    if len(numbers) < 2:
        return "Для сравнения нужны хотя бы два варианта из последнего поиска."
    if any(type(n) is not int or not 1 <= n <= len(options) for n in numbers):
        return "Укажите номера из последнего списка найденных мест."
    prior = state.get("places") or {}
    reference = prior.get("near") or prior.get("after")
    try:
        anchor = trip_context.landmark(trip, reference, day) if reference else None
    except trip_context.ContextError as exc:
        return str(exc)
    from app.trip_answers import comparison

    rows = []
    with perf.span("place_comparison", count=len(numbers), day=day):
        for number in numbers:
            place = visit_preview.candidate(options[number - 1], prior.get("duration_minutes"))
            distance = (
                place_search.km((anchor["lat"], anchor["lon"]), (float(place["lat"]), float(place["lon"])))
                if anchor and valid_coords(place)
                else None
            )
            result = await asyncio.to_thread(
                visit_preview.check,
                trip,
                before,
                place,
                day,
                prior.get("after", ""),
                allow_after_food=state.get("allow_after_food", False),
            )
            rows.append(
                dict(
                    result,
                    number=number,
                    title=place["title"],
                    distance_m=round(distance * 1000) if distance is not None else None,
                )
            )
    note, recommended = comparison(rows)
    state.pop("recommended_option", None)
    if recommended:
        state["recommended_option"] = recommended
    return note
