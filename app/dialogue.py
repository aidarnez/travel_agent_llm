"""Route a turn to typed tools. Only the transaction's verified outcome enters the chat."""

import asyncio
import re
from copy import deepcopy
from datetime import date, timedelta

from fastapi import HTTPException
from pydantic import ValidationError

from app import (
    booking_search,
    edit_context,
    place_requests,
    route_edit,
    route_status,
    trip_advice,
    trip_context,
    turn,
    visit_conversation,
    visit_preview,
    visit_search,
)
from app import dialogue_booking as offers
from app import workspace_versions as versions
from app.route_edit_data import EditError
from app.scheduling import service
from app.single_city import validate_city


def feasibility_question(text):
    return bool(
        re.search(r"\b(?:успе\w*|помест\w*|можно ли|получится ли)\b", text, re.I)
        and re.search(r"добав|зайти|посет|вариант|кофе|кафе|музей|ресторан", text, re.I)
    )


def question(text):
    from app.chat_consultation import schedule_answer
    from app.trip_answers import day_question

    if day_question(text) or schedule_answer({"days": []}, text) is not None:
        return True
    return bool(
        re.match(
            r"^(?:расскажи|покажи план|что по плану|почему|зачем|сколько времени|когда|"
            r"во сколько|что завтра|как долго|стоит ли|что будет|можно ли|если|что если)\b",
            text.strip(),
            re.I,
        )
    )


def applicable(body, trip, state):
    msg = body.message.strip()
    if body.preview_only or body.option_token or body.parameter_update or body.brief:
        return False
    if trip_advice.preference_command(msg) or place_requests.classify_requests(msg):
        return True
    if visit_conversation.classify(msg, state):
        return True
    if feasibility_question(msg):
        return True
    if question(msg) or re.search(r"в идеи\b", msg, re.I):
        return False
    if not trip.items or state.get("last") or state.get("pending"):
        return True
    return bool(
        re.search(
            r"билет|отел|гостиниц|жиль|поезд\b|рейс|авиа|проживан|найди|подбер|подбир|"
            r"добав|кофе|кафе|ресторан|https?://|конфликт|расписан|час[аы] работы|"
            r"насыщ|спокойн|темп|разгруз|бюджет|измен.*дат|убери последнее",
            msg,
            re.I,
        )
    )


def brief_patch(trip, intent, message):
    old = trip.meta.get("brief") or {}
    patch = {}
    if not trip.destination and intent.destination:
        patch["destination"] = intent.destination
    if intent.origin and not old.get("origin") or intent.origin and intent.origin.casefold() in message.casefold():
        patch["origin"] = intent.origin
    if intent.travelers:
        patch["travelers"] = intent.travelers
    if intent.budget and re.search(r"бюджет|всего|на поездку", message, re.I):
        patch["budget"] = str(intent.budget)
    if re.search(r"сво\w+ ходом", message, re.I):
        patch["transport"] = "своим ходом"
    if not trip.items:
        if intent.days:
            patch["days"] = intent.days
        if intent.interests:
            patch["interests"] = [s[:60] for s in intent.interests]
        if intent.pace:
            patch["pace"] = intent.pace
    dated = turn.interval(message, patch.get("days") or old.get("days"))
    if dated:
        patch.update(dated)
    return patch


async def place_action(session, trip, before, intent, state, day, msg, cards):
    if re.search(r"свободн\w* (?:врем|перерыв)", msg, re.I):
        return "Уточните приём пищи и день, например: «Найди кафе на обед в свободный перерыв».", False
    actions = intent.actions
    explicit_add = place_requests.explicit_choice(msg)
    allow_after_food = visit_preview.explicit_after_food(msg, trip, day) or state.get("allow_after_food", False)
    preview = "preview" in actions or (
        state.get("preview_pending", False) and bool(set(actions) & {"choose", "add"}) and not explicit_add
    )
    if preview and not (intent.kind or intent.query):
        actions = ["choose"]
    if state.get("last") == "places" and (
        "choose" in actions or "add" in actions and not (intent.kind or intent.query)
    ):
        prior = state.get("places") or {}
        if not intent.after:
            intent.after = prior.get("after", "")
        if intent.duration_minutes is None:
            intent.duration_minutes = prior.get("duration_minutes")
        actions = ["choose"]
    if "more" in actions or not (intent.kind or intent.query) and state.get("places") and "add" in actions:
        if "more" in actions:
            extra = {"count": intent.count} if "count" in intent.model_fields_set else {}
            intent = turn.Turn.model_validate({**(state.get("places") or {}), **extra})
            actions = ["places"]
        else:
            actions = ["choose"]
    if set(actions) & {"places", "add", "refine_places"} or preview and (intent.kind or intent.query):
        intent, clarification = visit_conversation.prepare_search(trip, intent, state, day, msg)
        if clarification:
            return clarification, False
        if "refine_places" in actions:
            actions = ["places"]
    selected = state.get("pending_place") if intent.end and "move" in actions else None
    if selected:
        actions = []
    if "places" in actions or "add" in actions or preview and (intent.kind or intent.query):
        if not (intent.query or intent.kind or "http" in msg):
            return "Какое место или категорию найти?", False
        state.pop("pending_place", None)
        state.pop("recommended_option", None)
        state.pop("option_requests", None)
        state.pop("place_tasks", None)
        state.pop("request_preview_pending", None)
        state.pop("pending_visit_question", None)
        allow_after_food = visit_preview.explicit_after_food(msg, trip, day)
        state["allow_after_food"] = allow_after_food
        state["places"] = intent.model_dump()
        if actions == ["places"] and not preview and intent.kind and not intent.query:
            found, reason, estimates, retry_note = await place_requests.shortlist(
                session, trip, intent, day, state.get("seen", []), msg, allow_after_food=allow_after_food
            )
        else:
            estimates, retry_note = [], ""
            found, reason = await visit_search.find(session, trip, intent, day, state.get("seen", []), msg)
        state.update(last="places", day=day, options=found)
        state["preview_pending"] = preview
        state["seen"] = (state.get("seen", []) + [visit_search.key(p["title"]) for p in found])[-100:]
        if not found:
            if intent.radius_km < 2.5:
                reason += f" В радиусе {intent.radius_km:g} км по прямой новых вариантов не найдено."
            return retry_note + reason, False
        if (
            "add" not in actions
            and not preview
            or preview
            and len(found) > 1
            or len(found) > 1
            and intent.query
            and (
                visit_search.key(intent.query) != visit_search.key(found[0]["title"])
                or visit_search.key(found[0]["title"]) == visit_search.key(found[1]["title"])
            )
        ):
            cards.extend(found)
            heading = (
                f"Варианты в радиусе {intent.radius_km:g} км по прямой от ориентира. "
                if intent.radius_km < 2.5
                else "Варианты по маршруту. "
            )
            lines, best = place_requests.describe(found, estimates)
            if best:
                state["recommended_option"] = best
            return retry_note + heading + "\n".join(lines), False
        selected = found[0]
        cards.extend(found[1:])
    elif "choose" in actions and state.get("last") == "places":
        options = state.get("options", [])
        number = intent.number or (1 if len(options) == 1 else 0)
        if not options:
            return "Нет новых подтверждённых мест для выбора. Можно расширить район поиска.", False
        if not 1 <= number <= len(options):
            return "Какой номер из последнего списка добавить?", False
        selected = options[number - 1]
    if selected:
        if not visit_search.visitable(selected):
            return "Не удалось подтвердить место.", False
        selected = visit_preview.candidate(selected, intent.duration_minutes)
        state["pending_place"] = selected
        state["places"] = {
            **(state.get("places") or {}),
            "after": intent.after,
            "duration_minutes": intent.duration_minutes,
        }
        if preview:
            result = await asyncio.to_thread(
                visit_preview.check, trip, before, selected, day, intent.after, allow_after_food=allow_after_food
            )
            state.pop("recommended_option", None)
            state.update(last="places", options=[selected], day=day, preview_pending=True)
            cards[:] = [selected]
            return result["reply"], False
        try:
            op = visit_preview.addition(trip, selected, day, intent.after)
        except trip_context.ContextError as exc:
            raise EditError(str(exc)) from exc
    elif preview:
        return "Какое место проверить? Назовите его или выберите номер из последнего списка.", False
    else:
        focused = next((x for x in trip.items if x.id == state.get("focus")), None)
        if not focused:
            return "Какое именно место изменить?", False
        if "move" in actions and "завтра" in msg.lower():
            if not trip.start_date:
                return "На какой день поездки перенести место?", False
            day = (date.today() - trip.start_date).days + 2
        op = dict(action="remove" if "remove" in actions else "move", item_id=focused.id)
        if op["action"] == "move":
            op["day"] = day
    agent, changed = await route_edit.apply_operations(
        session, trip, [op], message=msg, catalog=[selected] if selected else []
    )
    if not changed:
        return agent.output.reply, False
    saved = await service.recalculate(session, trip, before, only_day=agent.edited_days, edit_ops=agent.edit_operations)
    saved = await versions.reload_trip(session, saved.id)
    from app.routers.trips import edit_conflict

    if not edit_context.verify(saved, before, agent.edit_operations) or edit_conflict(before, saved, agent.edited_days):
        raise EditError("Не удалось безопасно разместить визит. Сохранил прежний маршрут.")
    focus = op.get("created_id", op.get("item_id"))
    row = next((x for x in saved.items if x.id == focus), None)
    if selected and op["action"] == "add":
        events = next((d["events"] for d in saved.meta.get("schedule", {}).get("days", []) if d["day"] == day), [])
        visit_preview.check_coffee_sequence(events, focus, selected, before["items"], allowed=allow_after_food)
    if row and (
        row.start_time is None
        or intent.end
        and any(x.day == day and x.start_time and x.start_time > row.start_time for x in saved.items)
    ):
        raise EditError("Для визита нет подходящего времени в конце дня. Маршрут сохранён.")
    if row and op.get("after_id"):
        anchor = next((x for x in saved.items if x.id == op["after_id"]), None)
        if not anchor or not anchor.start_time or not row.start_time or row.start_time <= anchor.start_time:
            raise EditError("Не удалось разместить посещение после выбранного места. Маршрут сохранён.")
    state.update(focus=focus, day=day, last="focus")
    state.pop("preview_pending", None)
    state.pop("pending_place", None)
    state.pop("recommended_option", None)
    state.pop("allow_after_food", None)
    if row:
        if op["action"] == "add":
            from app.trip_answers import change_receipt

            return change_receipt(saved, before, row), True
        return f"«{row.title}» в программе дня {row.day} в {row.start_time:%H:%M}.", True
    return agent.output.reply, True


async def handle(session, user, trip, body, history):
    """Return (response, form) or pass through to the existing editor and question handler."""
    from app.routers import chat as api

    msg = body.message
    state = deepcopy(trip.meta.get("_dialog") or {})
    if not applicable(body, trip, state):
        return None, None
    if trip.items and re.fullmatch(r"(?:собери|покажи) план[.! ]*", msg.strip(), re.I):
        return await api._save_consultation(session, trip, user.id, msg, route_status.summary(trip), []), None
    rev = service.revision(trip)
    parse_state = {**state, **({"day": body.selected_day} if body.selected_day else {})}
    preference = trip_advice.preference_command(msg)
    intent = turn.Turn(actions=["parameters"]) if preference else await turn.interpret(msg, trip, history, parse_state)
    intent = place_requests.normalize_intent(intent, msg, state)
    if feasibility_question(msg) or "preview" in intent.actions:
        intent.actions = ["preview"]
    for read_action in ("visit_question", "compare_places", "refine_places"):
        if read_action in intent.actions:
            intent.actions = [read_action]
            # A read-only turn must never execute a nested add/replace from model output.
            intent.place_requests = []
            break
    actions = intent.actions
    if state.get("pending") and re.fullmatch(r"[\d\s.\-–а-яё]+", msg, re.I):
        try:
            if turn.interval(msg, (trip.meta.get("brief") or {}).get("days")):
                actions[:] = list(dict.fromkeys([*state["pending"], *actions]))
        except ValueError:
            return await api._save_consultation(session, trip, user.id, msg, "Уточните даты и год поездки.", []), None
    if not actions or actions in (["editor"], ["question"]):
        return None, None
    distance_request = actions == ["refine_places"] and intent.not_farther
    if not preference and not distance_request and re.search(
        r"^не\s|^почему|^как (?:мне|бы)|^расскажи", msg.strip(), re.I
    ):
        return None, None
    if body.trip_id:
        await api._lock_active_chat_trip(session, user.id, trip.id)
        trip = await versions.reload_trip(session, trip.id)
        api.check_revision(trip, body.expected_revision)
        if service.revision(trip) != rev or state != (trip.meta.get("_dialog") or {}):
            raise HTTPException(409, "Диалог изменился. Обновите поездку.")

    async def reply(text, cards=None, changed=False):
        await session.flush()
        return await api._save_consultation(session, trip, user.id, msg, text, cards or [], changed=changed), None

    if preference:
        note = trip_advice.update(state, preference)
        trip.meta = {**trip.meta, "_dialog": state}
        return await reply(note)
    before_id = trip.id
    before = versions.snapshot(trip)
    if state.get("revision") and state["revision"] != rev:
        if any(
            k in actions for k in ("choose", "move", "remove", "more", "preview", "compare_places", "refine_places")
        ):
            return await reply("Маршрут изменился. Какое место или предложение выбрать сейчас?")
        state = {"preferences": state.get("preferences", {})}
    if intent.place_requests or (
        (state.get("option_requests") or state.get("place_tasks"))
        and set(actions) & {"choose", "preview", "more", "refine_places", "compare_places"}
    ):
        previous_state = deepcopy(state)
        try:
            async with session.begin_nested():
                note, cards, changed = await place_requests.handle(session, trip, intent, state, body.selected_day, msg)
        except (EditError, trip_context.ContextError) as exc:
            trip = await versions.reload_trip(session, before_id)
            state = previous_state
            from app.trip_answers import recovery

            return await reply(
                str(exc)
                + " Изменения этого запроса не сохранены. "
                + recovery(getattr(exc, "code", "schedule_conflict"), intent.number)
            )
        if changed:
            versions.remember(trip, before)
        state["revision"] = service.revision(trip)
        trip.meta = {**trip.meta, "_dialog": state}
        return await reply(note, cards, changed)
    if set(actions) & {"visit_question", "compare_places"}:
        try:
            day = trip_context.day_number(trip, msg, intent.day or body.selected_day or state.get("day") or 1)
            if "visit_question" in actions:
                note = visit_conversation.answer_visit(trip, intent, state, day)
            else:
                note = await visit_conversation.compare(trip, before, intent, state, day)
        except trip_context.ContextError as exc:
            return await reply(str(exc))
        state["revision"] = rev
        trip.meta = {**trip.meta, "_dialog": state}
        return await reply(note)
    if (
        (state.get("last") == "focus" or state.get("pending_place"))
        and intent.end
        and intent.day
        and not intent.query
        and not intent.kind
    ):
        actions[:] = ["move"]
    if actions == ["choose"] and state.get("last") == "focus" and (intent.end or intent.day):
        actions[:] = ["move"]
    if actions == ["choose"] and state.get("last") == "repair":
        actions[:] = ["repair"]
    if "check" in actions and len(actions) == 1:
        return await reply(
            (route_status.status(trip) or "В сохранённом расписании нет явных конфликтов.")
            + " Проверены заданные интервалы. Фактические часы работы всех мест не подтверждены."
        )
    try:
        patch = {} if set(actions) & {"preview", "refine_places"} else brief_patch(trip, intent, msg)
    except ValueError as exc:
        return await reply(str(exc) if " " in str(exc) and str(exc)[0].isupper() else "Уточните даты и год поездки.")
    if not trip.items and "plan" in actions and not set(actions).intersection(offers.KINDS):
        form = {**(trip.meta.get("brief") or {}), **patch}
        if form.get("destination") and form.get("days"):
            if api.outside_city(form["destination"], form.get("country"), form.get("region")):
                trip.meta = {**trip.meta, "brief": {k: v for k, v in form.items() if k != "destination"}}
                return await reply(
                    "Какой город или курорт взять за основу маршрута? Сохраню продолжительность поездки."
                )
            return None, form
        return None, None
    if "plan" in actions and trip.items and len(actions) == 1:
        return None, None
    old = trip.meta.get("brief") or {}
    if patch.get("days") and trip.items and old.get("days") and patch["days"] != old["days"]:
        return await reply("Длительность изменится. Сначала уточните, сколько дней сохранить в программе.")
    if (
        patch.get("start_date")
        and (trip.meta.get("hotel_choice") or trip.meta.get("ticket_choice"))
        and patch["start_date"] != str(trip.start_date)
    ):
        return await reply("Для переноса дат нужно уточнить, что делать с выбранными билетами и жильём.")
    if patch.get("destination") and api.outside_city(patch["destination"]):
        return await reply(
            "В каком городе или курорте планируете остановиться? От него рассчитаю поездки по окрестностям."
        )
    if patch.get("destination"):
        trip.destination = trip.title = patch["destination"]
        validate_city(trip.destination, None, None)
    if not trip.destination:
        return await reply("В каком городе планируем поездку?")
    if patch.get("start_date"):
        trip.start_date = date.fromisoformat(patch["start_date"])
        trip.end_date = date.fromisoformat(patch["end_date"]) if patch.get("end_date") else None
    if patch:
        trip.meta = {**trip.meta, "brief": {**old, **patch}}
    # A request to extend the trip can name a day that does not exist yet.
    day = None
    if set(actions) & {"add", "places", "move", "remove", "preview", "refine_places", "more", "choose"}:
        try:
            day = trip_context.day_number(trip, msg, intent.day or body.selected_day or state.get("day") or 1)
        except trip_context.ContextError as exc:
            return await reply(str(exc))
    lines = []
    cards = []
    blocks = {}
    changed = False
    queries = [a for a in actions if a in offers.KINDS]
    if "more" in actions and state.get("last") in offers.KINDS:
        queries = [state["last"]]
    if state.get("pending") and (patch.get("start_date") or patch.get("origin")):
        queries = list(dict.fromkeys([*state["pending"], *queries]))
    if "entry" in actions:
        lines.append("Для входных билетов нет подтверждённой выдачи. Уточните площадку и дату посещения.")
    if queries:
        try:
            settings = offers.constraints(trip, intent, state)
        except (ValueError, ValidationError):
            return await reply("Уточните временной интервал или сумму.")
        brief = booking_search.trip_brief(trip, user.preferences)
        state["pending"] = []
        results = await asyncio.gather(
            *(
                offers.search(
                    brief,
                    k,
                    settings,
                    state.get("hotel", ""),
                    state.get("seen_offers", {}).get(k, []) if "more" in actions else [],
                )
                for k in queries
            )
        )
        for kind, (block, note) in zip(queries, results, strict=False):
            lines.append(offers.LABEL[kind] + " · " + note)
            state["last"] = kind
            ids = [x["id"] for x in block["items"]] if block else []
            state.setdefault("shown", {})[kind] = ids
            seen = state.setdefault("seen_offers", {})
            seen[kind] = (seen.get(kind, []) + ids)[-100:]
            if block:
                blocks[kind] = block
            elif not brief.get("start_date") or kind != "hotel" and not brief.get("origin"):
                state["pending"].append(kind)
            if kind == "hotel":
                trip.meta = {**trip.meta, "hotels": block or {}}
            else:
                trip.meta = {**trip.meta, "tickets": {**(trip.meta.get("tickets") or {}), kind: block or {}}}
        if state["pending"]:
            lines.append("Какие даты поездки?" if not brief.get("start_date") else "Из какого города выезжаете?")
    chosen = None
    if "choose" in actions and state.get("last") in offers.KINDS and not queries:
        kind = state["last"]
        if not state.get("shown", {}).get(kind):
            return await reply("Нет подтверждённых вариантов для выбора. Можно повторить поиск.")
        if not intent.number and len(state.get("shown", {}).get(kind, [])) != 1:
            return await reply("Какой номер выбрать из последней выдачи?")
        try:
            chosen = offers.choose(trip, kind, intent.number or 1, state)
        except ValueError as exc:
            return await reply(str(exc))
    resize = "extend" in actions
    pace = intent.pace if "pace" in actions else None
    if resize:
        days = int(old.get("days") or max((i.day for i in trip.items), default=1)) + 1
        if days > 60 or trip.meta.get("hotel_choice") or trip.meta.get("ticket_choice"):
            return await reply("Продлить поездку без изменения выбранных дат не получается. Проверьте билеты и отель.")
        patch["days"] = days
        if trip.start_date:
            trip.end_date = trip.start_date + timedelta(days=days - 1)
            patch["end_date"] = trip.end_date.isoformat()
        trip.meta = {k: v for k, v in trip.meta.items() if k not in ("hotels", "tickets")}
    if pace:
        patch["pace"] = pace
    if patch:
        trip.meta = {**trip.meta, "brief": {**old, **patch}}
    if resize or pace or "repair" in actions or chosen or patch.get("start_date") and trip.items:
        mode = "optimize_trip" if resize or pace or "repair" in actions and not intent.day else "reschedule"
        scope = intent.day if "repair" in actions and mode == "reschedule" and not chosen else None
        trip = await service.recalculate(session, trip, before, mode=mode, only_day=scope)
        trip = await versions.reload_trip(session, trip.id)
        if {x.id for x in trip.items} != {x["id"] for x in before["items"]}:
            raise HTTPException(409, "Не удалось сохранить все места.")
        if chosen:
            saved = trip.meta.get("hotel_choice") if kind == "hotel" else trip.meta["ticket_choice"].get(kind)
            if not saved or saved.get("id") != chosen:
                raise HTTPException(409, "Выбор не сохранился.")
            lines.append(
                "Выбран вариант «"
                + str(saved.get("name") or saved.get("number") or chosen)
                + "». Бронирование не выполнялось."
            )
        schedule = trip.meta.get("schedule") or {}
        if resize and len(schedule.get("days", [])) != days:
            raise HTTPException(409, "Дополнительный день не сохранился.")
        counts = [sum(e.get("visit_id") is not None for e in d["events"]) for d in schedule.get("days", [])]
        changed = versions.snapshot(trip) != before
        lines.append(
            ("Расписание пересчитано. " if changed else "Расписание прежнее. ")
            + "Визитов по дням — "
            + ", ".join(map(str, counts))
            + ". "
            + route_status.status(trip)
        )
        if resize:
            state.update(last="repair")
    if "parameters" in actions and patch or patch.get("start_date"):
        b = trip.meta["brief"]
        lines.append(
            "Параметры поездки. " + " · ".join(str(b[k]) for k in ("start_date", "end_date", "budget") if b.get(k))
        )
    if "check" in actions:
        lines.append(route_status.status(trip) or "Часы работы всех мест не подтверждены.")
    if "editor" in actions or "plan" in actions:
        lines.append("Сборку нового маршрута нужно запросить отдельно.")
    if set(actions) & {"add", "places", "move", "remove", "preview", "refine_places"} or (
        not queries and not chosen and set(actions) & {"more", "choose"}
    ):
        if state.get("last") == "focus" and "choose" in actions:
            row = next((i for i in trip.items if i.id == state.get("focus")), None)
            if row:
                return await reply(f"«{row.title}» уже в программе дня {row.day}. Второй раз не добавляю.")
        try:
            async with session.begin_nested():
                trip = await versions.reload_trip(session, trip.id)
                note, applied = await place_action(
                    session, trip, versions.snapshot(trip), intent, state, day, msg, cards
                )
                lines.append(note)
                changed |= applied
        except EditError as exc:
            trip = await versions.reload_trip(session, before_id)
            if candidate := state.get("pending_place"):
                cards[:] = [candidate]
                state.update(last="places", options=cards)
                lines.append(f"Нашёл «{candidate['title']}», но не добавил. {exc}")
            else:
                lines.append(str(exc))
    if not lines:
        return None, None
    if not changed and patch:
        trip = await versions.reload_trip(session, trip.id)
        changed = versions.snapshot(trip) != before
    state["revision"] = service.revision(trip)
    trip.meta = {**trip.meta, "_dialog": state}
    result, _ = await reply("\n".join(lines), cards, changed)
    result.hotels = blocks.pop("hotel", None)
    result.tickets = blocks or None
    return result, None
