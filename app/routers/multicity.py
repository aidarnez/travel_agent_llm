"""Commands and read projection for multi-city trips."""
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import perf
from app.booking_search import _public_item
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.models import Trip, TripItem, TripLeg, TripStop
from app.multicity_data import city_places, estimated_minutes, hotel_args, leg_args, offer_from_cache, offer_snapshot
from app.multicity_geo import normalize, resolve_city, search_cities, suggest_order
from app.multicity_schedule import build_timeline, instant, intervals, leg_times, lodging_dates, planned_departure
from app.places import find_place
from app.route_template_data import valid_coords
from app.schemas import TripDetail
from app.trip_appearance import automatic_icon_for_stops, present_trip, stop_country_codes
from app.tutu import checkout_link

router = APIRouter(prefix="/multicity", tags=["multicity"])


class CityInput(BaseModel):
    query: str = Field(min_length=1, max_length=160)
    key: str | None = Field(default=None, max_length=80)


class StopInput(BaseModel):
    city: CityInput
    days: int = Field(default=2, ge=1, le=60)
    id: str | None = Field(default=None, max_length=32)


class WorkspaceEdit(BaseModel):
    revision: int = Field(default=0, ge=0)
    start_date: date | None = Field(default=None, le=date(2100, 1, 1))
    stops: list[StopInput] = Field(min_length=1, max_length=20)
    travelers: int = Field(default=1, ge=1, le=60)
    origin: CityInput | None = None
    return_to_origin: bool = False
    suggest_order: bool = False
    interests: list[str] | None = Field(default=None, max_length=15)
    pace: Literal["relaxed", "moderate", "packed", "active"] | None = None


class OfferSelection(BaseModel):
    revision: int = Field(ge=1)
    item_id: str = Field(min_length=1, max_length=250)
    key: str = Field(min_length=64, max_length=64)


class TravelInput(BaseModel):
    revision: int = Field(ge=1)
    departure: datetime | None = None
    arrival: datetime | None = None
    duration: int | None = Field(default=None, ge=1, le=10080)
    mode: Literal["avia", "rail", "etrain", "bus", "car", "other"] = "other"
    label: str = Field(default="", max_length=100)


class StayInput(BaseModel):
    revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=150)
    check_in: date
    check_out: date
    check_in_time: clock_time = clock_time(14)
    check_out_time: clock_time = clock_time(12)


class RevisionInput(BaseModel):
    revision: int = Field(ge=1)


class BookedInput(RevisionInput):
    booked: bool


class PinInput(RevisionInput):
    stop_id: str = Field(min_length=1, max_length=32)
    place_id: str | None = Field(default=None, max_length=255)
    name: str | None = Field(default=None, max_length=255)
    day: int = Field(ge=1, le=60)
    time: clock_time | None = None
    duration: int = Field(default=60, ge=15, le=600)


def require_enabled():
    if not get_settings().multicity_enabled:
        raise HTTPException(404, "Планирование нескольких городов сейчас недоступно.")


def _problem(message, *, code="conflict", conflicts=None):
    raise HTTPException(409, detail={"code": code, "message": message, "conflicts": conflicts or []})


async def load_trip(session, user_id, trip_id, *, lock=False):
    query = (select(Trip).where(Trip.id == trip_id, Trip.user_id == user_id, Trip.deleted_at.is_(None))
             .options(selectinload(Trip.items)).execution_options(populate_existing=True))
    if lock:
        query = query.with_for_update()
    found = await session.scalar(query)
    if found is None:
        raise HTTPException(404, "Поездка не найдена.")
    return found


def _check_revision(trip, revision):
    if trip.route_revision != revision:
        _problem("Маршрут уже изменился. Обновите поездку и повторите действие.", code="revision")


def _make_id():
    return uuid4().hex


def stop_dict(stop):
    return {"id": stop.id, "city": stop.city, "days": stop.days, "stay": stop.stay}


def leg_dict(leg):
    return {"id": leg.id, "from_stop_id": leg.from_stop_id, "to_stop_id": leg.to_stop_id,
            "origin": leg.origin, "destination": leg.destination, "travel": leg.travel}


async def chain(session, trip_id):
    stops = (await session.scalars(select(TripStop).where(TripStop.trip_id == trip_id)
                                  .order_by(TripStop.position, TripStop.id))).all()
    legs = (await session.scalars(select(TripLeg).where(TripLeg.trip_id == trip_id))).all()
    positions = {s.id: i for i, s in enumerate(stops)}
    return stops, sorted(legs, key=lambda x: positions.get(x.from_stop_id, -1))


def itinerary_pins(trip, stops):
    return [{"id": item.id, "stop_id": item.stop_id, "day": (item.data or {}).get("multi_day", 1),
             "title": item.title, "description": item.description, "url": item.url,
             "time": item.start_time.isoformat()[:5] if item.start_time else None,
             "duration": (item.data or {}).get("duration_min", 60), "lat": item.lat, "lon": item.lon,
             "place_id": (item.data or {}).get("place_id"), "fixed_date": (item.data or {}).get("fixed_date"),
             "photo": (item.data or {}).get("photo"), "photo_credit": (item.data or {}).get("photo_credit"),
             "photo_source": (item.data or {}).get("photo_source"), "manual": True}
            for item in trip.items if item.stop_id in {s["id"] for s in stops} and item.kind in ("place", "activity")]


def _revision(trip):
    trip.route_revision += 1
    trip.updated_at = datetime.now().astimezone()


def _spans(trip, stops):
    return intervals(stops, trip.start_date) if trip.start_date and stops else {}


def _leg_day(trip, leg, spans):
    if not spans:
        return None
    travel = leg.get("travel")
    if travel and travel.get("departure_at"):
        return instant(travel["departure_at"], leg["origin"]["tz"]).astimezone(
            ZoneInfo(leg["origin"]["tz"])).date()
    return planned_departure(leg, spans, trip.start_date)


def _candidate_schedule(leg, items, previous):
    for item in sorted(items, key=lambda x: (x.get("arrival_at") or "", x.get("duration_min") or 10**5)):
        candidate = {**item, "source": "schedule"}
        try:
            t = leg_times({**leg, "schedule": candidate})
        except (ValueError, TypeError):
            continue
        if t and (not previous or t[2] >= previous):
            return candidate
    return None


async def workspace(session, trip, *, offers=False, refresh=False):
    loaded_stops, loaded_legs = await chain(session, trip.id)
    data = (trip.meta or {}).get("multicity") or {}
    stops = [stop_dict(s) for s in loaded_stops]
    legs = [leg_dict(leg) for leg in loaded_legs]
    travelers = data.get("travelers", 1)
    spans = _spans(trip, stops)
    groups = await city_places(session, [s["city"] for s in stops], user_id=trip.user_id)
    groups_for_route = {g["city"]["key"]: g["items"] for g in groups}
    previous = None
    for leg in legs:
        day = _leg_day(trip, leg, spans)
        args = leg_args(leg, day, travelers)
        snapshot = offer_snapshot("tickets", args, refresh)
        if not leg.get("travel"):
            leg["schedule"] = _candidate_schedule(leg, snapshot["items"], previous)
        try:
            evidence = leg_times(leg)
        except (ValueError, TypeError):
            evidence = None
        if evidence:
            previous = evidence[3]
        leg["search_date"] = day
        leg["offers"] = snapshot if offers else {"status": snapshot["status"]}
    for stop in stops:
        if spans:
            first, last = spans[stop["id"]]
            stop.update(first_date=first, last_date=last)
            check_in, check_out = lodging_dates(stop, spans, legs, stops)
            stop.update(hotel_check_in=check_in, hotel_check_out=check_out)
            if offers:
                stop["offers"] = offer_snapshot("hotels", hotel_args(stop, check_in, check_out, travelers), refresh)
    brief = (trip.meta or {}).get("brief", {})
    pins = itinerary_pins(trip, stops)
    days, conflicts = build_timeline(stops, legs, pins, trip.start_date, groups_for_route,
                                    pace=brief.get("pace"), interests=brief.get("interests") or ())
    if conflicts and any(leg.get("schedule") for leg in legs):
        # A proposed timetable must never invalidate a user's existing booking
        # or a time explicitly fixed by the traveler.
        without_schedules = [{**leg, "schedule": None} for leg in legs]
        _, confirmed_conflicts = build_timeline(stops, without_schedules, pins, trip.start_date, {})
        confirmed_keys = {row["key"] for row in confirmed_conflicts}
        if any(row["key"] not in confirmed_keys for row in conflicts):
            legs = without_schedules
            days, conflicts = build_timeline(stops, legs, pins, trip.start_date, groups_for_route,
                                            pace=brief.get("pace"), interests=brief.get("interests") or ())
    detail = TripDetail.model_validate(trip) if stops else await present_trip(session, trip)
    if stops:
        cities = [s["city"] for s in stops]
        detail.automatic_icon = automatic_icon_for_stops(cities)
        detail.country_codes = stop_country_codes(cities)
    return {"trip": detail.model_dump(mode="json"), "revision": trip.route_revision,
            "stops": stops, "legs": legs, "days": days, "ideas": groups, "conflicts": conflicts,
            "travelers": travelers, "origin": data.get("origin"),
            "return_to_origin": data.get("return_to_origin", False),
            "legacy": not stops, "legacy_origin": brief.get("origin") or ""}


async def _city(source):
    found = await resolve_city(source.query, source.key)
    if found:
        return found
    choices = await search_cities(source.query)
    raise HTTPException(422, detail={"code": "city", "message": f"Уточните город: {source.query}.", "choices": choices})


async def _resolve_form(body, old_stops):
    import asyncio

    old = {s.id: s for s in old_stops}
    reused = [s.id for s in body.stops if s.id]
    if len(reused) != len(set(reused)) or any(key not in old for key in reused):
        raise HTTPException(422, "Остановки изменились. Обновите поездку.")
    if sum(s.days for s in body.stops) > 60:
        raise HTTPException(422, "Суммарная длительность поездки ограничена 60 днями.")
    if body.return_to_origin and not body.origin:
        raise HTTPException(422, "Укажите город отправления для обратного билета.")
    async def resolve(s):
        prior = old.get(s.id)
        if prior and s.city.key and prior.city["key"] != s.city.key:
            raise HTTPException(422, "Чтобы сменить город, добавьте новую остановку.")
        city = prior.city if prior else await _city(s.city)
        return {"id": s.id or _make_id(), "city": city, "days": s.days,
                "stay": prior.stay if prior else None}
    result = await asyncio.gather(*(resolve(s) for s in body.stops), *([_city(body.origin)] if body.origin else []))
    origin = result.pop() if body.origin else None
    return (suggest_order(result, origin, estimated_minutes) if body.suggest_order else result), origin


def _protected_legacy(trip, stops, origin, return_to_origin):
    meta = trip.meta or {}
    tickets = meta.get("ticket_choice") or {}
    stay = meta.get("hotel_choice")
    first = normalize(stops[0]["city"]["name"])
    last = normalize(stops[-1]["city"]["name"])
    current = normalize(trip.destination or "")
    if (tickets.get("outbound") and (not origin or current != first)
            or tickets.get("return") and (not return_to_origin or current != last)
            or stay and current != first):
        _problem("Сохраните города, связанные с выбранными билетами и жильём, или создайте отдельную поездку.",
                 code="protected")
    return tickets, stay


def _shape_legs(stops, previous, origin, return_to_origin):
    vertices = [(s["id"], s["city"]) for s in stops]
    if origin and origin["key"] != stops[0]["city"]["key"]:
        vertices.insert(0, (None, origin))
    if return_to_origin and origin["key"] != stops[-1]["city"]["key"]:
        vertices.append((None, origin))
    existing = {(leg.from_stop_id, leg.to_stop_id, leg.origin["key"], leg.destination["key"]): leg
                for leg in previous}
    legs = []
    for (a, city_a), (b, city_b) in zip(vertices, vertices[1:], strict=False):
        if city_a["key"] == city_b["key"]:
            continue
        old = existing.get((a, b, city_a["key"], city_b["key"]))
        legs.append({"id": old.id if old else _make_id(), "from_stop_id": a, "to_stop_id": b,
                     "origin": city_a, "destination": city_b, "travel": old.travel if old else None})
    return legs


def _compare_conflicts(trip, stops, legs, changed_stops, changed_legs, *, new_start=None, moving=False,
                       extra_pins=()):
    before_pins = itinerary_pins(trip, stops)
    _, old = build_timeline(stops, legs, before_pins, trip.start_date, {})
    new_pins = [*itinerary_pins(trip, changed_stops), *extra_pins]
    _, new = build_timeline(changed_stops, changed_legs, new_pins, new_start if moving else trip.start_date, {})
    added = [row for row in new if row["key"] not in {r["key"] for r in old}]
    if added:
        _problem("Новое время пересекается с сохранённым планом.", conflicts=added)


async def save_workspace(session, user, trip, body, *, persist=True):
    """Same command for a UI form and chat. Writes happen after resolving localities."""
    user_id, trip_id = user.id, trip.id if trip else None
    old_stops, old_legs = await chain(session, trip_id) if trip_id else ([], [])
    next_stops, origin = await _resolve_form(body, old_stops)
    if trip_id:
        trip = await load_trip(session, user_id, trip_id, lock=True)
        _check_revision(trip, body.revision)
        old_stops, old_legs = await chain(session, trip_id)
    old_by_id = {s.id: s for s in old_stops}
    for stop in next_stops:
        if prior := old_by_id.get(stop["id"]):
            stop["stay"] = prior.stay
    next_legs = _shape_legs(next_stops, old_legs, origin, body.return_to_origin)
    protected = {leg.id for leg in old_legs if leg.travel}
    protected_stays = {s.id for s in old_stops if s.stay}
    if protected - {r["id"] for r in next_legs} or protected_stays - {r["id"] for r in next_stops}:
        _problem("Изменение убирает переезд или жильё с сохранёнными данными. Сначала пересмотрите выбор в «Брони».",
                 code="protected")
    if trip and old_stops:
        removed_stop_ids = {s.id for s in old_stops} - {r["id"] for r in next_stops}
        if any(item.stop_id in removed_stop_ids and item.start_time for item in trip.items):
            _problem("В удаляемом городе есть закреплённые места. Снимите закрепление в «Маршруте».", code="protected")
        _compare_conflicts(trip, [stop_dict(s) for s in old_stops], [leg_dict(leg) for leg in old_legs],
                           next_stops, next_legs, new_start=body.start_date, moving=True)
    elif trip:
        tickets, stay = _protected_legacy(trip, next_stops, origin, body.return_to_origin)
        for leg in next_legs:
            direction = ("outbound" if leg["from_stop_id"] is None
                         else "return" if leg["to_stop_id"] is None else "")
            choice = tickets.get(direction)
            if choice:
                leg["travel"] = {**choice, "source": "ticket"}
        if stay:
            next_stops[0]["stay"] = stay

    if not trip:
        trip = Trip(user_id=user_id, title="Новая поездка", items=[], meta={})
        session.add(trip)
        await session.flush()

    for i, stop in enumerate(next_stops):
        row = old_by_id.get(stop["id"])
        if row:
            row.days, row.position = stop["days"], i
        else:
            session.add(TripStop(trip_id=trip.id, position=i, **stop))
    await session.flush()

    kept_legs = {leg["id"] for leg in next_legs}
    retained = {leg.id for leg in old_legs}
    for leg in old_legs:
        if leg.id not in kept_legs:
            await session.delete(leg)
    for leg in next_legs:
        if leg["id"] not in retained:
            session.add(TripLeg(trip_id=trip.id, **leg))
    if next_stops and not old_stops:
        for item in trip.items:
            if item.kind in ("place", "activity"):
                item.stop_id = next_stops[0]["id"]
                item.start_time = None  # The previous single-city schedule was flexible.
                item.data = {**(item.data or {}), "multi_day": item.day}
    kept_stops = {r["id"] for r in next_stops}
    for stop in old_stops:
        if stop.id not in kept_stops:
            for item in trip.items:
                if item.stop_id == stop.id:
                    await session.delete(item)
            await session.delete(stop)

    days = sum(s["days"] for s in next_stops)
    trip.title = " → ".join(s["city"]["name"] for s in next_stops)[:255]
    trip.destination = next_stops[0]["city"]["name"][:255]
    trip.start_date = body.start_date
    trip.end_date = body.start_date + timedelta(days=days - 1) if body.start_date else None
    trip.status = "planned"
    meta = dict(trip.meta or {})
    brief = {**(meta.get("brief") or {}), "days": days, "travelers": body.travelers,
             "destination": trip.destination, "start_date": trip.start_date.isoformat() if trip.start_date else None,
             "end_date": trip.end_date.isoformat() if trip.end_date else None}
    if body.interests is not None:
        brief["interests"] = [s.strip()[:60] for s in body.interests if s.strip()]
    if body.pace is not None:
        brief["pace"] = body.pace
    trip.meta = {**meta, "stage": "planned", "brief": brief,
                 "multicity": {"travelers": body.travelers, "origin": origin,
                               "return_to_origin": body.return_to_origin}}
    _revision(trip)
    await session.flush()
    if persist:
        await session.commit()
        return await load_trip(session, user_id, trip.id)
    return trip


@router.get("/enabled")
async def enabled():
    return {"enabled": get_settings().multicity_enabled}


@router.get("/cities")
async def cities(user: CurrentUser, q: str = Query(min_length=1, max_length=160)):
    require_enabled()
    return await search_cities(q)


@router.post("/propose")
async def propose(body: WorkspaceEdit, user: CurrentUser):
    require_enabled()
    stops, origin = await _resolve_form(body, [])
    return {"stops": stops, "origin": origin}


@router.post("", status_code=201)
async def create(body: WorkspaceEdit, user: CurrentUser, session: SessionDep):
    require_enabled()
    with perf.span("multicity_draft", stop_count=len(body.stops)):
        trip = await save_workspace(session, user, None, body)
        return await workspace(session, trip)


@router.get("/{trip_id}")
async def get(trip_id: int, user: CurrentUser, session: SessionDep, offers: bool = False, refresh: bool = False):
    require_enabled()
    trip = await load_trip(session, user.id, trip_id)
    return await workspace(session, trip, offers=offers, refresh=refresh)


@router.put("/{trip_id}")
async def update(trip_id: int, body: WorkspaceEdit, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip = await load_trip(session, user.id, trip_id)
    with perf.span("multicity_draft", stop_count=len(body.stops)):
        trip = await save_workspace(session, user, trip, body)
        return await workspace(session, trip)


async def _parts(session, user, trip_id, revision, *, lock):
    trip = await load_trip(session, user.id, trip_id, lock=lock)
    _check_revision(trip, revision)
    stops, legs = await chain(session, trip_id)
    return trip, stops, legs


def _find(items, key):
    found = next((row for row in items if row.id == key), None)
    if not found:
        raise HTTPException(404, "Остановка или переезд не найдены.")
    return found


async def _finish(session, user, trip, *, offers=False):
    trip_id = trip.id
    _revision(trip)
    await session.commit()
    return await workspace(session, await load_trip(session, user.id, trip_id), offers=offers)


def _change_travel(trip, stops, legs, leg, travel):
    if (leg.travel or {}).get("booked"):
        _problem("Этот билет отмечен как забронированный. "
                 "Сначала снимите отметку, если бронирование больше не действует.",
                 code="protected")
    s, leg_views = [stop_dict(x) for x in stops], [leg_dict(x) for x in legs]
    changed = [{**x, "travel": travel} if x["id"] == leg.id else x for x in leg_views]
    if travel and travel.get("departure_at"):
        try:
            leg_times({**leg_dict(leg), "travel": travel})
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "Проверьте время отправления и прибытия.") from exc
    _compare_conflicts(trip, s, leg_views, s, changed)
    leg.travel = travel


@router.put("/{trip_id}/legs/{leg_id}/manual")
async def manual_leg(trip_id: int, leg_id: str, body: TravelInput, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=True)
    leg = _find(legs, leg_id)
    if body.arrival and not body.departure or body.departure and not (body.arrival or body.duration):
        raise HTTPException(422, "Укажите отправление и прибытие или отправление и длительность.")
    if not (body.departure or body.duration):
        raise HTTPException(422, "Укажите время или длительность.")
    if body.departure and not trip.start_date:
        raise HTTPException(422, "Сначала укажите дату начала поездки.")
    dep, arr = body.departure, body.arrival
    if dep and not arr:
        try:
            arr = (instant(dep.isoformat(), leg.origin["tz"]) + timedelta(minutes=body.duration)).astimezone(
                ZoneInfo(leg.destination["tz"]))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    travel = {"source": "manual", "mode": body.mode, "number": body.label, "duration_min": body.duration,
              "departure_at": dep.isoformat() if dep else None, "arrival_at": arr.isoformat() if arr else None}
    _change_travel(trip, stops, legs, leg, travel)
    return await _finish(session, user, trip, offers=True)


@router.post("/{trip_id}/legs/{leg_id}/choose")
async def choose_leg(trip_id: int, leg_id: str, body: OfferSelection, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=False)
    leg = _find(legs, leg_id)
    spans = _spans(trip, [stop_dict(s) for s in stops])
    args = leg_args(leg_dict(leg), _leg_day(trip, leg_dict(leg), spans), trip.meta["multicity"]["travelers"])
    item = offer_from_cache("tickets", args, body.key, body.item_id)
    if not item or item.get("schedule_only"):
        _problem("Предложение устарело или доступно только расписание. Обновите поиск.", code="offer")
    choice = _public_item(item)
    if not choice.get("departure_at") or not choice.get("arrival_at"):
        raise HTTPException(422, "Поставщик не указал точное время этого переезда.")
    if item.get("checkout_ref") or not choice.get("url"):
        choice["url"] = await checkout_link(item)
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=True)
    _change_travel(trip, stops, legs, _find(legs, leg_id), {**_public_item(choice), "source": "ticket"})
    return await _finish(session, user, trip, offers=True)


@router.delete("/{trip_id}/legs/{leg_id}/choice")
async def clear_leg(trip_id: int, leg_id: str, revision: int, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, revision, lock=True)
    leg = _find(legs, leg_id)
    if (leg.travel or {}).get("booked"):
        _problem("Сначала снимите отметку о бронировании.", code="protected")
    leg.travel = None
    return await _finish(session, user, trip, offers=True)


def _change_stay(trip, stops, legs, stop, stay):
    if (stop.stay or {}).get("booked"):
        _problem("Сначала снимите отметку о бронировании жилья.", code="protected")
    s, leg_views = [stop_dict(x) for x in stops], [leg_dict(x) for x in legs]
    spans = _spans(trip, s)
    if not spans or not stay["check_in"] < stay["check_out"]:
        raise HTTPException(422, "Укажите даты поездки и корректные даты проживания.")
    first, last = lodging_dates(stop_dict(stop), spans, leg_views, s)
    if stay["check_in"] < first.isoformat() or stay["check_out"] > last.isoformat():
        raise HTTPException(422, "Жильё должно попадать в даты этой остановки.")
    _compare_conflicts(trip, s, leg_views, [{**x, "stay": stay} if x["id"] == stop.id else x for x in s], leg_views)
    stop.stay = stay


@router.put("/{trip_id}/stops/{stop_id}/stay")
async def manual_stay(trip_id: int, stop_id: str, body: StayInput, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=True)
    _change_stay(trip, stops, legs, _find(stops, stop_id),
                 {**body.model_dump(mode="json", exclude={"revision"}), "source": "manual"})
    return await _finish(session, user, trip, offers=True)


@router.post("/{trip_id}/stops/{stop_id}/choose-stay")
async def choose_stay(trip_id: int, stop_id: str, body: OfferSelection, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=False)
    stop = _find(stops, stop_id)
    views = [stop_dict(s) for s in stops]
    spans = _spans(trip, views)
    dates = lodging_dates(stop_dict(stop), spans, [leg_dict(x) for x in legs], views) if spans else None
    args = hotel_args(stop_dict(stop), *dates, trip.meta["multicity"]["travelers"]) if dates else None
    item = offer_from_cache("hotels", args, body.key, body.item_id)
    if not item:
        _problem("Предложение устарело. Обновите поиск.", code="offer")
    choice = _public_item(item)
    if item.get("checkout_ref") or not choice.get("url"):
        choice["url"] = await checkout_link(item)
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=True)
    _change_stay(trip, stops, legs, _find(stops, stop_id),
                 {**_public_item(choice), "check_in": args["check_in"], "check_out": args["check_out"],
                  "source": "offer", "approximate": True})
    return await _finish(session, user, trip, offers=True)


@router.delete("/{trip_id}/stops/{stop_id}/stay")
async def clear_stay(trip_id: int, stop_id: str, revision: int, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, _ = await _parts(session, user, trip_id, revision, lock=True)
    stop = _find(stops, stop_id)
    if (stop.stay or {}).get("booked"):
        _problem("Сначала снимите отметку о бронировании жилья.", code="protected")
    stop.stay = None
    return await _finish(session, user, trip, offers=True)


@router.patch("/{trip_id}/booked/{kind}/{key}")
async def booked(trip_id: int, kind: Literal["leg", "stay"], key: str, body: BookedInput,
                 user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=True)
    row = _find(legs if kind == "leg" else stops, key)
    field = "travel" if kind == "leg" else "stay"
    saved = getattr(row, field)
    if not saved:
        raise HTTPException(409, "Сначала сохраните предложение.")
    setattr(row, field, {**saved, "booked": body.booked})
    return await _finish(session, user, trip, offers=True)


@router.post("/{trip_id}/pins", status_code=201)
async def pin(trip_id: int, body: PinInput, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=False)
    stop = _find(stops, body.stop_id)
    if body.day > stop.days:
        raise HTTPException(422, "Выберите день этой остановки.")
    if body.time and not trip.start_date:
        raise HTTPException(422, "Сначала укажите даты поездки.")
    groups = await city_places(session, [stop.city], user_id=user.id)
    row = next((x for x in groups[0]["items"] if x["id"] == body.place_id), None)
    if not row and body.name:
        place = await find_place(body.name, "sight", stop.city["query"])
        if place and valid_coords(place):
            row = {**place, "title": place.get("name") or body.name, "description": place.get("summary"),
                   "url": place.get("wiki_url") or place.get("map_url"), "id": None}
    if not row:
        raise HTTPException(422, "Не удалось подтвердить место в этом городе.")
    trip, stops, legs = await _parts(session, user, trip_id, body.revision, lock=True)
    idx = next(i for i, x in enumerate(stops) if x.id == body.stop_id)
    fixed = trip.start_date + timedelta(days=sum(x.days for x in stops[:idx]) + body.day - 1) if body.time else None
    if body.time:
        s, leg_views = [stop_dict(x) for x in stops], [leg_dict(x) for x in legs]
        _compare_conflicts(trip, s, leg_views, s, leg_views,
                           extra_pins=[{"id": "new", "stop_id": stop.id, "day": body.day,
                                        "title": row["title"], "time": body.time.isoformat()[:5],
                                        "duration": body.duration, "fixed_date": fixed.isoformat()}])
    session.add(TripItem(trip_id=trip.id, stop_id=stop.id, day=body.day, position=0, kind="place",
                         title=row["title"][:255], description=row.get("description"),
                         lat=row["lat"], lon=row["lon"], start_time=body.time,
                         url=row.get("url"), data={"place_id": row["id"], "multi_day": body.day,
                         "fixed_date": fixed.isoformat() if fixed else None, "duration_min": body.duration,
                         "photo": row.get("photo"), "photo_credit": row.get("photo_credit"),
                         "photo_source": row.get("photo_source")}))
    return await _finish(session, user, trip)


@router.delete("/{trip_id}/pins/{item_id}")
async def remove_pin(trip_id: int, item_id: int, revision: int, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, _, _ = await _parts(session, user, trip_id, revision, lock=True)
    item = next((x for x in trip.items if x.id == item_id and x.stop_id), None)
    if not item:
        raise HTTPException(404, "Место не найдено.")
    await session.delete(item)
    return await _finish(session, user, trip)


@router.patch("/{trip_id}/pins/{item_id}/unpin")
async def unpin(trip_id: int, item_id: int, body: RevisionInput, user: CurrentUser, session: SessionDep):
    require_enabled()
    trip, _, _ = await _parts(session, user, trip_id, body.revision, lock=True)
    item = next((x for x in trip.items if x.id == item_id and x.stop_id), None)
    if not item:
        raise HTTPException(404, "Место не найдено.")
    item.start_time = None
    item.data = {k: v for k, v in (item.data or {}).items() if k != "fixed_date"}
    return await _finish(session, user, trip)
