"""Bounded compound place requests, using the existing search and edit scheduler."""

import asyncio
import re
from copy import deepcopy
from difflib import SequenceMatcher

from app import edit_context, route_edit, trip_answers, trip_context, visit_conversation, visit_preview, visit_search
from app import workspace_versions as versions
from app.route_edit_data import EditError
from app.route_template_data import norm
from app.scheduling import service


def classify_requests(message):
    from app.turn import PlaceRequest

    explicit_day = re.search(r" в день ([1-9]\d?)[.!? ]*$", message, re.I)
    if explicit_day and int(explicit_day[1]) <= 60 and re.search("свободный перерыв", message, re.I):
        message = message[: explicit_day.start()]
    text = re.sub(r"^\s*\d+[.)]\s*", "", message.strip())
    parts = re.split(r"[,;]?\s+\d+[.)]\s*|\s+и\s+(?:давай\s+)?(?=найд|подбер|добав|замен|вместо)", text, flags=re.I)
    if len(parts) > 3:
        return None
    requests = []
    for part in parts:
        part = re.sub(r"^(?:давай|пожалуйста)[, ]+", "", part.strip(" ,;.!?"), flags=re.I)
        replace = re.fullmatch(r"замен(?:и|им|ить)\s+(.+?)\s+на\s+(.+)", part, re.I)
        alternatives = re.fullmatch(
            r"вместо\s+(.+?)\s+(?:хочу|давай|найди|подбери)\s+другое\s+(?:заведение|место|кафе|ресторан)"
            r"(?:,?\s*какие варианты(?: можешь предложить)?)?",
            part,
            re.I,
        )
        if (replace and max(len(replace[1]), len(replace[2])) > 150) or (alternatives and len(alternatives[1]) > 150):
            return None
        if replace:
            requests.append(PlaceRequest(action="replace", target=replace[1].strip(), query=replace[2].strip()))
        elif alternatives:
            requests.append(PlaceRequest(action="search", target=alternatives[1].strip()))
        else:
            meal = next(
                (
                    name
                    for word, name in (("обед", "lunch"), ("ужин", "dinner"), ("завтрак", "breakfast"))
                    if re.search(word, part, re.I)
                ),
                None,
            )
            if not meal or not re.match(
                r"^(?:найди|найдем|найдём|подбери|добавь|добавим|выбери|выберем)\b", part, re.I
            ):
                return None
            # Only these bounded phrases bypass the model; retain other constraints there.
            if not re.fullmatch(
                r"(?:найди|найдем|подбери|добавь|добавим|выбери|выберем)\s+(?:еще\s+)?"
                r"(?:(?:место|заведение|кафе|ресторан)\s+)?(?:(?:на|для)\s+)?"
                r"(?:обед[ау]?|ужин[ау]?|завтрак[ау]?)(?:,?\s*в расписании)?"
                r"(?:,?\s*(?:во время свободного перерыва|в свободный перерыв|в свободное время))?",
                norm(part),
            ):
                return None
            category = "ресторан" if "ресторан" in norm(part) else "кафе" if "кафе" in norm(part) else "еда"
            requests.append(
                PlaceRequest(
                    action="add" if re.match("добав", part, re.I) else "search",
                    kind=category,
                    meal=meal,
                    free_slot=bool(re.search("свободн|перерыв", part, re.I)),
                )
            )
    return requests


def target_visit(trip, name, day, *, alternatives=False):
    rows = trip_context.visit_matches(trip, name, day)
    if len(rows) == 1:
        return rows[0], None
    if not rows:
        # A typo may suggest alternatives, but must never authorize replacing another visit.
        close = [
            r
            for r in trip.items
            if r.day == day
            and r.kind in ("place", "activity")
            and SequenceMatcher(None, norm(name), norm(r.title)).ratio() >= 0.75
        ]
        if len(close) == 1 and alternatives:
            return close[0], None
        if close:
            return None, "Вы имеете в виду " + ", ".join(
                "«" + r.title + "»" for r in close
            ) + "? Повторите замену с точным названием."
    return None, (
        "Уточните место для замены: " + ", ".join("«" + r.title + "»" for r in rows) + "."
        if rows
        else f"В дне {day} не нашёл «{name}». Укажите название из маршрута."
    )


def normalize_intent(intent, message, state):
    """Keep meal constraints even when the model uses the older flat tool shape."""
    from app.turn import PlaceRequest

    if intent.place_requests or not intent.actions or not set(intent.actions) <= {"places", "add"}:
        return intent
    if state.get("option_requests") and (
        intent.number or ("add" in intent.actions and not (intent.kind or intent.query))
    ):
        intent.actions = ["choose"]
        return intent
    meal = intent.meal or next(
        (
            name
            for word, name in (("обед", "lunch"), ("ужин", "dinner"), ("завтрак", "breakfast"))
            if re.search(rf"\b(?:на|для) {word}\w*\b", norm(message))
        ),
        None,
    )
    if meal:
        intent.place_requests = [
            PlaceRequest(
                action="add" if "add" in intent.actions else "search",
                query=intent.query,
                kind=intent.kind or "еда",
                meal=meal,
                free_slot=bool(re.search("свободн|перерыв", message, re.I)),
                near=intent.near,
                feature=intent.feature,
                count=intent.count,
                radius_km=intent.radius_km,
                duration_minutes=intent.duration_minutes,
                day=intent.day,
            )
        ]
        intent.actions = ["places"]
    return intent


def meal_slot(trip, day, meal, free_only=False):
    events = next(
        (d.get("events", []) for d in (trip.meta.get("schedule") or {}).get("days", []) if d["day"] == day), []
    )
    low, high = {"breakfast": (420, 720), "lunch": (660, 960), "dinner": (1020, 1380)}[meal]
    available = [
        e
        for e in events
        if not e.get("visit_id")
        and e.get("kind") in (("free_time", "rest") if free_only else (meal, "free_time", "rest"))
        and low <= e.get("start", -1) < high
        and e.get("end", 0) - e.get("start", 0) >= 30
    ]
    meals = [e for e in available if e["kind"] == meal]
    available = meals or available
    if len(available) != 1:
        return None, (
            "Нашёл несколько подходящих перерывов. Укажите, какой использовать."
            if available
            else (
                "В этом дне нет подходящего сохранённого перерыва. Сначала задайте время обеда "
                "или перерыва в расписании."
            )
        )
    e = available[0]
    return {k: e[k] for k in ("id", "start", "end", "kind") if k in e}, None


def proposal(trip, place, request, day, slot):
    row = None
    if request.target:
        row, note = target_visit(trip, request.target, day)
        if note:
            raise EditError(note)
    meal = request.meal or ((row.data or {}).get("meal") if row else None)
    original_data = deepcopy(row.data or {}) if row else {}
    if meal and not row:
        current, note = meal_slot(trip, day, meal, request.free_slot)
        if note or current != slot:
            raise trip_answers.PlacementError(
                note or "Перерыв изменился. Повторите поиск для этого дня.", "slot_missing"
            )
    op = (
        dict(action="replace", item_id=row.id, name=place["title"])
        if row
        else dict(action="add", day=day, name=place["title"])
    )
    if slot and not row:
        events = next(d["events"] for d in trip.meta["schedule"]["days"] if d["day"] == day)
        following = next((e["visit_id"] for e in events if e.get("visit_id") and e["start"] >= slot["end"]), None)
        if following:
            op["before_id"] = following
    candidate = deepcopy(place)
    if meal:
        candidate["visit_minutes"] = original_data.get(
            "duration_min", min(60, slot["end"] - slot["start"]) if slot else 60
        )
    if request.duration_minutes is not None:
        candidate["visit_minutes"] = request.duration_minutes
    visit_data = {}
    if meal:
        visit_data = {
            k: original_data[k]
            for k in ("meal", "duration_min", "preferred_time", "slot_start", "hybrid_role")
            if k in original_data
        }
        visit_data.update(meal=meal, category="food", duration_min=candidate["visit_minutes"])
        if not row:
            clock = f"{slot['start'] // 60:02d}:{slot['start'] % 60:02d}"
            visit_data.update(preferred_time=clock, slot_start=clock, manual=True)
    return op, candidate, visit_data, row


async def apply_choice(session, trip, place, request, day, slot, message):
    """Runs inside the caller's savepoint; checks actual persisted schedule before success."""
    from app.routers.trips import edit_conflict

    before = versions.snapshot(trip)
    op, candidate, visit_data, row = proposal(trip, place, request, day, slot)
    result, changed = await route_edit.apply_operations(
        session, trip, [op], selected_day=day, message=message, catalog=[candidate]
    )
    if not changed:
        raise EditError(result.output.reply)
    trip = await versions.reload_trip(session, trip.id)
    added = next(r for r in trip.items if r.id == op["created_id"])
    added.data = {**added.data, **visit_data}
    if slot and not row:
        for field in ("schedule_blocks", "schedule_breaks"):
            blocks = dict(trip.meta.get(field) or {})
            blocks.pop(slot.get("id"), None)
            trip.meta = {**trip.meta, field: blocks}
    saved = await service.recalculate(
        session, trip, before, only_day=result.edited_days, edit_ops=result.edit_operations
    )
    saved = await versions.reload_trip(session, saved.id)
    if not edit_context.verify(saved, before, result.edit_operations) or edit_conflict(
        before, saved, result.edited_days
    ):
        raise EditError("Не удалось разместить заведение без конфликта. Маршрут сохранён.")
    added = next(r for r in saved.items if r.id == op["created_id"])
    if not added.start_time:
        raise EditError("Не удалось назначить время посещения. Маршрут сохранён.")
    if not row:
        events = next((d["events"] for d in saved.meta["schedule"]["days"] if d["day"] == day), [])
        visit_preview.check_coffee_sequence(
            events, added.id, place, before["items"], allowed=visit_preview.explicit_after_food(message, saved, day)
        )
    if slot and not row:
        event = next(
            (
                e
                for d in saved.meta["schedule"]["days"]
                if d["day"] == day
                for e in d["events"]
                if e.get("visit_id") == added.id
            ),
            None,
        )
        old_times = {r["id"]: r["start_time"] for r in before["items"] if r["day"] == day}
        shifted = any(
            (r.start_time.isoformat() if r.start_time else None) != old_times[r.id]
            for r in saved.items
            if r.id in old_times
        )
        if not event or event["start"] < slot["start"] or event["end"] > slot["end"] or shifted:
            raise trip_answers.PlacementError(
                "Посещение с дорогой не помещается в выбранный перерыв без сдвига других посещений.", "slot_conflict"
            )
    note = trip_answers.change_receipt(saved, before, added, replaced=row, slot=slot)
    return note, added.id


async def handle(session, trip, intent, state, selected_day, message):
    from app.turn import PlaceRequest, Turn

    day = trip_context.day_number(trip, message, intent.day or selected_day or state.get("day"))
    if day is None:
        days = {r.day for r in trip.items}
        if len(days) != 1:
            return "Для какого дня подобрать заведение?", [], False
        day = next(iter(days))
    state["day"] = day
    previous = state.get("option_requests") or []
    if intent.place_requests and "preview" in intent.actions:
        # A model may return a named add request for a feasibility question.
        # Resolve candidates first; never execute that add during a preview.
        intent.place_requests = [r.model_copy(update={"action": "search"}) for r in intent.place_requests]
    if not intent.place_requests and set(intent.actions) & {"preview", "compare_places"}:
        numbers = (
            intent.option_numbers if "compare_places" in intent.actions else ([intent.number] if intent.number else [])
        )
        numbers = numbers or (
            list(range(1, len(previous) + 1))
            if "compare_places" in intent.actions
            else ([1] if len(previous) == 1 else [])
        )
        numbers = list(dict.fromkeys(numbers))
        if not numbers or any(not 1 <= n <= len(previous) for n in numbers):
            return "Укажите номера из последнего списка заведений.", [], False
        groups = {task_key(previous[n - 1]) for n in numbers}
        if "compare_places" in intent.actions and len(groups) != 1:
            return "Сравним варианты для одной задачи. Укажите номера для обеда или для замены заведения.", [], False
        rows = []
        state.pop("recommended_option", None)
        for number in numbers[:5]:
            selection = previous[number - 1]
            request = PlaceRequest.model_validate(selection["request"])
            if intent.duration_minutes is not None and "preview" in intent.actions:
                request.duration_minutes = intent.duration_minutes
                selection["request"] = request.model_dump()
            place = state["options"][number - 1]
            try:
                op, candidate, data, target = proposal(trip, place, request, selection["day"], selection["slot"])
                result = await asyncio.to_thread(
                    visit_preview.check,
                    trip,
                    versions.snapshot(trip),
                    candidate,
                    selection["day"],
                    operation=op,
                    visit_data=data,
                    slot=selection["slot"] if not target else None,
                )
            except EditError as exc:
                result = dict(feasible=False, reason=str(exc), code=getattr(exc, "code", "slot_missing"))
            rows.append(dict(result, number=number, title=place["title"]))
        note, recommended = trip_answers.comparison(rows)
        if recommended:
            state["recommended_option"] = recommended
        state["request_preview_pending"] = True
        return note, [], False
    continuation = False
    if not intent.place_requests and set(intent.actions) & {"more", "refine_places"}:
        tasks = state.get("place_tasks") or previous
        groups = {task_key(p) for p in tasks}
        if len(groups) != 1:
            return "Уточните, какие варианты продолжить искать: для обеда или для замены заведения.", [], False
        prior = tasks[0]
        request = PlaceRequest.model_validate(prior["request"])
        if "kind" in intent.model_fields_set and intent.kind:
            if not visit_conversation.food_category(intent.kind) or not visit_conversation.food_category(request.kind):
                request.feature = ""
            request.kind = intent.kind
            request.query = ""
        if intent.closer:
            request.radius_km = max(0.1, request.radius_km / 2)
        if "count" in intent.model_fields_set:
            request.count = intent.count
        for field in ("feature", "near", "duration_minutes"):
            if field in intent.model_fields_set:
                setattr(request, field, getattr(intent, field))
        next_day = trip_context.day_number(trip, message, intent.day or selected_day or prior["day"])
        if next_day != prior["day"]:
            if request.target:
                return "Для замены в другом дне назовите посещение из этого дня.", [], False
            request.max_distance_km = None
        changed_anchor = request.near != prior["request"].get("near", "")
        if changed_anchor:
            request.max_distance_km = None
        if intent.not_farther:
            if next_day != prior["day"] or changed_anchor:
                return "Сначала найдите варианты для нового дня или ориентира.", [], False
            limit, note = visit_conversation.distance_limit(trip, state, request.model_dump(), next_day, intent.number)
            if note:
                return note, [], False
            request.max_distance_km = limit
        request.action = "search"
        request.day = next_day
        intent.place_requests = [request]
        continuation = next_day == prior["day"]
    if (
        not intent.place_requests
        and state.get("request_preview_pending")
        and "choose" in intent.actions
        and not explicit_choice(message)
    ):
        return "После проверки для сохранения напишите «Добавь вариант N» или повторите явную замену.", [], False
    if not intent.place_requests:
        if "choose" not in intent.actions:
            return "Выберите номер заведения из списка; для предварительного сравнения уточните один поиск.", [], False
        index = (intent.number or (1 if len(previous) == 1 else 0)) - 1
        if not 0 <= index < len(previous):
            return "Укажите номер из последнего списка заведений.", [], False
        selection = previous[index]
        selected_task = task_key(selection)
        explicit_day = trip_context.day_number(trip, message, intent.day or selected_day)
        if explicit_day and explicit_day != selection["day"]:
            return "Варианты найдены для другого дня. Вернитесь к нему или повторите поиск.", [], False
        request = PlaceRequest.model_validate(selection["request"])
        if re.search(r"свободн\w* (?:врем|перерыв)", message, re.I) and not request.target:
            if not request.meal:
                return "Для какого приёма пищи выбрать перерыв: завтрака, обеда или ужина?", [], False
            request.free_slot = True
            current_slot, note = meal_slot(trip, selection["day"], request.meal, True)
            if note:
                return note, [], False
            selection = {**selection, "slot": current_slot}
        note, created_id = await apply_choice(
            session, trip, state["options"][index], request, selection["day"], selection["slot"], message
        )
        state["focus"] = created_id
        state["reference_ids"] = [state["focus"]]
        remaining = [
            (p, option)
            for p, option in zip(previous, state["options"], strict=True)
            if task_key(p) != selected_task
        ]
        state["place_tasks"] = [p for p in state.get("place_tasks", []) if task_key(p) != selected_task]
        state.pop("request_preview_pending", None)
        state.pop("recommended_option", None)
        state.update(
            last="places" if remaining else "focus",
            options=[p[1] for p in remaining],
            option_requests=[p[0] for p in remaining],
        )
        if remaining:
            note += "\nОстались варианты для другой части запроса (новая нумерация):\n" + "\n".join(
                f"{i}. {p[1]['title']}" for i, p in enumerate(remaining, 1)
            )
        return note, state["options"], True
    recommendation = None
    lines, options, mappings, tasks = [], [], [], []
    changed = False
    for request in intent.place_requests:
        request = request.model_copy(deep=True)
        current_day = trip_context.day_number(trip, "", request.day or day)
        from app.trip_advice import preferences

        prefs = preferences(trip)
        if request.meal == "lunch" and not request.target and request.duration_minutes is None:
            request.duration_minutes = prefs.get("lunch_minutes")
        label = f"День {current_day}"
        target = None
        if request.target:
            target, note = target_visit(trip, request.target, current_day, alternatives=request.action == "search")
            if note:
                lines.append(label + ": " + note)
                continue
            request.target = target.title
            if not request.kind and not request.query:
                request.kind = (
                    "еда"
                    if (target.data or {}).get("meal")
                    or (target.data or {}).get("category") in ("cafe", "food", "restaurant")
                    else (target.data or {}).get("place_type") or ""
                )
            label += f", замена «{target.title}»"
        elif request.meal:
            label += ", " + {"lunch": "обед", "dinner": "ужин", "breakfast": "завтрак"}[request.meal]
        slot, slot_note = (
            meal_slot(trip, current_day, request.meal, request.free_slot)
            if request.meal and not target
            else (None, None)
        )
        tasks.append(dict(request=request.model_dump(), day=current_day, slot=slot))
        if slot_note:
            lines.append(label + ": " + slot_note + " " + trip_answers.recovery("slot_missing"))
        search = Turn(
            actions=["places"],
            query=request.query,
            kind=request.kind,
            meal=request.meal,
            near=request.near or (target.title if target else ""),
            feature=request.feature,
            radius_km=request.radius_km,
            max_distance_km=request.max_distance_km,
            duration_minutes=request.duration_minutes,
            count=request.count,
            day=current_day,
        )
        found, reason, estimates, retry_note = await shortlist(
            session,
            trip,
            search,
            current_day,
            state.get("seen", []) if continuation else [],
            message,
            request=request,
            slot=slot,
        )
        if retry_note:
            lines.append(retry_note)
        if not found:
            lines.append(
                label + ": " + reason + " Условия поиска сохранены. "
                "Можно сменить категорию: «Лучше ресторан», или уточнить ориентир."
            )
            continue
        exact = [p for p in found if norm(p["title"]) == norm(request.query)] if request.query else []
        if request.action in ("replace", "add") and len(exact) == 1 and not slot_note:
            note, created_id = await apply_choice(session, trip, exact[0], request, current_day, slot, message)
            lines.append(note)
            state["focus"] = created_id
            state["reference_ids"] = [state["focus"]]
            changed = True
            tasks.pop()
            continue
        numbered, recommendation = describe(found, estimates, len(options))
        for place in found:
            options.append(place)
            mappings.append(dict(request=request.model_dump(), day=current_day, slot=slot))

        timing = (
            f" ({slot['start'] // 60:02d}:{slot['start'] % 60:02d}–{slot['end'] // 60:02d}:{slot['end'] % 60:02d})"
            if slot
            else ""
        )
        constraints = [request.kind, request.feature]
        if request.near:
            constraints.append("рядом с «" + request.near + "»")
        if request.max_distance_km is not None:
            constraints.append(f"не дальше {request.max_distance_km * 1000:.0f} м по прямой от ориентира")
        elif request.radius_km < 2.5:
            constraints.append(f"радиус {request.radius_km:g} км по прямой")
        if request.duration_minutes:
            constraints.append(f"посещение {request.duration_minutes} мин")
        label += timing + ". " + "; ".join(c for c in constraints if c)
        lines.append(label + ":\n" + "\n".join(numbered))
    state.update(last="places" if tasks else "focus", options=options, option_requests=mappings, place_tasks=tasks)
    state["seen"] = ((state.get("seen", []) if continuation else []) + [visit_search.key(p["title"]) for p in options])[
        -100:
    ]
    if tasks:
        r = tasks[0]["request"]
        state["places"] = Turn(
            actions=["places"],
            kind=r["kind"],
            query=r["query"],
            meal=r["meal"],
            count=r["count"],
            radius_km=r["radius_km"],
            max_distance_km=r.get("max_distance_km"),
            near=r["near"],
            feature=r["feature"],
            day=tasks[0]["day"],
            duration_minutes=r.get("duration_minutes"),
        ).model_dump()
    else:
        state.pop("places", None)
    state.pop("pending_place", None)
    state.pop("allow_after_food", None)
    state.pop("preview_pending", None)
    state.pop("request_preview_pending", None)
    state.pop("pending_search", None)
    state.pop("pending_visit_question", None)
    state.pop("recommended_option", None)
    if recommendation and len(intent.place_requests) == 1:
        state["recommended_option"] = recommendation
    if options:
        lines.append(
            "Укажите номер заведения: для замены оно займёт место прежнего, для обеда "
            "проверю размещение в перерыве перед сохранением."
        )
    return "\n".join(lines), options, changed


def explicit_choice(message):
    return bool(re.match(r"\s*(?:давай\s+|пожалуйста[, ]+)?(?:добавь|добавим|замени|заменим)\b", message, re.I))


def task_key(selection):
    request = selection["request"]
    return selection["day"], request.get("target", ""), request.get("meal"), request.get("free_slot", False)


async def shortlist(session, trip, search, day, seen, message, *, request=None, slot=None, allow_after_food=False):
    """At most two searches, each bounded by the validated result count."""
    found, reason = await visit_search.find(session, trip, search, day, seen, message)
    if search.query or "http" in message or (request and request.meal and not request.target and not slot):
        return found, reason, [], ""
    schedule = (trip.meta or {}).get("schedule") or {}
    current = next((d for d in schedule.get("days", []) if d["day"] == day), None)
    if not trip.items or not current:
        return found, reason, [], ""
    ids = {x.id for x in trip.items if x.day == day}
    if any(e.get("visit_id") is not None and e["visit_id"] not in ids for e in current["events"]):
        return found, reason, [], "Расписание расходится со списком мест. Обновите план для расчёта. "
    baseline = trip_answers.day_facts(current)["travel_minutes"]

    async def evaluate(places):
        estimates = []
        for place in places:
            try:
                if request:
                    op, candidate, data, _ = proposal(trip, place, request, day, slot)
                else:
                    op, data = None, None
                    candidate = visit_preview.candidate(place, search.duration_minutes)
                draft = route_edit._snapshot(trip)
                before = dict(
                    meta=trip.meta,
                    items=[dict(r, day=d, position=i) for d, rows in draft.items() for i, r in enumerate(rows)],
                )
                result = await asyncio.to_thread(
                    visit_preview.check,
                    trip,
                    before,
                    candidate,
                    day,
                    search.after,
                    operation=op,
                    visit_data=data,
                    slot=slot,
                    allow_after_food=allow_after_food,
                )
            except EditError as exc:
                result = dict(feasible=False, reason=str(exc))
            if baseline is not None and result["feasible"]:
                result["delta"] = result["travel_minutes"] - baseline
            estimates.append(result)
        return estimates

    estimates = await evaluate(found)
    if any(e["feasible"] for e in estimates) or (not found and not reason.startswith("Новых совпадений")):
        return found, reason, estimates, ""
    excluded = [*seen, *(visit_search.key(p["title"]) for p in found)]
    extra, _ = await visit_search.find(session, trip, search.model_copy(deep=True), day, excluded, message, retry=True)
    extra = [p for p in extra if visit_search.key(p["title"]) not in excluded]
    second = await evaluate(extra)
    if extra and (not found or any(e["feasible"] for e in second)):
        return extra, "", second, "Повторный поиск с теми же условиями дал новые варианты. "
    return found, reason, estimates, "Повторный поиск с теми же условиями не дал подходящих вариантов. "


def describe(places, estimates, offset=0):
    lines = []
    scores = []
    for i, place in enumerate(places):
        number = offset + i + 1
        line = f"{number}. {place['title']}"
        if estimates:
            e = estimates[i]
            if e["feasible"]:
                shifts = len(e["shifted"])
                line += f" · {e['start']}–{e['end']} · дорога за день ≈ {e['travel_minutes']} мин"
                if "delta" in e:
                    line += f" ({e['delta']:+d} мин к плану)"
                line += f" · сдвигов: {shifts}" if shifts else " · без сдвигов"
                scores.append(((shifts, e["travel_minutes"]), number))
            else:
                line += " · " + e.get("reason", "Размещение не подтверждено.")
        lines.append(line)
    scores.sort()
    best = None
    if scores and (len(scores) == 1 or scores[0][0] < scores[1][0]):
        best = scores[0][1]
        lines[best - offset - 1] += " · рекомендую"
    if estimates and not scores:
        lines.append(trip_answers.recovery(estimates[0].get("code"), offset + 1))
    return lines, best
