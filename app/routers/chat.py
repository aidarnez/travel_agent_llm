import asyncio
import json
import re
import time
from datetime import date, timedelta
from datetime import time as local_time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from app import (
    booking_options,
    booking_search,
    chat_receipts,
    edit_context,
    edit_options,
    llm_obs,
    orchestrator,
    perf,
    prefetch,
    route_status,
    semantic_edit,
)
from app import workspace_versions as versions
from app.agent import EmptyPlanError, apply_plan, pick_hotels, pick_tickets, session_trip_items, trip_stage
from app.booking_filters import BookingFilters, filter_patch
from app.chat_consultation import answer_question, chat_intent
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.llm import LLMError, complete_json
from app.models import ChatMessage, Trip, TripItem, User
from app.route_edit_data import EditError
from app.routers.favorites import favorites_for
from app.routers.trips import (
    BreakChange,
    OptimizeRequest,
    Parameters,
    ScheduleSettings,
    check_revision,
    edit_conflict,
    optimize_itinerary,
    remove_choice,
    restore_previous,
    update_break,
    update_parameters,
    update_schedule_settings,
)
from app.scheduling import service as scheduler
from app.scheduling.config import MAX_SELECTED_PLACES
from app.schemas import TripDetail
from app.single_city import CITY_HINT, multi_stop_request, outside_city, validate_city, visible_trip
from app.trip_appearance import present_trip

router = APIRouter(prefix="/chat", tags=["chat"])


class ChatRequest(BaseModel):
    request_id: UUID | None = None
    message: str = Field(min_length=1, max_length=4000)
    # Если передан — агент продолжает диалог про эту поездку и может править её маршрут
    trip_id: int | None = None
    # Параметры из анкеты «Новая поездка» (куда, откуда, даты, кто едет, бюджет…) — сразу в бриф
    brief: dict | None = None
    # Explicitly confirmed rebuild from the trip parameter editor.
    parameter_update: bool = False
    preview_only: bool = False
    option_token: str | None = Field(default=None, max_length=64)
    selected_day: int | None = Field(default=None, ge=1, le=60)
    expected_revision: str | None = Field(default=None, min_length=1, max_length=64)


# Какие поля анкеты принимаем в бриф (остальное игнорируем)
_FORM_FIELDS = {
    "destination": str,
    "country": str,
    "region": str,
    "origin": str,
    "start_date": str,
    "end_date": str,
    "days": int,
    "travelers": int,
    "place_ids": list,
    "companions": str,
    "budget": str,
    "interests": list,
    "pace": str,
    "accommodation": str,
    "transport": str,
    "notes": str,
}


def _clean_form(brief: dict | None) -> dict:
    out: dict = {}
    for key, kind in _FORM_FIELDS.items():
        value = (brief or {}).get(key)
        if value in (None, "", []):
            continue
        try:
            if kind is int:
                value = max(1, min(int(value), 60))
            elif key == "place_ids":
                if not isinstance(value, list) or len(value) > MAX_SELECTED_PLACES:
                    raise HTTPException(422, f"Выберите до {MAX_SELECTED_PLACES} мест.")
                value = list(dict.fromkeys(str(x)[:60] for x in value))
            elif kind is list:
                value = [str(x)[:60] for x in value[:15]] if isinstance(value, list) else None
            else:
                value = str(value).strip()[:300]
        except (TypeError, ValueError):
            continue
        if value not in (None, "", []):
            out[key] = value
    return out


class ChatResponse(BaseModel):
    edit_options: list[dict] = Field(default_factory=list)
    reply: str
    places: list[dict] = Field(default_factory=list)
    sources: list[dict] = Field(default_factory=list)
    trip: TripDetail | None = None  # поездка, о которой идёт диалог (создаётся с первого сообщения)
    stage: str = "discovery"  # discovery | ideas | transport | lodging | planned
    plan_ready: bool = False  # в этом ответе собран или изменён итоговый маршрут
    quick_replies: list[str] = []  # варианты ответа кнопками
    hotels: dict | None = None  # реальные отели Туту, если агент их искал в этом ответе
    tickets: dict | None = None  # реальные билеты Туту, найденные в этом ответе: {"outbound": {...}, "return": {...}}


class ChatMessageOut(BaseModel):
    edit_options: list[dict] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)

    role: str
    content: str
    trip_id: int | None
    places: list[dict] = Field(default_factory=list)
    sources: list[dict] = Field(default_factory=list)


async def _load_trip(session: SessionDep, user_id: int, trip_id: int) -> Trip:
    trip = await session.scalar(
        select(Trip)
        .where(Trip.id == trip_id, Trip.user_id == user_id, Trip.deleted_at.is_(None))
        .options(selectinload(Trip.items))
    )
    if trip is None or not visible_trip(trip):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
    return trip


async def _lock_active_chat_trip(session: SessionDep, user_id: int, trip_id: int, *, fresh=None) -> None:
    # A reply can arrive after a long provider call. Check again before persisting it.
    with session.no_autoflush:
        active_id = await session.scalar(
            select(Trip.id)
            .where(Trip.id == trip_id, Trip.user_id == user_id, Trip.deleted_at.is_(None))
            .with_for_update()
        )
    if active_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trip not found")
    if fresh is not None:
        await session.refresh(fresh, attribute_names=["meta", "updated_at"])


async def _history(session: SessionDep, user_id: int, trip_id: int | None, limit: int) -> list[ChatMessage]:
    query = select(ChatMessage).where(ChatMessage.user_id == user_id)
    query = query.where(ChatMessage.trip_id == trip_id if trip_id else ChatMessage.trip_id.is_(None))
    rows = (await session.scalars(query.order_by(ChatMessage.id.desc()).limit(limit))).all()
    return list(reversed(rows))


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


class DestinationRequest(BaseModel):
    days: int = Field(ge=1, le=60)
    start_date: date | None = None
    interests: list[str] = Field(default_factory=list, max_length=15)
    notes: str = Field(default="", max_length=600)
    budget: str = Field(default="", max_length=100)


class DestinationIdea(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=300)


class DestinationIdeas(BaseModel):
    items: list[DestinationIdea] = Field(default_factory=list, max_length=6)


@router.post("/destinations", response_model=DestinationIdeas)
async def suggest_destinations(body: DestinationRequest, user: CurrentUser):
    """Suggest destinations without starting or modifying a trip."""
    context = {**body.model_dump(mode="json"), "preferences": user.preferences or {}}
    try:
        raw = await complete_json(
            [
                {
                    "role": "system",
                    "content": "Предложи 4–6 реальных городов на выбор. Каждый вариант — один город. Учитывай "
                    "длительность, сезон (если даты известны), интересы и пожелания. Не выдумывай цены, "
                    "визовые правила или наличие билетов. JSON: {items: [{name: название направления, "
                    "description: кратко почему подходит}]}. Отвечай по-русски.",
                },
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            max_tokens=1000,
            label="destinations",
        )
        return DestinationIdeas.model_validate(raw)
    except (LLMError, ValueError) as exc:
        raise HTTPException(502, "Не удалось подобрать направления. Попробуйте ещё раз.") from exc


class PlanningMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class PlanningRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1200)
    history: list[PlanningMessage] = Field(default_factory=list, max_length=10)
    brief: dict = Field(default_factory=dict)


class PlanningProposal(BaseModel):
    destination: str | None = Field(default=None, max_length=255)
    country: str | None = Field(default=None, max_length=100)
    region: str | None = Field(default=None, max_length=150)
    days: int | None = Field(default=None, ge=1, le=60)
    notes: str | None = Field(default=None, max_length=300)


class PlanningResponse(BaseModel):
    reply: str = Field(min_length=1, max_length=4000)
    proposal: PlanningProposal | None = None


@router.post("/planning", response_model=PlanningResponse)
async def planning_chat(body: PlanningRequest, user: CurrentUser):
    """A consultation before creating a trip; no writes to the trip database."""
    if await asyncio.to_thread(multi_stop_request, body.message):
        return PlanningResponse(reply=CITY_HINT)
    context = _clean_form(body.brief)
    from app.chat_consultation import fast_intent, needs_search

    if context.get("destination") and needs_search(body.message) and fast_intent(body.message, "planned") is False:
        tmp = Trip(
            title=context["destination"],
            destination=context["destination"],
            status="draft",
            meta={"brief": context, "stage": "discovery"},
            items=[],
        )
        result, cards = await answer_question(tmp, body.history, body.message)
        names = "\n".join(p["title"] + (" · " + p["address"] if p.get("address") else "") for p in cards)
        return PlanningResponse(reply=(result.output.reply + "\n" + names).strip()[:4000])
    system = (
        "Ты Remanso, помощник по путешествиям. Ответь по-русски на вопрос о будущей поездке, "
        "учитывая анкету. Не утверждай, что проверил цены, визы или расписания. "
        "Не создавай поездку. Если пользователь выбрал направление или явно выразил пожелания, "
        "предложи заполнить только соответствующие поля. В destination допустим один город. Если "
        "предложено несколько городов или целый регион, попроси выбрать город и верни "
        "proposal=null. "
        "JSON: {reply: текст, proposal: null или {destination, country, region, days, notes}}. "
        "Не придумывай значения неизвестных полей. Анкета: " + json.dumps(context, ensure_ascii=False)
    )
    try:
        raw = await complete_json(
            [
                {"role": "system", "content": system},
                *[m.model_dump() for m in body.history],
                {"role": "user", "content": body.message},
            ],
            max_tokens=1500,
            label="planning_chat",
        )
        response = PlanningResponse.model_validate(raw)
        proposal = response.proposal
        if proposal and outside_city(proposal.destination, proposal.country, proposal.region):
            return PlanningResponse(reply=CITY_HINT)
        return response
    except (LLMError, ValueError) as exc:
        raise HTTPException(502, "Не удалось получить ответ. Попробуйте ещё раз.") from exc


class DraftSearch(BaseModel):
    brief: dict
    booking_filters: BookingFilters | None = None


class DraftChoice(BaseModel):
    kind: Literal["outbound", "return", "roundtrip", "hotel"]
    item_id: str = Field(min_length=1, max_length=512)
    search_key: str = Field(min_length=1, max_length=128)


class PreviewRequest(DraftSearch):
    transport: list[DraftChoice] = Field(default_factory=list, max_length=2)
    split: bool = False
    scope: Literal["tickets", "hotel"]
    refresh: bool = False


class GuestRoute(BaseModel):
    key: str = Field(pattern=r"^[a-f0-9-]{36}$")
    days: list[list[str]] = Field(min_length=1, max_length=60)


class PrepareTripRequest(DraftSearch):
    request_id: UUID | None = None
    guest: GuestRoute | None = None
    empty: bool = False
    choices: list[DraftChoice] = Field(default_factory=list, max_length=3)


def _draft_parameters(body: DraftSearch, *, empty=False):
    form = _clean_form(body.brief)
    destination = str(form.get("destination") or "")[:255]
    validate_city(destination, form.get("country"), form.get("region"))
    if empty:
        # A manual plan is complete as saved. No pending generator or implicit stops.
        form.setdefault("days", 1)
        form.pop("place_ids", None)
    elif not destination or not form.get("days"):
        raise HTTPException(422, "Укажите направление и длительность")
    start = _parse_date(form.get("start_date"))
    if form.get("start_date") and start is None:
        raise HTTPException(422, "Некорректная дата поездки")
    end = start + timedelta(days=form["days"] - 1) if start else None
    form.update(
        destination=destination,
        start_date=start.isoformat() if start else None,
        end_date=end.isoformat() if end else None,
    )
    return form, start, end


@router.post("/offers")
async def preview_offers(body: PreviewRequest, user: CurrentUser):
    """Only read supplier offers. The traveler has not committed to creating a trip."""
    form, start, end = _draft_parameters(body)
    meta = {"brief": form}
    if body.booking_filters:
        meta["booking_filters"] = filter_patch({}, body.booking_filters)
    draft = Trip(destination=form["destination"], start_date=start, end_date=end, meta=meta)
    brief = booking_search.trip_brief(draft, user.preferences)
    if body.scope == "hotel" and body.transport:
        tickets = {}
        for choice in body.transport:
            if choice.kind not in ("outbound", "return"):
                raise HTTPException(422, "Нужны отдельные билеты туда и обратно.")
            selected = booking_options.lookup(brief, choice.kind, choice.item_id, choice.search_key)
            if not selected:
                raise HTTPException(409, "Обновите выбор билетов.")
            tickets[choice.kind] = selected[0]
        draft.meta["ticket_choice"] = tickets
        brief = booking_search.trip_brief(draft, user.preferences)
    return booking_options.snapshot(brief, refresh=body.refresh, scope=body.scope, split=body.split)


async def guest_items(session, form, draft):
    from app.route_template_data import safe_url, valid_coords
    from app.routers.catalog import places

    ids = [key for day in draft.days for key in day]
    if (
        len(draft.days) != form["days"]
        or not 1 <= len(ids) <= MAX_SELECTED_PLACES
        or any(len(day) > 10 for day in draft.days)
        or len(set(ids)) != len(ids)
    ):
        raise HTTPException(422, "Проверьте дни поездки и выбранные места.")
    rows = await places(session, form["destination"], form.get("country"), external=True)
    catalog = {str(p["id"]): p for p in rows if valid_coords(p)}
    if not set(ids) <= catalog.keys():
        raise HTTPException(409, "Одно из мест недоступно. Обновите подборку и повторите сохранение.")
    items = []
    for day, keys in enumerate(draft.days, 1):
        for position, key in enumerate(keys):
            p = catalog[key]
            data = dict(attraction_id=key, category=p.get("category") or "sight", locked_day=True)
            for field in ("photo", "photo_source", "wiki_url"):
                if p.get(field):
                    data[field] = safe_url(p[field])
            items.append(
                TripItem(
                    day=day,
                    position=position,
                    kind="place",
                    title=p["title"][:255],
                    lat=float(p["lat"]),
                    lon=float(p["lon"]),
                    description=p.get("desc"),
                    data=data,
                    url=safe_url(p.get("url")),
                )
            )
    return items


async def resolve_draft(body: PrepareTripRequest, user: User) -> Trip:
    """Resolve user-selected offers before committing the draft, never trust client prices."""
    form, start, end = _draft_parameters(body, empty=body.empty)
    destination = form["destination"]
    meta = {"brief": form}
    if body.empty:
        meta.update(stage="planned", manual_plan=True)
    else:
        meta.update(stage="discovery", _route_pending=True)
    if body.booking_filters:
        meta["booking_filters"] = filter_patch({}, body.booking_filters)
    trip = Trip(
        user_id=user.id,
        title=destination or "Без направления",
        destination=destination or None,
        start_date=start,
        end_date=end,
        status="planned" if body.empty else "draft",
        meta=meta,
        items=[],
    )
    if body.choices:
        kinds = {x.kind for x in body.choices}
        mixed = "roundtrip" in kinds and kinds.intersection({"outbound", "return"})
        if body.empty or not start or mixed or len(kinds) != len(body.choices):
            raise HTTPException(422, "Проверьте даты и выбранные предложения")
        for choice in sorted(body.choices, key=lambda x: x.kind == "hotel"):
            brief = booking_search.trip_brief(trip, user.preferences)
            if choice.kind == "hotel":
                conflict = booking_options.hotel_date_conflict(brief, choice.search_key)
                if conflict:
                    raise HTTPException(409, conflict)
            selection = await booking_options.select_offer(brief, choice.kind, choice.item_id, choice.search_key)
            if not selection:
                if choice.kind == "hotel":
                    raise HTTPException(409, {
                        "code": "hotel_offer_unavailable",
                        "message": "Не удалось подтвердить отель. Проверьте доступные варианты в разделе «Отели».",
                    })
                raise HTTPException(409, "Предложение устарело. Обновите раздел «Транспорт» и выберите вариант заново.")
            booking_options.apply_selection(trip, selection)
        if not booking_options.compatible_legs(trip.meta.get("ticket_choice", {})):
            raise HTTPException(409, "Обратный рейс отправляется до прибытия. Выберите другое время.")
        if hotel := trip.meta.get("hotel_choice"):
            from app.stay import fits

            if not fits(booking_search.trip_brief(trip, user.preferences), hotel):
                raise HTTPException(409, "Отель не подходит ко времени прибытия. Обновите даты проживания.")
    return trip


@router.post("/prepare", response_model=TripDetail, status_code=201)
async def prepare_trip(body: PrepareTripRequest, user: CurrentUser, session: SessionDep):
    if body.request_id and (existing := await chat_receipts.replay(session, user.id, body)):
        return await present_trip(session, existing)
    trip = await resolve_draft(body, user)
    meta = trip.meta
    form, start, destination = meta["brief"], trip.start_date, trip.destination
    if body.guest:
        if not body.empty or not start or not destination:
            raise HTTPException(422, "Укажите город и даты поездки.")
        # Serialize retries from the same account, including a lost response after commit.
        await session.scalar(select(User.id).where(User.id == user.id).with_for_update())
        existing = await session.scalar(
            select(Trip)
            .where(
                Trip.user_id == user.id, Trip.deleted_at.is_(None), Trip.meta["guest_key"].as_string() == body.guest.key
            )
            .options(selectinload(Trip.items))
        )
        if existing:
            return await present_trip(session, existing)
        trip.items = await guest_items(session, form, body.guest)
        trip.meta = {**meta, "guest_key": body.guest.key}
    session.add(trip)
    if body.request_id:
        await session.flush()
        chat_receipts.attach(session, trip)
    if body.guest:
        await session.flush()
        trip = await scheduler.recalculate(session, trip, None)
    if form.get("origin") and not (user.preferences or {}).get("home_city"):
        user.preferences = {**(user.preferences or {}), "home_city": form["origin"]}
    await session.commit()
    llm_obs.record_trip_created(trip.id, entry="prepare")
    if not body.empty:
        prefetch.after_form(booking_search.trip_brief(trip, user.preferences))
    return await present_trip(session, trip)


async def _save_consultation(
    session, trip, user_id, message, reply, cards, sources=None, *, changed=False, option=None
):
    """Persist chat results and serialize loaded ORM fields before committing."""
    await _lock_active_chat_trip(session, user_id, trip.id, fresh=trip)
    session.add(ChatMessage(user_id=user_id, trip_id=trip.id, role="user", content=message))
    assistant = ChatMessage(user_id=user_id, trip_id=trip.id, role="assistant", content=reply)
    session.add(assistant)
    if option:
        await session.flush()
        trip.meta = {**trip.meta, edit_options.KEY: dict(option, reply_id=assistant.id)}
    if cards or sources:
        await session.flush()
        for key, values in (("chat_place_cards", cards), ("chat_sources", sources)):
            if values:
                saved = dict((trip.meta or {}).get(key) or {})
                saved[str(assistant.id)] = values
                trip.meta = {**(trip.meta or {}), key: dict(list(saved.items())[-100:])}
        # Updating meta can expire Trip.updated_at (onupdate=func.now()).
        # Pydantic cannot trigger lazy database IO in AsyncSession.
        trip = await versions.reload_trip(session, trip.id)
    else:
        await session.refresh(trip, attribute_names=["display_title", "icon", "tags", "updated_at"])
    response = ChatResponse(
        reply=reply,
        places=cards,
        sources=sources or [],
        trip=await present_trip(session, trip),
        stage=trip_stage(trip),
        plan_ready=changed and not route_status.status(trip),
        edit_options=edit_options.public(option),
        quick_replies=[
            edit_options.ACCEPT if n == 1 else f"{edit_options.ACCEPT} {n}"
            for n in range(1, len(edit_options.public(option)) + 1)
        ],
    )
    await session.commit()
    return response


_BREAK_COMMAND = re.compile(
    r"^(?:пожалуйста[, ]+)?(?P<action>удали(?:те)?|убери(?:те)?|отмени(?:те)?|"
    r"перенеси(?:те)?|сдвинь(?:те)?|измени(?:те)?|сократи(?:те)?|продли(?:те)?)\s+"
    r"(?P<kind>завтрак|обед|ужин|отдых|перерыв|свободное время)\b(?P<details>.*)$",
    re.I,
)
_BREAK_KINDS = {
    "завтрак": "breakfast",
    "обед": "lunch",
    "ужин": "dinner",
    "отдых": "rest",
    "перерыв": "rest",
    "свободное время": "free_time",
}


async def _chat_break(session, trip, user, message, selected_day=None, expected_revision=None):
    text = message.strip()
    if re.search(r"\b(?:и|или|если|ли)\b|\?", text, re.I):
        return None
    extra = re.fullmatch(r"добавь (\d{1,4}) мин(?:ут[уы]?)? к (завтраку|обеду|ужину)[.!]?", text, re.I)
    if extra:
        text = f"Продли {extra[2][:-1]} на {extra[1]} минут"
        check_revision(trip, expected_revision)
    command = _BREAK_COMMAND.fullmatch(text)
    if command is None:
        return None
    details = command["details"]
    day = re.search(r"\bд(?:ень|ня|не|ню)\s+(\d+)|\b(\d+)(?:-й|-м|-го)?\s+д(?:ень|ня|не)\b", details, re.I)
    day_no = int(day[1] or day[2]) if day else selected_day
    clock = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", details)
    duration = re.search(r"\b(\d{1,4})\s*(?:минут[уы]?|мин\.?)\b", details, re.I)
    added = re.search(r"\bна\s+\d+\s*(?:минут[уы]?|мин\.?)\b", details, re.I)
    deleting = command["action"].casefold().startswith(("удал", "убер", "отмен"))
    delta = not deleting and added and command["action"].casefold().startswith(("сократ", "продл", "сдвин"))
    kind = _BREAK_KINDS[command["kind"].casefold()]
    meta = trip.meta or {}
    events = [
        (d["day"], e)
        for d in (meta.get("schedule") or {}).get("days", [])
        if day_no is None or d["day"] == day_no
        for e in d["events"]
        if e["kind"] == kind
    ]
    # Generated meals are saved visits, whereas automatic breaks are schedule events.
    for row in trip.items:
        data = row.data or {}
        if (day_no is None or row.day == day_no) and data.get("meal") == kind and data.get("hybrid_role"):
            events.append(
                (
                    row.day,
                    dict(visit_id=row.id, duration=data.get("duration_min", 60), start=scheduler.clock(row.start_time)),
                )
            )
    if len(events) != 1:
        reply = (
            "Укажите день и вид перерыва, который хотите изменить."
            if events
            else "Такого автоматического перерыва в сохранённом расписании нет."
        )
    elif not deleting and not clock and not duration:
        reply = "Укажите новое время начала (например, 13:15) или длительность в минутах."
    else:
        day_no, event = events[0]
        start = local_time(int(clock[1]), int(clock[2])) if clock else None
        minutes = int(duration[1]) if duration else None
        if delta:
            if command["action"].casefold().startswith("сдвин"):
                if event["start"] is None:
                    return await _save_consultation(
                        session, trip, user.id, message, "Укажите точное время начала перерыва.", []
                    )
                shifted = event["start"] + (-minutes if "раньше" in details.casefold() else minutes)
                if not 0 <= shifted < 1440:
                    return await _save_consultation(
                        session, trip, user.id, message, "Новое время должно быть в том же дне.", []
                    )
                start, minutes = local_time(*divmod(shifted, 60)), None
            else:
                minutes = event["duration"] + (
                    -minutes if command["action"].casefold().startswith("сократ") else minutes
                )
        if minutes is not None and not 1 <= minutes <= 1440:
            reply = "Длительность должна быть от 1 до 1440 минут."
        elif event.get("visit_id"):
            trip_id, user_id = trip.id, user.id
            await _lock_active_chat_trip(session, user_id, trip_id)
            trip = await versions.reload_trip(session, trip_id)
            check_revision(trip, meta.get(scheduler.REVISION_KEY, "legacy"))
            before = versions.snapshot(trip)
            row = next(x for x in trip.items if x.id == event["visit_id"])
            if deleting:
                if (row.data or {}).get("locked_day"):
                    return await _save_consultation(
                        session, trip, user_id, message, "Сначала снимите закрепление дня у этого места.", []
                    )
                await session.delete(row)
            else:
                if start is not None:
                    scheduler.fixed_time(row, start)
                if minutes is not None:
                    row.data = {**row.data, "duration_min": minutes}
            try:
                trip = await scheduler.recalculate(session, trip, before, only_day=day_no, edit_ops=[])
            except EditError as exc:
                return await rejected_edit(session, trip_id, user_id, message, str(exc))
            trip = await versions.reload_trip(session, trip_id)
            saved = next((v for v in trip.items if v.id == event["visit_id"]), None)
            if (
                deleting
                and saved is not None
                or not deleting
                and (
                    saved is None
                    or start is not None
                    and saved.start_time != start
                    or minutes is not None
                    and saved.data.get("duration_min") != minutes
                )
            ):
                return await rejected_edit(session, trip_id, user_id, message, "Не удалось проверить правку.")
            problem = edit_conflict(before, trip, {day_no})
            if problem:
                return await rejected_edit(session, trip_id, user_id, message, problem)
            reply = "Убрал перерыв из расписания." if deleting else "Обновил время в расписании."
            await session.flush()
            return await _save_consultation(session, trip, user_id, message, reply, [], changed=True)
        else:
            try:
                saved = await update_break(
                    trip.id,
                    BreakChange(
                        expected_revision=meta.get(scheduler.REVISION_KEY, "legacy"),
                        day=day_no,
                        key=event["id"],
                        start=start,
                        duration=minutes,
                        deleted=deleting,
                    ),
                    user,
                    session,
                )
            except HTTPException as exc:
                if exc.status_code != 422:
                    raise
                trip_id, user_id = trip.id, user.id
                await session.rollback()
                trip = await _load_trip(session, user_id, trip_id)
                return await _save_consultation(session, trip, user_id, message, exc.detail, [])
            else:
                trip = await _load_trip(session, user.id, saved.id)
                reply = "Перерыв удалён из расписания." if deleting else "Перерыв обновлён в расписании."
                return await _save_consultation(session, trip, user.id, message, reply, [], changed=True)
    return await _save_consultation(session, trip, user.id, message, reply, [])


async def rejected_edit(session, trip_id, user_id, message, reason, *, agent=None, before=None):
    await session.rollback()
    if agent and before:
        await _lock_active_chat_trip(session, user_id, trip_id)
        trip = await versions.reload_trip(session, trip_id)
        if versions.snapshot(trip) == before:
            option = await edit_options.preview(session, trip_id, before, agent, message)
            trip = await versions.reload_trip(session, trip_id)
            if option:
                return await offer(session, trip, user_id, message, reason, option)
    trip = await _load_trip(session, user_id, trip_id)
    return await _save_consultation(
        session, trip, user_id, message, f"{reason} Сохранил прежний маршрут. Попробуйте другое время или день.", []
    )


async def offer(session, trip, uid, request, reason, option):
    reply = f"{reason} Маршрут пока не менял."
    if option:
        lines = [
            f"{n}. {item['view']['summary']}. " + " ".join(item["view"]["notes"])
            for n, item in enumerate(option["options"], 1)
        ]
        reply += "\n" + "\n".join(lines) + f"\nДля подтверждения — «{edit_options.ACCEPT} 1»."
    return await _save_consultation(session, trip, uid, request, reply, [], option=option)


async def accept_option(session, tid, uid, body, number):
    await _lock_active_chat_trip(session, uid, tid)
    trip = await versions.reload_trip(session, tid)
    check_revision(trip, body.expected_revision)
    option = (trip.meta or {}).get(edit_options.KEY)
    history = await _history(session, uid, tid, 1)
    before = versions.snapshot(trip)
    choices = option.get("options", [option]) if option else []
    if (
        not option
        or not history
        or history[-1].id != option["reply_id"]
        or number > len(choices)
        or body.option_token
        and body.option_token != option.get("token")
        or versions.fingerprint(before) != option["baseline"]
    ):
        return await _save_consultation(
            session, trip, uid, body.message, "Вариант уже неактуален. Повторите запрос на изменение.", []
        )
    trip.meta = {k: v for k, v in trip.meta.items() if k != edit_options.KEY}
    try:
        trip, agent, notes = await edit_options.execute(session, trip, before, choices[number - 1])
    except EditError as exc:
        return await rejected_edit(session, tid, uid, body.message, str(exc))
    return await _save_consultation(
        session, trip, uid, body.message, " ".join([agent.output.reply, *notes]), [], changed=True
    )


@router.post("", response_model=ChatResponse)
async def chat(body: ChatRequest, user: CurrentUser, session: SessionDep):
    if body.request_id and (previous := await chat_receipts.replay(session, user.id, body)):
        return ChatResponse(
            reply="Запрос уже обработан. Показываю актуальную версию.",
            trip=await present_trip(session, previous),
            stage=trip_stage(previous),
        )
    perf.bind(user_id=user.id, trip_id=body.trip_id)
    created = not body.trip_id
    context_started = time.monotonic()
    perf.event("context_load_started")
    form = _clean_form(body.brief)
    validate_city(form.get("destination"), form.get("country"), form.get("region"))
    unsupported = not form and await asyncio.to_thread(multi_stop_request, body.message)
    if body.trip_id:
        trip = await _load_trip(session, user.id, body.trip_id)
        if unsupported:
            return await _save_consultation(session, trip, user.id, body.message, CITY_HINT, [])
    elif unsupported:
        return ChatResponse(reply=CITY_HINT)
    else:
        # Новый разговор = новая поездка в этапе знакомства
        trip = Trip(user_id=user.id, title="Новая поездка", status="draft", meta={"stage": "discovery"}, items=[])
        session.add(trip)
        await session.flush()
    if body.request_id:
        chat_receipts.attach(session, trip)
    perf.bind(trip_id=trip.id, stage=trip_stage(trip))
    initial = not body.trip_id or bool((trip.meta or {}).get("_route_pending"))
    first_route = not any(item.kind in scheduler.VISIT_KINDS for item in trip.items)
    before = versions.snapshot(trip) if not initial else None
    if body.trip_id and not form and not body.parameter_update:
        if body.option_token and body.message == "Оставить как есть":
            uid, tid = user.id, trip.id
            await _lock_active_chat_trip(session, uid, tid)
            trip = await versions.reload_trip(session, tid)
            if (trip.meta.get(edit_options.KEY) or {}).get("token") != body.option_token:
                raise HTTPException(409, "Вариант уже неактуален.")
            trip.meta = {k: v for k, v in trip.meta.items() if k != edit_options.KEY}
            await session.flush()
            return await _save_consultation(session, trip, uid, body.message, "Маршрут оставил без изменений.", [])
        if number := edit_options.choice(body.message):
            return await accept_option(session, trip.id, user.id, body, number)
        if re.match(r"применить вариант\b", body.message.strip(), re.I):
            return await _save_consultation(
                session, trip, user.id, body.message, "Выберите номер предложенного варианта.", []
            )
        goal = semantic_edit.intent(body.message)
        if goal and trip_stage(trip) == "planned" and before:
            tid, uid = trip.id, user.id
            await _lock_active_chat_trip(session, uid, tid)
            trip = await versions.reload_trip(session, tid)
            check_revision(trip, body.expected_revision)
            option, reason = await semantic_edit.propose(
                session, trip, versions.snapshot(trip), body.message, body.selected_day, goal
            )
            trip = await versions.reload_trip(session, tid)
            return await offer(session, trip, uid, body.message, reason, option)
        undo = edit_context.undo_command(body.message)
        if undo:
            uid, tid = user.id, trip.id
            await _lock_active_chat_trip(session, uid, tid)
            trip = await versions.reload_trip(session, tid)
            check_revision(trip, body.expected_revision)
            changes = edit_context.recent_changes(trip)
            if undo[1] and (
                len(changes) != 1
                or "old_minutes" not in changes[0]
                or any(k.startswith("old_") and k != "old_minutes" for k in changes[0])
            ):
                return await _save_consultation(
                    session,
                    trip,
                    uid,
                    body.message,
                    "Последняя правка не была изменением длительности одного визита. Уточните место и время.",
                    [],
                )
            try:
                trip = await restore_previous(session, trip)
            except HTTPException as exc:
                return await rejected_edit(session, tid, uid, body.message, exc.detail)
            reply = "Отменил последнюю правку маршрута."
            if undo[1]:
                change = changes[0]
                reply = f"Восстановил длительность «{change['title']}» — {change['old_minutes']} мин."
            await session.flush()
            return await _save_consultation(session, trip, uid, body.message, reply, [], changed=True)
        if _BREAK_COMMAND.fullmatch(body.message.strip()):
            check_revision(trip, body.expected_revision)
        if re.fullmatch(r"\s*(?:откажись от|отмени|отключи)\s+хранени[ея] багажа[.!]?\s*", body.message, re.I):
            check_revision(trip, body.expected_revision)
            saved = await update_schedule_settings(
                trip.id,
                ScheduleSettings(
                    expected_revision=(trip.meta or {}).get(scheduler.REVISION_KEY, "legacy"), luggage=False
                ),
                user,
                session,
            )
            return await _save_consultation(
                session,
                await _load_trip(session, user.id, saved.id),
                user.id,
                body.message,
                "Хранение багажа отключено.",
                [],
            )
        break_reply = await _chat_break(session, trip, user, body.message, body.selected_day, body.expected_revision)
        if break_reply is not None:
            return break_reply
    command = re.fullmatch(
        r"\s*(?:пожалуйста,?\s+)?оптимизируй(?:те)?\s+(?:день\s*(\d+)|(\d+)(?:-й)?\s+день|(маршрут|поездку))[.!]?\s*",
        body.message,
        re.I,
    )
    if command and body.trip_id and not body.parameter_update:
        check_revision(trip, body.expected_revision)
        day = int(command[1] or command[2]) if command[1] or command[2] else None
        if day == 0:
            raise HTTPException(422, "День должен быть больше нуля.")
        change = await optimize_itinerary(
            trip.id,
            OptimizeRequest(
                mode="optimize_day" if day else "optimize_trip",
                day=day,
                expected_revision=(trip.meta or {}).get(scheduler.REVISION_KEY, "legacy"),
            ),
            user,
            session,
        )
        info = change["optimization"]
        reply = (
            "Улучшений не найдено."
            if not info["improved"]
            else f"Маршрут обновлён. Дорога: {info['before']['travel_minutes']} → "
            f"{info['after']['travel_minutes']} мин. "
            f"Нераспределённых мест: {info['after']['unscheduled_places']}."
        )
        return await _save_consultation(
            session, await _load_trip(session, user.id, trip.id), user.id, body.message, reply, []
        )
    cancel = re.fullmatch(
        r"\s*(?:убери|удали|отмени выбор)\s+(отель|билет туда|обратный билет|билет обратно)[.!]?\s*", body.message, re.I
    )
    if cancel and body.trip_id and not body.parameter_update:
        check_revision(trip, body.expected_revision)
        name = cancel[1].casefold()
        kind = "hotel" if name == "отель" else "outbound" if name == "билет туда" else "return"
        saved = await remove_choice(trip.id, kind, user, session)
        return await _save_consultation(
            session,
            await _load_trip(session, user.id, saved.id),
            user.id,
            body.message,
            "Выбор снят. Расписание пересчитано.",
            [],
        )
    if initial and body.trip_id and not form and body.message == "Собери маршрут по параметрам поездки":
        form = dict((trip.meta or {}).get("brief") or {})
    if body.parameter_update:
        if not body.trip_id or not form.get("destination") or not form.get("days") or not form.get("travelers"):
            raise HTTPException(422, "Укажите направление, длительность и количество путешественников")
        # Empty optional values in the editor mean "clear", not "keep the old value".
        for key in ("country", "region", "origin", "budget", "pace", "notes"):
            if key in (body.brief or {}) and key not in form:
                form[key] = ""
        if "interests" in (body.brief or {}) and "interests" not in form:
            form["interests"] = []
        raw_start = (body.brief or {}).get("start_date")
        start = _parse_date(raw_start)
        if raw_start and start is None:
            raise HTTPException(422, "Некорректная дата поездки")
        form["start_date"] = start.isoformat() if start else None
        form["end_date"] = (start + timedelta(days=form["days"] - 1)).isoformat() if start else None
        if trip.items and str(trip.destination or "").strip().casefold() == form["destination"].strip().casefold():
            params = Parameters.model_validate({**form, "confirm": True})
            saved = await update_parameters(trip.id, params, user, session)
            return await _save_consultation(
                session,
                await _load_trip(session, user.id, saved.id),
                user.id,
                body.message,
                "Параметры и расписание обновлены.",
                [],
            )
        old_brief = (trip.meta or {}).get("brief") or {}
        if str(old_brief.get("travelers") or "") != str(form["travelers"]):
            form["companions"] = ""
    if not form and not body.parameter_update:
        from app import dialogue

        if dialogue.applicable(body, trip, trip.meta.get("_dialog") or {}):
            recent = await _history(session, user.id, trip.id, 6)
            response, extracted = await dialogue.handle(session, user, trip, body, recent)
            if response:
                if created and response.trip is not None:
                    llm_obs.record_trip_created(response.trip.id, entry="chat")
                return response
            if extracted:
                form = _clean_form(extracted)
    if body.trip_id and (form or body.parameter_update):
        await _lock_active_chat_trip(session, user.id, trip.id)
        trip = await versions.reload_trip(session, trip.id)
        before = versions.snapshot(trip) if not initial else None
    if form:
        # Анкета заполнена: бриф известен ещё до ответа агента — он спросит только то, чего не хватает
        meta = dict(trip.meta or {})
        brief = {**(meta.get("brief") or {}), **form}
        if body.parameter_update and form.get("destination") != (meta.get("brief") or {}).get("destination"):
            brief.pop("regional_hubs", None)
        meta["brief"] = brief
        trip.meta = meta
        # Пока агент обсуждает идеи, в фоне ищем билеты туда/обратно и отели по анкете
        prefetch.after_form(meta["brief"])
        # Основной город пользователя: подставляется в «Откуда» в следующих анкетах
        if form.get("origin") and not (user.preferences or {}).get("home_city"):
            user.preferences = {**(user.preferences or {}), "home_city": form["origin"]}
    settings = get_settings()
    limit = (
        settings.chat_history_limit
        if trip_stage(trip) in ("transport", "lodging", "planned")
        else settings.chat_history_limit_dialog
    )
    history = await _history(session, user.id, trip.id, limit)

    # Избранное с вкладки «Идеи»: места города поездки (а пока город не выбран — все)
    city = ((trip.meta or {}).get("brief") or {}).get("destination") or trip.destination

    perf.event("context_load_completed", duration_ms=perf.ms(context_started))
    try:
        if (
            not form
            and not body.parameter_update
            and (dialogue.question(body.message) or not await chat_intent(body.message, history, trip))
        ):
            agent, cards = await answer_question(trip, history, body.message, selected_day=body.selected_day)
            response = await _save_consultation(
                session, trip, user.id, body.message, edit_context.safe_answer(agent.output.reply), cards, agent.sources
            )
            if created and response.trip is not None:
                llm_obs.record_trip_created(response.trip.id, entry="chat")
            return response
        if body.trip_id and not form:
            await _lock_active_chat_trip(session, user.id, trip.id)
            trip = await versions.reload_trip(session, trip.id)
            check_revision(trip, body.expected_revision)
            before = versions.snapshot(trip) if not initial else None
        favorites = await favorites_for(session, user.id, city)
        agent, edited = await orchestrator.plan(
            session,
            user,
            trip,
            form,
            history,
            body.message,
            favorites,
            parameter_update=body.parameter_update,
            selected_day=body.selected_day,
        )
    except LLMError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    post_started = time.monotonic()
    perf.event("postprocess_started")
    await _lock_active_chat_trip(session, user.id, trip.id)
    result = agent.output
    generated = result.brief or {}
    validate_city(generated.get("destination"), generated.get("country"), generated.get("region"))
    if result.trip:
        validate_city(result.trip.destination, generated.get("country"), generated.get("region"))
    explicit_rebuild = orchestrator.requests_route(body.message)
    if result.trip is not None and not first_route and not (body.parameter_update or explicit_rebuild):
        result.trip = None
        result.stage = trip_stage(trip)
        if not (result.hotel_choice_id or result.ticket_choice_ids or agent.hotel_search or agent.ticket_searches):
            result.reply = "Уточните, какое место и как нужно изменить. Текущий маршрут сохранён."
    if body.parameter_update:
        # Save the new parameters only together with a complete rebuilt route.
        plan = result.trip
        expected_days = set(range(1, form["days"] + 1))
        if (
            plan is None
            or len(plan.days) != form["days"]
            or {d.day for d in plan.days} != expected_days
            or not any(d.items for d in plan.days)
        ):
            await session.rollback()
            raise HTTPException(409, "Не удалось перестроить маршрут. Предыдущая версия сохранена.")
        plan.destination = form["destination"]
        plan.start_date = _parse_date(form.get("start_date"))
        plan.end_date = _parse_date(form.get("end_date"))
        result.stage = "planned"
    meta = dict(trip.meta or {})
    meta["stage"] = result.stage
    meta.pop("_route_pending", None)
    if result.brief and not form:
        for key in ("start_date", "end_date"):
            if not (meta.get("brief") or {}).get(key):
                result.brief.pop(key, None)
        if re.search(r"сво\w+ ходом", body.message, re.I):
            result.brief["transport"] = "своим ходом"
    if result.brief:
        # Поля из анкеты в этом же ответе важнее того, как их пересказала модель
        meta["brief"] = {
            **meta.get("brief", {}),
            **{k: v for k, v in result.brief.items() if v not in (None, "", [])},
            **form,
        }
    if body.parameter_update:
        meta["brief"] = {**(meta.get("brief") or {}), **form}
    if result.ideas is not None:
        # Агент возвращает идеи без найденных мест — переносим их из прошлой версии (по id или названию)
        known = {}
        for old in meta.get("ideas") or []:
            if old.get("place_checked"):
                known[str(old.get("id"))] = known[str(old.get("title", "")).lower()] = old
        ideas = []
        for idea in result.ideas:
            item = idea.model_dump()
            prev = known.get(str(item["id"])) or known.get(item["title"].lower())
            if prev and str(prev.get("title", "")).lower() == item["title"].lower():
                item["place"], item["place_checked"] = prev.get("place"), True
                if prev.get("place_city"):
                    item["place_city"] = prev["place_city"]
            ideas.append(item)
        meta["ideas"] = ideas
    trip.meta = meta

    # Пока итогового плана нет — заголовок, город и даты берём из брифа
    brief = meta.get("brief", {})
    if result.trip is None and trip_stage(trip) != "planned":
        if brief.get("destination"):
            trip.destination = str(brief["destination"])[:255]
            if trip.title == "Новая поездка":
                trip.title = trip.destination
        trip.start_date = _parse_date(brief.get("start_date")) or trip.start_date
        trip.end_date = _parse_date(brief.get("end_date")) or trip.end_date

    if initial and form.get("destination") and form.get("days") and not form.get("start_date"):
        trip.start_date = trip.end_date = None
        meta_brief = dict((trip.meta or {}).get("brief") or {})
        meta_brief.pop("start_date", None)
        meta_brief.pop("end_date", None)
        trip.meta = {**(trip.meta or {}), "brief": meta_brief}
    planned = None
    if result.trip is not None:
        if initial and form.get("destination") and form.get("days"):
            result.trip.start_date = _parse_date(form.get("start_date"))
            result.trip.end_date = _parse_date(form.get("end_date"))
            result.trip.destination = form["destination"]
            if not result.trip.start_date:
                meta_brief = dict((trip.meta or {}).get("brief") or {})
                meta_brief.pop("start_date", None)
                meta_brief.pop("end_date", None)
                trip.meta = {**(trip.meta or {}), "brief": meta_brief}
        try:
            trip = await apply_plan(session, user, trip, result.trip)
        except EmptyPlanError as exc:
            await session.rollback()
            raise HTTPException(409, str(exc)) from exc
        trip.status = "planned"
        first = llm_obs.claim_first_plan(trip)
        planned = {
            "plan": result.trip,
            "first": first,
            "items": [
                {k: getattr(x, k, None) for k in ("kind", "location_name", "lat", "lon")}
                for x in session_trip_items(session, trip.id)
            ],
            "expected_days": ((trip.meta or {}).get("brief") or {}).get("days"),
        }

    hotels = None
    if agent.hotel_search and agent.hotel_search["hotels"]:
        hotels = await pick_hotels(agent.hotel_search, result.hotel_ids)
        trip.meta = {**(trip.meta or {}), "hotels": hotels}
    if result.hotel_choice_id:
        shown = ((trip.meta or {}).get("hotels") or {}).get("items") or []
        chosen = next((h for h in shown if h.get("id") == result.hotel_choice_id), None)
        if chosen:
            block = trip.meta["hotels"]
            from app.stay import fits

            chosen = {**chosen, **{k: block.get(k) for k in ("check_in", "check_out", "adults")}}
            if chosen.get("check_in") and fits(booking_search.trip_brief(trip, user.preferences), chosen):
                trip.meta = {**(trip.meta or {}), "hotel_choice": chosen}
            else:
                result.reply = "Даты проживания изменились. Нужно обновить поиск отелей."

    tickets = None
    if agent.ticket_searches:
        tickets = {}
        for direction, search in agent.ticket_searches.items():
            if search["items"]:
                tickets[direction] = await pick_tickets(search, result.ticket_ids)
        if tickets:
            trip.meta = {**(trip.meta or {}), "tickets": {**((trip.meta or {}).get("tickets") or {}), **tickets}}
        else:
            tickets = None
    if result.ticket_choice_ids:
        shown = (trip.meta or {}).get("tickets") or {}
        choice = dict((trip.meta or {}).get("ticket_choice") or {})
        for direction, block in shown.items():
            for t in block.get("items") or []:
                if t.get("id") in result.ticket_choice_ids:
                    choice[direction] = t
        if choice:
            trip.meta = {**(trip.meta or {}), "ticket_choice": choice}

    if result.preferences_update:
        user.preferences = {**(user.preferences or {}), **result.preferences_update}

    session.add(ChatMessage(user_id=user.id, trip_id=trip.id, role="user", content=body.message))
    choice_changed = any(
        (before or {}).get("meta", {}).get(key) != trip.meta.get(key) for key in ("hotel_choice", "ticket_choice")
    )
    if edited or result.trip is not None or choice_changed:
        ordered = orchestrator.has_explicit_order(body.message, form)
        optimize = first_route and agent.route_source != "hybrid_agent"
        mode = "optimize_trip" if result.trip is not None and optimize and not ordered else "reschedule"
        affected = agent.edited_days if edited and not choice_changed else None
        tid, uid = trip.id, user.id
        notes = []
        try:
            trip = await scheduler.recalculate(
                session,
                trip,
                before,
                mode=mode,
                only_day=affected,
                edit_ops=agent.edit_operations if edited else None,
                notices=notes,
            )
        except EditError as exc:
            return await rejected_edit(
                session, tid, uid, body.message, str(exc), agent=agent if affected else None, before=before
            )
        if notes:
            result.reply += " " + " ".join(notes)
        if edited and before:
            trip = await versions.reload_trip(session, tid)
            if not edit_context.verify(trip, before, agent.edit_operations):
                return await rejected_edit(session, tid, uid, body.message, "Не удалось подтвердить изменение.")
        if affected and before:
            problem = edit_conflict(before, trip, affected)
            if problem:
                return await rejected_edit(session, trip.id, user.id, body.message, problem)
        if edited and before and body.preview_only:
            if not affected:
                return await rejected_edit(session, tid, uid, body.message, "Для этой правки нет предпросмотра.")
            try:
                entry = edit_options.pack(before, trip, edit_options.clean(agent), body.message, False, notes)
            except EditError as exc:
                return await rejected_edit(session, tid, uid, body.message, str(exc))
            await session.rollback()
            await _lock_active_chat_trip(session, uid, tid)
            trip = await versions.reload_trip(session, tid)
            if versions.snapshot(trip) != before:
                raise HTTPException(409, "Обновите маршрут и повторите запрос.")
            return await offer(
                session, trip, uid, body.message, "Проверьте расписание.", edit_options.bundle(before, [entry])
            )
        if (
            result.trip
            and agent.route_source in ("template", "hybrid", "wikipedia", "osm")
            and trip.meta.get("schedule")
        ):
            from app.route_templates import plan_reply

            result.reply = plan_reply(result.trip, agent.route_source, favorites, trip.meta["schedule"])
        if choice_changed and any(
            w.get("hard") or w.get("code") == "INSUFFICIENT_TIME" for w in trip.meta["schedule"]["warnings"]
        ):
            result.reply += " После изменения брони возникли конфликты. Можно оптимизировать маршрут."
    elif before is not None:
        if not edited and agent.route_source != "route_edit" and trip_stage(trip) == "planned":
            result.reply = edit_context.safe_answer(result.reply)
        trip = await versions.reload_trip(session, trip.id)
        from app.route_history import record

        await record(session, trip, before)
        versions.remember(trip, before)
    if result.trip is not None:
        trip = await versions.reload_trip(session, trip.id)
        result.reply = route_status.summary(trip)
    elif edited or choice_changed:
        result.reply = (result.reply + " " + route_status.status(trip)).strip()
    session.add(ChatMessage(user_id=user.id, trip_id=trip.id, role="assistant", content=result.reply))
    await session.commit()
    if created:
        llm_obs.record_trip_created(trip.id, entry="chat")
    if planned is not None:
        llm_obs.record_trip_planned(
            trip.id,
            planned["plan"],
            planned["items"],
            route_source=agent.route_source or "llm",
            expected_days=planned["expected_days"],
            first=planned["first"],
        )
    prefetch.after_form(booking_search.trip_brief(trip, user.preferences))

    trip_id = trip.id
    session.expunge_all()
    trip_out = await present_trip(session, await _load_trip(session, user.id, trip_id))
    perf.event(
        "postprocess_completed",
        duration_ms=perf.ms(post_started),
        stage_out=result.stage,
        plan_ready=edited or result.trip is not None,
    )
    return ChatResponse(
        reply=result.reply,
        trip=trip_out,
        stage=(trip_out.meta or {}).get("stage", result.stage),
        plan_ready=(edited or result.trip is not None) and not route_status.status(trip),
        quick_replies=result.quick_replies,
        hotels=hotels,
        tickets=tickets,
    )


@router.delete("/draft", status_code=status.HTTP_204_NO_CONTENT)
async def reset_draft(user: CurrentUser, session: SessionDep):
    """Начать новый диалог: удаляет сообщения, ещё не привязанные к поездке."""
    await session.execute(delete(ChatMessage).where(ChatMessage.user_id == user.id, ChatMessage.trip_id.is_(None)))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/history", response_model=list[ChatMessageOut])
async def history(user: CurrentUser, session: SessionDep, trip_id: int | None = None, limit: int = 50):
    meta = (await _load_trip(session, user.id, trip_id)).meta or {} if trip_id else {}
    saved = meta.get("chat_place_cards", {})
    rows = await _history(session, user.id, trip_id, min(limit, 200))
    bundle = meta.get(edit_options.KEY) or {}
    return [
        ChatMessageOut(
            role=m.role,
            content=m.content,
            trip_id=m.trip_id,
            edit_options=edit_options.public(bundle) if m.id == bundle.get("reply_id") else [],
            sources=meta.get("chat_sources", {}).get(str(m.id), []),
            places=saved.get(str(m.id), []) if m.role == "assistant" else [],
        )
        for m in rows
    ]
