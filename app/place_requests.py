"""Bounded compound place requests, using the existing search and edit scheduler."""

import asyncio
import re
from copy import deepcopy
from difflib import SequenceMatcher

from app import edit_context, route_edit, trip_context, visit_preview, visit_search
from app import workspace_versions as versions
from app.route_edit_data import EditError
from app.route_template_data import norm
from app.scheduling import service


def classify_requests(message):
    from app.turn import PlaceRequest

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
            if not meal or not re.match(r"^(?:найди|найдем|найдём|подбери|добавь|добавим)\b", part, re.I):
                return None
            # Only these bounded phrases bypass the model; retain other constraints there.
            if not re.fullmatch(
                r"(?:найди|найдем|подбери|добавь|добавим)\s+(?:еще\s+)?"
                r"(?:(?:место|заведение|кафе|ресторан)\s+)?(?:(?:на|для)\s+)?"
                r"(?:обед[ау]?|ужин[ау]?|завтрак[ау]?)(?:,?\s*в расписании)?"
                r"(?:,?\s*(?:во время свободного перерыва|в свободный перерыв))?",
                norm(part),
            ):
                return None
            category = "кафе" if re.search(r"кафе|кофейн", part, re.I) else "еда"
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
            raise EditError(note or "Перерыв изменился. Повторите поиск для этого дня.")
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
    visit_data = {}
    if meal:
        visit_data = {
            k: original_data[k]
            for k in ("meal", "duration_min", "preferred_time", "slot_start", "hybrid_role")
            if k in original_data
        }
        visit_data.update(meal=meal, category="food")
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
            raise EditError(
                "Обед с дорогой не помещается в выбранный перерыв без сдвига других посещений. "
                "Выберите заведение ближе или другой перерыв."
            )
    note = (
        f"Заменил «{row.title}» на «{added.title}»" if row else f"Добавил «{added.title}»"
    ) + f" в день {day}, {added.start_time:%H:%M}."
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
    if not intent.place_requests and set(intent.actions) & {"preview", "compare_places"}:
        numbers = (
            intent.option_numbers if "compare_places" in intent.actions else ([intent.number] if intent.number else [])
        )
        numbers = numbers or (
            list(range(1, len(previous) + 1))
            if "compare_places" in intent.actions
            else ([1] if len(previous) == 1 else [])
        )
        if not numbers or any(not 1 <= n <= len(previous) for n in numbers):
            return "Укажите номера из последнего списка заведений.", [], False
        lines = []
        for number in numbers[:5]:
            selection = previous[number - 1]
            request = PlaceRequest.model_validate(selection["request"])
            op, candidate, data, target = proposal(
                trip, state["options"][number - 1], request, selection["day"], selection["slot"]
            )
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
            lines.append(f"{number}. " + result["reply"])
        state["request_preview_pending"] = True
        return "\n".join(lines), [], False
    continuation = False
    if not intent.place_requests and set(intent.actions) & {"more", "refine_places"}:
        groups = {(str(p["request"]), p["day"]) for p in previous}
        if len(groups) != 1:
            return "Уточните, какие варианты продолжить искать: для обеда или для замены заведения.", [], False
        prior = previous[0]
        request = PlaceRequest.model_validate(prior["request"])
        if "kind" in intent.model_fields_set and intent.kind:
            request.kind = intent.kind
            request.query = request.feature = ""
        if intent.closer:
            request.radius_km = max(0.1, request.radius_km / 2)
        if "count" in intent.model_fields_set:
            request.count = intent.count
        request.action = "search"
        request.day = prior["day"]
        intent.place_requests = [request]
        continuation = True
    if (
        not intent.place_requests
        and state.get("request_preview_pending")
        and "choose" in intent.actions
        and not re.match(r"\s*(?:добавь|замени)\b", message, re.I)
    ):
        return "После проверки для сохранения напишите «Добавь вариант N» или повторите явную замену.", [], False
    if not intent.place_requests:
        if "choose" not in intent.actions:
            return "Выберите номер заведения из списка; для предварительного сравнения уточните один поиск.", [], False
        index = (intent.number or (1 if len(previous) == 1 else 0)) - 1
        if not 0 <= index < len(previous):
            return "Укажите номер из последнего списка заведений.", [], False
        selection = previous[index]
        explicit_day = trip_context.day_number(trip, message, intent.day or selected_day)
        if explicit_day and explicit_day != selection["day"]:
            return "Варианты найдены для другого дня. Вернитесь к нему или повторите поиск.", [], False
        request = PlaceRequest.model_validate(selection["request"])
        note, created_id = await apply_choice(
            session, trip, state["options"][index], request, selection["day"], selection["slot"], message
        )
        state["focus"] = created_id
        state["reference_ids"] = [state["focus"]]
        remaining = [
            (p, option)
            for p, option in zip(previous, state["options"], strict=True)
            if (p["request"], p["day"]) != (selection["request"], selection["day"])
        ]
        state.pop("request_preview_pending", None)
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
    lines, options, mappings = [], [], []
    changed = False
    for request in intent.place_requests:
        request = request.model_copy(deep=True)
        current_day = trip_context.day_number(trip, "", request.day or day)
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
        if slot_note:
            lines.append(label + ": " + slot_note)
        search = Turn(
            actions=["places"],
            query=request.query,
            kind=request.kind,
            meal=request.meal,
            near=request.near or (target.title if target else ""),
            feature=request.feature,
            radius_km=request.radius_km,
            count=request.count,
            day=current_day,
        )
        found, reason = await visit_search.find(
            session, trip, search, current_day, state.get("seen", []) if continuation else [], message
        )
        if not found:
            lines.append(label + ": " + reason)
            continue
        exact = [p for p in found if norm(p["title"]) == norm(request.query)] if request.query else []
        if request.action in ("replace", "add") and len(exact) == 1 and not slot_note:
            note, created_id = await apply_choice(session, trip, exact[0], request, current_day, slot, message)
            lines.append(note)
            state["focus"] = created_id
            state["reference_ids"] = [state["focus"]]
            changed = True
            continue
        numbered = []
        for place in found:
            options.append(place)
            mappings.append(dict(request=request.model_dump(), day=current_day, slot=slot))
            numbered.append(f"{len(options)}. {place['title']}")
        timing = (
            f" ({slot['start'] // 60:02d}:{slot['start'] % 60:02d}–{slot['end'] // 60:02d}:{slot['end'] % 60:02d})"
            if slot
            else ""
        )
        lines.append(label + timing + ":\n" + "\n".join(numbered))
    state.update(last="places" if options else "focus", options=options, option_requests=mappings)
    state["seen"] = ((state.get("seen", []) if continuation else []) + [visit_search.key(p["title"]) for p in options])[
        -100:
    ]
    if mappings:
        r = mappings[0]["request"]
        state["places"] = Turn(
            actions=["places"],
            kind=r["kind"],
            query=r["query"],
            meal=r["meal"],
            count=r["count"],
            radius_km=r["radius_km"],
        ).model_dump()
    else:
        state.pop("places", None)
    state.pop("preview_pending", None)
    state.pop("request_preview_pending", None)
    state.pop("pending_search", None)
    if options:
        lines.append(
            "Укажите номер заведения: для замены оно займёт место прежнего, для обеда "
            "проверю размещение в перерыве перед сохранением."
        )
    return "\n".join(lines), options, changed
