import asyncio
import re
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Literal
from uuid import uuid4

import emoji
from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import selectinload

from app import booking_options, booking_search, llm_obs, perf, prefetch, route_history
from app import workspace_versions as versions
from app.agent import apply_plan, session_trip_items
from app.booking_filters import BookingFilters, filter_patch
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.llm import LLMError, complete_json
from app.map_locations import mappable, resolve_locations
from app.models import Trip, TripItem, TripVersion
from app.places import enrich_ideas
from app.route_templates import load_template
from app.scheduling import build_schedule
from app.scheduling import service as scheduler
from app.scheduling.config import EDITABLE_BREAKS, MAX_SELECTED_PLACES
from app.schemas import (
    PackingCustom,
    PackingId,
    PackingState,
    TripAppearance,
    TripAppearanceUpdate,
    TripCreate,
    TripDetail,
    TripItemCreate,
    TripItemOut,
    TripItemUpdate,
    TripOut,
    TripSummary,
    TripUpdate,
)
from app.single_city import validate_city, visible_trip
from app.trip_appearance import present_trip, present_trip_summaries, present_trips
from app.tutu import TutuError
from app.web_place_geocoding import cached_web_location, resolve_web_locations

router = APIRouter(prefix="/trips", tags=["trips"])


async def _get_own_trip(
    session: SessionDep, user: CurrentUser, trip_id: int, with_items: bool = False, *, lock: bool = False
) -> Trip:
    query = select(Trip).where(Trip.id == trip_id, Trip.user_id == user.id, Trip.deleted_at.is_(None))
    if with_items:
        query = query.options(selectinload(Trip.items))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    trip = await session.scalar(query)
    if trip is None or not visible_trip(trip):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
    return trip


def _require_single_city(trip: Trip) -> None:
    if getattr(trip, "route_revision", 0):
        raise HTTPException(409, "Выберите поездку в один город.")


async def _get_own_item(session: SessionDep, user: CurrentUser, trip_id: int, item_id: int) -> TripItem:
    item = await session.scalar(
        select(TripItem)
        .join(Trip)
        .where(TripItem.id == item_id, TripItem.trip_id == trip_id, Trip.user_id == user.id, Trip.deleted_at.is_(None))
    )
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return item


# --- Trips ---


@router.get("", response_model=list[TripOut])
async def list_trips(user: CurrentUser, session: SessionDep):
    result = await session.scalars(
        select(Trip)
        .where(Trip.user_id == user.id, Trip.deleted_at.is_(None), Trip.route_revision == 0)
        .order_by(Trip.created_at.desc())
    )
    return await present_trips(session, [trip for trip in result.all() if visible_trip(trip)], TripOut)


@router.get("/summaries", response_model=list[TripSummary])
async def list_trip_summaries(user: CurrentUser, session: SessionDep):
    return await present_trip_summaries(session, user)


@lru_cache(maxsize=1)
def _emoji_catalog() -> list[tuple[str, str]]:
    emoji.config.load_language("ru")
    visible = {emoji.STATUS["fully_qualified"], emoji.STATUS["component"]}
    return [
        (glyph, (data.get("ru") or data["en"]).strip(":").replace("_", " "))
        for glyph, data in emoji.EMOJI_DATA.items()
        if data["status"] in visible
    ]


@router.get("/icons", response_model=list[tuple[str, str]])
async def list_trip_icons(user: CurrentUser):
    return _emoji_catalog()


@router.post("", response_model=TripDetail, status_code=status.HTTP_201_CREATED)
async def create_trip(body: TripCreate, user: CurrentUser, session: SessionDep):
    validate_city(body.destination)
    trip = Trip(user_id=user.id, **body.model_dump())
    session.add(trip)
    await session.flush()
    trip = await versions.reload_trip(session, trip.id)
    await route_history.record(session, trip, None, "Поездка создана")
    await session.commit()
    prefetch.after_form(booking_search.trip_brief(trip, user.preferences))
    return await present_trip(session, trip)


@router.get("/{trip_id}", response_model=TripDetail)
async def get_trip(trip_id: int, user: CurrentUser, session: SessionDep):
    return await present_trip(session, await _get_own_trip(session, user, trip_id, with_items=True))


class MapLocationOut(BaseModel):
    id: int
    title: str
    location_name: str | None
    lat: float
    lon: float


class MapLocationsRequest(BaseModel):
    item_ids: list[int] = Field(default_factory=list, max_length=360)
    include_web_budget: bool = False


class MapLocationBatchOut(BaseModel):
    locations: list[MapLocationOut]
    web_search_max_items: int


@router.post("/{trip_id}/map-locations", response_model=list[MapLocationOut] | MapLocationBatchOut)
async def repair_map_locations(
    trip_id: int,
    user: CurrentUser,
    session: SessionDep,
    web_search: bool = False,
    body: MapLocationsRequest | None = None,
):
    """Backfill real POI coordinates without regenerating the itinerary."""
    trip = await _get_own_trip(session, user, trip_id, with_items=True)
    _require_single_city(trip)
    city = trip.destination
    missing = [
        dict(
            id=item.id,
            title=item.title,
            location_name=item.location_name,
            kind=item.kind,
            lat=item.lat,
            lon=item.lon,
            data=item.data,
        )
        for item in trip.items
        if item.kind != "note"
        and not (item.data or {}).get("without_point")
        and not mappable({"lat": item.lat, "lon": item.lon})
    ]
    if web_search:
        selected = set(body.item_ids if body else [])
        matched = await resolve_web_locations(
            city, [item for item in missing if item["id"] in selected], trip_id=trip_id
        )
        resolved = [
            (
                item,
                float(row["lat"]),
                float(row["lon"]),
                {
                    "coordinate_source": row["source"],
                    "coordinate_source_url": row["url"],
                },
            )
            for item, row in matched
        ]
    else:
        # Consult the shared verified index before paying for a new search or
        # calling the ordinary external geocoders. Reuse the source provenance.
        remaining, resolved = [], []
        for item in missing:
            row = await cached_web_location(city, item)
            if row:
                resolved.append(
                    (
                        item,
                        float(row["lat"]),
                        float(row["lon"]),
                        {
                            "coordinate_source": row["source"],
                            "coordinate_source_url": row["url"],
                        },
                    )
                )
            else:
                remaining.append(item)
        resolved += [
            (item, lat, lon, None) for item, lat, lon in await resolve_locations(session, city, remaining, trip.meta)
        ]
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    before = versions.snapshot(trip)
    result = []
    for item, lat, lon, provenance in resolved:
        values = {"lat": lat, "lon": lon}
        if provenance:
            # Preserve other route metadata even if edited while searching.
            values["data"] = TripItem.data.op("||")(literal(provenance, type_=JSONB))
        # The lookup can await external data. Never overwrite a concurrent edit,
        # an explicitly chosen coordinate, or a trip whose destination changed.
        updated = await session.execute(
            update(TripItem)
            .where(
                TripItem.id == item["id"],
                TripItem.trip_id == trip_id,
                TripItem.title == item["title"],
                TripItem.location_name.is_not_distinct_from(item["location_name"]),
                TripItem.lat.is_not_distinct_from(item["lat"]),
                TripItem.lon.is_not_distinct_from(item["lon"]),
                TripItem.kind == item["kind"],
                select(Trip.id)
                .where(
                    Trip.id == trip_id,
                    Trip.user_id == user.id,
                    Trip.deleted_at.is_(None),
                    Trip.destination.is_not_distinct_from(city),
                )
                .exists(),
            )
            .values(**values)
            .returning(TripItem.id)
        )
        if updated.scalar_one_or_none() is not None:
            result.append(
                MapLocationOut(
                    id=item["id"], title=item["title"], location_name=item["location_name"], lat=lat, lon=lon
                )
            )
    if result:
        trip = await versions.reload_trip(session, trip_id)
        await route_history.record(session, trip, before, "Уточнены координаты мест")
        await session.commit()
    perf.event(
        "map_locations_completed",
        trip_id=trip_id,
        web_search=web_search,
        missing_count=len(missing),
        resolved_count=len(resolved),
        saved_count=len(result),
    )
    if body and body.include_web_budget and not web_search:
        settings = get_settings()
        limit = (
            max(0, min(12, settings.places_web_search_max_items))
            if settings.places_enabled and settings.places_web_search_enabled and settings.polza_api_key
            else 0
        )
        return MapLocationBatchOut(locations=result, web_search_max_items=limit)
    return result


@router.patch("/{trip_id}", response_model=TripDetail)
async def update_trip(trip_id: int, body: TripUpdate, user: CurrentUser, session: SessionDep):
    validate_city(body.destination)
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    changes = body.model_dump(exclude_unset=True)
    start, end = changes.get("start_date", trip.start_date), changes.get("end_date", trip.end_date)
    if start and end and end < start:
        raise HTTPException(422, "Дата окончания раньше даты начала.")
    if start and end and any(row.day > (end - start).days + 1 for row in trip.items):
        raise HTTPException(409, "Сначала перенесите места из удаляемых дней.")
    for field, value in changes.items():
        setattr(trip, field, value)
    # R9: правка параметров поездки синхронизирует бриф — иначе агент видит старые даты/город.
    brief = (trip.meta or {}).get("brief")
    synced = {k: changes[k] for k in ("destination", "start_date", "end_date") if k in changes}
    if isinstance(brief, dict) and synced:
        brief = {**brief, **{k: v.isoformat() if isinstance(v, date) else v for k, v in synced.items()}}
        trip.meta = {**(trip.meta or {}), "brief": brief}
    if changes.keys() & {"start_date", "end_date", "destination"}:
        trip = await scheduler.recalculate(session, trip, before)
    else:
        await route_history.record(session, trip, before)
    await session.commit()
    prefetch.after_form(booking_search.trip_brief(trip, user.preferences))
    session.expire(trip)
    return await present_trip(session, await _get_own_trip(session, user, trip_id, with_items=True))


@router.patch("/{trip_id}/appearance", response_model=TripAppearance)
async def update_appearance(trip_id: int, body: TripAppearanceUpdate, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, lock=True)
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(trip, field, value)
    await session.commit()
    return trip


@router.delete("/{trip_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trip(trip_id: int, user: CurrentUser, session: SessionDep):
    trip = await session.scalar(
        select(Trip).where(Trip.id == trip_id, Trip.user_id == user.id, Trip.route_revision == 0).with_for_update()
    )
    if trip is None or not visible_trip(trip):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trip not found")
    if trip.deleted_at is None:
        trip.deleted_at = datetime.now(UTC)
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Персональный список вещей: изменения хранятся отдельно от маршрута ---


class PackingChange(BaseModel):
    operation: Literal["add", "check", "remove"]
    item_id: PackingId | None = None
    checked: bool | None = None
    name: str | None = Field(default=None, max_length=120)


@router.patch("/{trip_id}/packing", response_model=PackingState)
async def update_packing(trip_id: int, body: PackingChange, user: CurrentUser, session: SessionDep):
    # Lock the owned row so simultaneous checklist edits merge rather than overwrite.
    trip = await _get_own_trip(session, user, trip_id, lock=True)
    pack = PackingState.model_validate(trip.packing_state or {})
    if body.operation == "add":
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(422, "Введите название вещи")
        if len(pack.custom) >= 150:
            raise HTTPException(409, "Достигнут лимит добавленных вещей")
        if any(x.name.casefold() == name.casefold() for x in pack.custom):
            return pack
        pack.custom.append(PackingCustom(id="custom-" + uuid4().hex, name=name))
    else:
        item_id = body.item_id
        if not item_id:
            raise HTTPException(422, "Не указана вещь")
        is_custom = item_id.startswith("custom-")
        exists = any(x.id == item_id for x in pack.custom)
        if is_custom and not exists:
            return pack
        if body.operation == "check":
            if body.checked is None:
                raise HTTPException(422, "Не указана отметка")
            if item_id not in pack.removed:
                if body.checked and item_id not in pack.checked:
                    if len(pack.checked) >= 250:
                        raise HTTPException(409, "Достигнут лимит отметок")
                    pack.checked.append(item_id)
                elif not body.checked:
                    pack.checked = [x for x in pack.checked if x != item_id]
        else:
            if is_custom:
                pack.custom = [x for x in pack.custom if x.id != item_id]
            elif item_id not in pack.removed:
                if len(pack.removed) >= 250:
                    raise HTTPException(409, "Достигнут лимит удалённых рекомендаций")
                pack.removed.append(item_id)
            pack.checked = [x for x in pack.checked if x != item_id]
    trip.packing_state = pack.model_dump(mode="json")
    await session.commit()
    return pack


# --- Trip items (пункты маршрута) ---


@router.post("/{trip_id}/items", response_model=TripItemOut, status_code=status.HTTP_201_CREATED)
async def add_item(trip_id: int, body: TripItemCreate, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    item = TripItem(trip_id=trip_id, **body.model_dump())
    if item.kind in scheduler.VISIT_KINDS:
        scheduler.fixed_time(item, body.start_time)
    session.add(item)
    await scheduler.recalculate(session, trip, before, only_day=item.day)
    await session.commit()
    await session.refresh(item)
    return item


@router.patch("/{trip_id}/items/{item_id}", response_model=TripItemOut)
async def update_item(trip_id: int, item_id: int, body: TripItemUpdate, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    item = await _get_own_item(session, user, trip_id, item_id)
    original_day = item.day
    changes = body.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(item, field, value)
    if "start_time" in changes:
        scheduler.fixed_time(item, body.start_time)
    await scheduler.recalculate(session, trip, before, only_day={original_day, item.day})
    await session.commit()
    await session.refresh(item)
    return item


@router.delete("/{trip_id}/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_item(trip_id: int, item_id: int, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    item = await _get_own_item(session, user, trip_id, item_id)
    await session.delete(item)
    await scheduler.recalculate(session, trip, before, only_day=item.day)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Выбор билета или отеля из показанных вариантов (без запроса к агенту) ---


class BookingSearchRequest(BaseModel):
    split: bool = False
    refresh: bool = False
    enhanced: bool = False


@router.post("/{trip_id}/booking-search")
async def search_booking_offers(
    trip_id: int, user: CurrentUser, session: SessionDep, body: BookingSearchRequest | None = None
):
    trip = await _get_own_trip(session, user, trip_id)
    _require_single_city(trip)
    brief = booking_search.trip_brief(trip, user.preferences)
    if body and body.enhanced:
        return booking_options.snapshot(brief, refresh=body.refresh, split=body.split)
    return booking_search.search_snapshot(brief, refresh=bool(body and body.refresh))


@router.patch("/{trip_id}/booking-filters", response_model=TripDetail)
async def update_booking_filters(trip_id: int, body: BookingFilters, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, lock=True)
    _require_single_city(trip)
    meta = dict(trip.meta or {})
    try:
        meta["booking_filters"] = filter_patch(meta.get("booking_filters"), body)
    except ValueError as exc:
        raise HTTPException(422, "Проверьте диапазон времени поиска.") from exc
    trip.meta = meta
    await session.commit()
    session.expire(trip)
    return await present_trip(session, await _get_own_trip(session, user, trip_id, with_items=True))


class HotelDetailsRequest(BaseModel):
    item_id: str = Field(min_length=1, max_length=200)
    search_key: str | None = None
    enhanced: bool = False


@router.post("/{trip_id}/booking-hotel-details")
async def get_booking_hotel_details(trip_id: int, body: HotelDetailsRequest, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id)
    _require_single_city(trip)
    try:
        brief = booking_search.trip_brief(trip, user.preferences)
        saved = (trip.meta or {}).get("hotel_choice")
        if body.enhanced and (not saved or str(saved.get("id")) != body.item_id):
            result = await booking_options.details(brief, body.item_id, body.search_key)
        else:
            result = await booking_search.hotel_details(brief, body.item_id, body.search_key, saved=saved)
    except TutuError:
        raise HTTPException(502, "Туту временно не вернул детали отеля") from None
    if result is None:
        raise HTTPException(404, "Предложение недоступно. Обновите поиск.")
    return result


class ChoiceUpdate(BaseModel):
    kind: Literal["hotel", "outbound", "return", "roundtrip"]
    item_id: str = Field(min_length=1, max_length=200)
    search_key: str | None = Field(default=None, max_length=64)
    enhanced: bool = False


@router.patch("/{trip_id}/choice", response_model=TripDetail)
async def set_choice(trip_id: int, body: ChoiceUpdate, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, with_items=True, lock=True)
    _require_single_city(trip)
    brief = booking_search.trip_brief(trip, user.preferences)
    if prefetch.booking_dates(brief)[1]:
        raise HTTPException(422, "Укажите точные даты поездки перед выбором билета или отеля.")
    if body.enhanced or body.kind == "roundtrip":
        if not body.search_key:
            raise HTTPException(422, "Обновите поиск перед выбором предложения.")
        # Release the row while obtaining provider links. Re-check the current search before writing.
        await session.commit()
        selection = await booking_options.select_offer(brief, body.kind, body.item_id, body.search_key)
        session.expire(trip)
        trip = await _get_own_trip(session, user, trip_id, True, lock=True)
        if booking_search.trip_brief(trip, user.preferences) != brief:
            raise HTTPException(409, "Параметры поездки изменились. Обновите поиск.")
        if not selection:
            raise HTTPException(404, "Предложение недоступно. Обновите поиск.")
        before = versions.snapshot(trip)
        booking_options.apply_selection(trip, selection)
        if selection.get("tickets") and not booking_options.compatible_legs(trip.meta["ticket_choice"]):
            raise HTTPException(409, "Обратный рейс отправляется до прибытия. Выберите другое время.")
        trip = await scheduler.recalculate(session, trip, before)
        await session.commit()
        session.expire(trip)
        return await present_trip(session, await _get_own_trip(session, user, trip_id, with_items=True))
    meta = dict(trip.meta or {})
    if body.kind == "hotel":
        items = (meta.get("hotels") or {}).get("items") or []
    else:
        items = ((meta.get("tickets") or {}).get(body.kind) or {}).get("items") or []
    chosen = next((i for i in items if str(i.get("id")) == body.item_id), None)
    if body.search_key:
        brief = booking_search.trip_brief(trip, user.preferences)
        await session.commit()
        chosen = await booking_search.choose_offer(brief, body.kind, body.item_id, body.search_key)
        # A checkout link may require external IO; re-read the row before writing.
        trip = await session.scalar(
            select(Trip)
            .where(Trip.id == trip_id, Trip.user_id == user.id, Trip.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if trip is None:
            raise HTTPException(404, "Trip not found")
        if booking_search.trip_brief(trip, user.preferences) != brief:
            raise HTTPException(409, "Параметры поездки изменились. Обновите поиск.")
        meta = dict(trip.meta or {})
    if chosen is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Вариант недоступен. Обновите поиск.")
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    before = versions.snapshot(trip)
    meta = dict(trip.meta or {})
    if body.kind == "hotel":
        from app.stay import fits

        block = meta.get("hotels") or {}
        chosen = {**{k: block.get(k) for k in ("check_in", "check_out", "adults")}, **chosen}
        current = booking_search.trip_brief(trip, user.preferences)
        # Old offer cards lack stay fields. They refer to the original trip
        # interval only and must never be silently re-priced for fewer nights.
        chosen["check_in"] = chosen.get("check_in") or str(trip.start_date or "")
        chosen["check_out"] = chosen.get("check_out") or str(trip.end_date or "")
        if not fits(current, chosen):
            raise HTTPException(409, "Время прибытия или даты изменились. Обновите поиск отелей.")
        meta["hotel_choice"] = chosen
    else:
        meta["ticket_choice"] = {**(meta.get("ticket_choice") or {}), body.kind: chosen}
    trip.meta = meta
    trip = await scheduler.recalculate(session, trip, before)
    await session.commit()
    return await present_trip(session, trip)


# --- Отметка «Забронировано» для выбранного билета или отеля ---


class BookedUpdate(BaseModel):
    kind: Literal["hotel", "outbound", "return"]
    booked: bool = True


@router.patch("/{trip_id}/booked", response_model=TripDetail)
async def set_booked(trip_id: int, body: BookedUpdate, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, with_items=True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    meta = dict(trip.meta or {})
    if body.kind == "hotel":
        if not meta.get("hotel_choice"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hotel is not chosen")
        meta["hotel_choice"] = {**meta["hotel_choice"], "booked": body.booked}
    else:
        choice = dict(meta.get("ticket_choice") or {})
        if body.kind not in choice:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket is not chosen")
        linked = choice[body.kind].get("roundtrip_id")
        for direction, ticket in choice.items():
            if direction == body.kind or (linked and ticket and ticket.get("roundtrip_id") == linked):
                choice[direction] = {**ticket, "booked": body.booked}
        meta["ticket_choice"] = choice
    trip.meta = meta
    trip = await scheduler.recalculate(session, trip, before)
    await session.commit()
    return await present_trip(session, trip)


# --- Реальные места для идей (Википедия + OpenStreetMap) ---


@router.post("/{trip_id}/ideas/places", response_model=TripDetail)
async def find_idea_places(trip_id: int, user: CurrentUser, session: SessionDep):
    """Находит фото, координаты и адрес для идей, которые ещё не проверяли. Повторно не ищет."""
    trip = await _get_own_trip(session, user, trip_id, with_items=True)
    _require_single_city(trip)
    meta = dict(trip.meta or {})
    ideas = [dict(i) for i in meta.get("ideas") or []]
    city = (meta.get("brief") or {}).get("destination") or trip.destination or ""
    if get_settings().places_enabled and ideas and any(not i.get("place_checked") for i in ideas):
        meta["ideas"] = await enrich_ideas(ideas, str(city))
        await _get_own_trip(session, user, trip_id, lock=True)
        trip.meta = meta
        await session.commit()
        session.expire(trip)
    return await _get_own_trip(session, user, trip_id, with_items=True)


# --- Workspace: direct edits, real catalog templates, previous version ---


class Parameters(BaseModel):
    destination: str = Field(min_length=1, max_length=255)
    origin: str = Field(default="", max_length=255)
    start_date: date | None = None
    days: int = Field(ge=1, le=60)
    travelers: int = Field(ge=1, le=60)
    interests: list[str] = Field(default_factory=list, max_length=15)
    notes: str = Field(default="", max_length=300)
    budget: str = Field(default="", max_length=100)
    country: str | None = Field(default=None, max_length=255)
    region: str | None = Field(default=None, max_length=255)
    pace: str | None = Field(default=None, max_length=100)
    confirm: bool = False


@router.patch("/{trip_id}/parameters", response_model=TripDetail)
async def update_parameters(trip_id: int, body: Parameters, user: CurrentUser, session: SessionDep):
    validate_city(body.destination, body.country, body.region)
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    meta = dict(trip.meta or {})
    brief = dict(meta.get("brief") or {})
    end = body.start_date + timedelta(days=body.days - 1) if body.start_date else None
    changed_city = (trip.destination or "").strip().casefold() != body.destination.strip().casefold()
    changed_dates = trip.start_date != body.start_date or trip.end_date != end
    changed_days = str(brief.get("days") or max([1] + [i.day for i in trip.items])) != str(body.days)
    if (changed_city or changed_dates or changed_days) and trip.items and not body.confirm:
        raise HTTPException(409, "Подтвердите изменение направления или дат")
    if changed_city and trip.items:
        raise HTTPException(409, "Для смены города с готовым маршрутом используйте перестроение через агента")
    if any(i.day > body.days for i in trip.items):
        raise HTTPException(409, "Сначала перенесите места из удаляемых дней или перестройте маршрут через агента")
    brief.update(
        destination=body.destination.strip(),
        origin=body.origin.strip(),
        days=body.days,
        travelers=body.travelers,
        interests=[x.strip()[:60] for x in body.interests if x.strip()],
        notes=body.notes,
        budget=body.budget,
        start_date=body.start_date.isoformat() if body.start_date else None,
        end_date=end.isoformat() if end else None,
    )
    for key in ("country", "region", "pace"):
        value = getattr(body, key)
        if value is not None:
            brief[key] = value.strip()
        elif changed_city and key in ("country", "region"):
            brief.pop(key, None)
    if str((meta.get("brief") or {}).get("travelers") or "") != str(body.travelers):
        brief.pop("companions", None)
    trip.meta = {**meta, "brief": brief}
    if changed_city:
        trip.title = body.destination.strip()
    trip.destination = body.destination.strip()
    trip.start_date = body.start_date
    trip.end_date = end
    trip = await scheduler.recalculate(session, trip, before)
    await session.commit()
    prefetch.after_form(booking_search.trip_brief(trip, user.preferences))
    return await present_trip(session, await versions.reload_trip(session, trip_id))


class UndoRequest(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=64)


@router.post("/{trip_id}/repair", response_model=TripDetail)
async def repair_schedule(trip_id: int, body: UndoRequest, user: CurrentUser, session: SessionDep):
    """Recheck a legacy schedule once per revision. Reading a trip never mutates it."""
    from app.scheduling.repair import persisted_issues, repair, restore_points, summary

    trip = await _get_own_trip(session, user, trip_id, True)
    check_revision(trip, body.expected_revision)
    schedule = (trip.meta or {}).get("schedule") or {}
    if not scheduler.supported(trip) or not schedule:
        return await present_trip(session, trip)
    before = versions.snapshot(trip)
    source, warnings = await asyncio.to_thread(scheduler.input_for, trip)
    original_issues = persisted_issues(schedule, source)
    if not original_issues:
        return await present_trip(session, trip)
    source, coordinates = await restore_points(session, trip, source)
    await session.commit()
    base = await asyncio.to_thread(build_schedule, source)
    result = await asyncio.to_thread(repair, source, base, before["meta"].get("brief") or {})
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    check_revision(trip, body.expected_revision)
    if versions.snapshot(trip) != before:
        raise HTTPException(409, "Маршрут изменился. Обновите страницу.")
    candidate = summary(result)
    candidate["warnings"].extend(asdict(w) for w in warnings)
    if persisted_issues(candidate, source) < original_issues:
        for item in trip.items:
            if item.id in coordinates:
                item.lat, item.lon = coordinates[item.id]
        scheduler.apply_result(trip, source, result, warnings)
        scheduler.bump(trip)
        await route_history.record(session, trip, before, "Автоматически исправлены ошибки расписания")
        versions.remember(trip, before)
    await session.commit()
    return await present_trip(session, trip)


@router.post("/{trip_id}/undo", response_model=TripDetail)
async def undo_workspace(trip_id: int, user: CurrentUser, session: SessionDep, body: UndoRequest | None = None):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    if body:
        check_revision(trip, body.expected_revision)
    _require_single_city(trip)
    trip = await restore_previous(session, trip)
    await session.commit()
    prefetch.after_form(booking_search.trip_brief(trip, user.preferences))
    return await present_trip(session, await versions.reload_trip(session, trip_id))


async def restore_previous(session, trip):
    """Caller holds the trip lock and commits the verified restore."""
    trip_id = trip.id
    record = (trip.meta or {}).get(versions.KEY)
    current = versions.snapshot(trip)
    legacy = {**current, "items": [{k: v for k, v in row.items() if k != "id"} for row in current["items"]]}
    if not record or record.get("after") not in (versions.fingerprint(current), versions.fingerprint(legacy)):
        raise HTTPException(409, "Предыдущая версия недоступна: поездка уже изменилась")
    await versions.restore(session, trip, record["before"])
    trip = await versions.reload_trip(session, trip_id)
    scheduler.bump(trip)
    expected = record["before"]["items"]
    if all("id" in row for row in expected) and versions.snapshot(trip)["items"] != expected:
        raise HTTPException(409, "Не удалось проверить восстановление маршрута.")
    await route_history.record(session, trip, current, "Отменено последнее изменение")
    return trip


_STYLES = {
    "classic": ("Первое знакомство", [], "moderate"),
    "culture": ("История и архитектура", ["История", "Музеи", "Архитектура"], "moderate"),
    "relaxed": ("Без спешки", ["Прогулки", "Парки"], "relaxed"),
}


@router.get("/{trip_id}/templates")
async def route_templates(trip_id: int, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True)
    if not trip.destination:
        return []
    brief = (trip.meta or {}).get("brief") or {}
    days = max(
        1,
        min(
            14,
            int(
                brief.get("days")
                or ((trip.end_date - trip.start_date).days + 1 if trip.start_date and trip.end_date else 3)
            ),
        ),
    )
    result = []
    for key, (title, interests, pace) in _STYLES.items():
        plan = await load_template(session, days, (), trip.destination, interests, pace)
        if plan:
            result.append(
                {
                    "id": key,
                    "title": title,
                    "days": len(plan.days),
                    "places": sum(len(d.items) for d in plan.days),
                    "plan": plan.model_dump(mode="json"),
                }
            )
    return result


class TemplateChoice(BaseModel):
    style: Literal["classic", "culture", "relaxed"]


@router.post("/{trip_id}/templates", response_model=TripDetail)
async def apply_route_template(trip_id: int, body: TemplateChoice, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    brief = (trip.meta or {}).get("brief") or {}
    days = max(
        1,
        min(
            14,
            int(
                brief.get("days")
                or ((trip.end_date - trip.start_date).days + 1 if trip.start_date and trip.end_date else 3)
            ),
        ),
    )
    _, interests, pace = _STYLES[body.style]
    plan = await load_template(session, days, (), trip.destination or "", interests, pace)
    if not plan:
        raise HTTPException(404, "Готовый маршрут для этого города пока недоступен")
    plan.start_date = trip.start_date
    plan.end_date = trip.end_date
    plan.title = trip.title
    plan.destination = trip.destination
    await apply_plan(session, user, trip, plan)
    first = llm_obs.claim_first_plan(trip)
    planned_items = [
        {k: getattr(x, k, None) for k in ("kind", "location_name", "lat", "lon")}
        for x in session_trip_items(session, trip_id)
    ]
    trip.status = "planned"
    trip.meta = {**(trip.meta or {}), "stage": "planned"}
    trip = await scheduler.recalculate(session, trip, before, mode="optimize_trip")
    await session.commit()
    llm_obs.record_trip_planned(
        trip_id, plan, planned_items, route_source="template_manual", expected_days=days, first=first
    )
    return await versions.reload_trip(session, trip_id)


class PhotoRequest(BaseModel):
    image: str = Field(max_length=2800000)
    description: str = Field(default="", max_length=500)


@router.post("/{trip_id}/recognize-place")
async def recognize_place(trip_id: int, body: PhotoRequest, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id)
    if not re.fullmatch(r"data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+", body.image):
        raise HTTPException(422, "Выберите JPG, PNG или WebP размером до 2 МБ")
    try:
        result = await complete_json(
            [
                {
                    "role": "system",
                    "content": "Определи место на фото. Не выдумывай. Верни JSON {name: название или null, "
                    "description: кратко, confident: boolean}. При сомнении confident=false.",
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Город: {trip.destination}. Описание: {body.description}"},
                        {"type": "image_url", "image_url": {"url": body.image}},
                    ],
                },
            ],
            retries=0,
            max_tokens=200,
            label="place_photo",
        )
    except LLMError:
        raise HTTPException(
            503, "Распознавание фото недоступно у текущей модели. Укажите название или ссылку."
        ) from None
    if result.get("confident") is not True or not result.get("name"):
        raise HTTPException(422, "Место не удалось уверенно узнать. Уточните название или описание.")
    return {"name": str(result["name"])[:255], "description": str(result.get("description") or "")[:500]}


class WorkspaceItemChange(BaseModel):
    operation: Literal["delete", "swap", "save", "lock", "unlock_time", "reorder"]
    item_id: int | None = None
    other_id: int | None = None
    day: int | None = Field(default=None, ge=1, le=60)
    title: str | None = Field(default=None, min_length=1, max_length=255)
    start_time: str | None = None
    preferred_time: time | None = None
    category: Literal["sight", "food", "walk", "move", "activity", "nature", "nightlife", "shopping"] = "sight"
    duration_min: int = Field(default=60, ge=1, le=1440)
    candidate_id: str | None = Field(default=None, max_length=255)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    locked: bool | None = None
    lock_time: bool | None = None
    expected_revision: str | None = None
    ordered_ids: list[int] = Field(default_factory=list, max_length=360)
    original_ids: list[int] = Field(default_factory=list, max_length=360)
    before_item_id: int | None = Field(default=None, gt=0)
    slot_start: time | None = None
    check_in_side: Literal["before", "after"] | None = None
    without_point: bool = False
    located_by_agent: bool = False
    protect_schedule: bool = False
    moved_id: int | None = Field(default=None, gt=0)
    pending_placement: bool = False
    address: str | None = Field(default=None, max_length=400)
    description: str | None = Field(default=None, max_length=1500)
    place_url: str | None = Field(default=None, max_length=1024)
    automatic: bool = False
    meal: Literal["lunch", "dinner"] | None = None


async def _editor_candidates(session, trip, query, *, browse=False, local_only=False):
    from app.route_edit import _candidates
    from app.route_template_data import norm, valid_coords

    # A blank query is a ranked city catalogue. If the city is absent from
    # our database, discover a city-wide pool only for the browse operation.
    rows = await _candidates(
        session,
        trip.destination or "",
        (),
        [query] if query and not local_only else [],
        expand=browse and not query,
        country=((trip.meta or {}).get("brief") or {}).get("country"),
    )
    needle = norm(query)
    matches = [
        r
        for r in rows
        if r.get("id")
        and valid_coords(r)
        and (not needle or needle in norm(r["title"]) or needle == norm(r.get("lookup_name")))
    ]
    if needle:
        matches.sort(key=lambda r: norm(r["title"]) != needle and norm(r.get("lookup_name")) != needle)
    return matches


@router.get("/{trip_id}/editor-places")
async def editor_places(
    trip_id: int,
    user: CurrentUser,
    session: SessionDep,
    q: str = Query(default="", max_length=255),
    offset: int = Query(default=0, ge=0, le=10000),
    limit: int = Query(default=40, ge=1, le=500),
):
    from app.attraction_photos import attraction_photo_fallback, attraction_photo_url

    trip = await _get_own_trip(session, user, trip_id)
    rows = await _editor_candidates(session, trip, q.strip(), browse=True)
    results = []
    for row in rows[offset : offset + limit]:
        identifier = str(row["id"])
        external = identifier.startswith(("osm_", "wiki_", "wikipedia_"))
        result = {**row, "id": identifier}
        photo_path = result.pop("photo_path", None)
        if not external:
            result["photo"], result["fallback_photo_credit"] = attraction_photo_fallback(identifier, row["title"])
        results.append(
            {
                **result,
                "source": "external" if external else "catalog",
                "photo_s3": None if external else attraction_photo_url(identifier, photo_path),
            }
        )
    return results


@router.get("/{trip_id}/terminal-points")
async def terminal_points(trip_id: int, user: CurrentUser, session: SessionDep):
    from app.terminals import lookup_station

    trip = await _get_own_trip(session, user, trip_id)
    choices = (trip.meta or {}).get("ticket_choice", {})
    result = {}
    for section in ("outbound", "return"):
        ticket = scheduler.normalize_ticket(choices.get(section), section == "outbound", [], trip.destination)
        if ticket and ticket.rail:
            result[section] = ticket.point.coordinates or await lookup_station(trip.destination, ticket.title)
    return result


@router.get("/{trip_id}/dining")
async def dining_places(
    trip_id: int,
    day: int,
    kind: Literal["restaurant", "cafe"],
    meal: Literal["breakfast", "lunch", "dinner", "snack"],
    user: CurrentUser,
    session: SessionDep,
    key: str | None = None,
):
    from app.nearby_places import dining

    trip = await _get_own_trip(session, user, trip_id, with_items=True)
    return await dining(trip, day, meal, kind, key)


class PlaceQuery(BaseModel):
    query: str = Field(default="", max_length=2048)
    address: str = Field(default="", max_length=400)
    day: int = Field(default=1, ge=1, le=60)
    fill: bool = False
    locate: bool = False


@router.post("/{trip_id}/place-assistant")
async def place_assistant(trip_id: int, body: PlaceQuery, user: CurrentUser, session: SessionDep):
    from app.chat_consultation import answer_question
    from app.nearby_places import resolve_address
    from app.route_template_data import norm, valid_coords

    trip = await _get_own_trip(session, user, trip_id, with_items=True)
    city = trip.destination or ""
    query = body.query.strip()
    if not city or not (query or body.address.strip()):
        raise HTTPException(422, "Укажите город поездки и название или адрес")
    if body.locate or not body.fill:
        from app.place_search import locate, search
        from app.places import city_center

        providers = dict(
            catalog=lambda name: _editor_candidates(session, trip, name, local_only=True),
            geocode=lambda name: resolve_address(city, name),
            center=lambda: city_center(city),
            radius=get_settings().places_radius_km,
            ask=lambda prompt: answer_question(trip, [], prompt, search_places=True, selected_day=body.day),
        )
        if body.locate:
            if not query or len(query) > 255:
                raise HTTPException(422, "Проверьте название места.")
            return await locate(query, body.address.strip(), city, **providers)
        return await search(query or body.address.strip(), city, **providers)
    if body.fill and body.address.strip():
        points = await resolve_address(city, body.address.strip())
        if not points:
            raise HTTPException(422, "Не удалось подтвердить адрес. Уточните его или отметьте точку на карте.")
        for point in points:
            if query:
                point["title"] = query[:255]
            point["description"] = f"{point['title']}, {city}, {point['address']}."
        if not query:
            return {"places": points, "reply": "Проверьте найденный адрес."}
    else:
        points = []
    if body.fill and query and not points:
        local = await _editor_candidates(session, trip, query, local_only=True)
        exact = [item for item in local if norm(item["title"]) == norm(query)]
        if len(exact) == 1:
            found = dict(exact[0])
            found.pop("photo_path", None)
            from app.nearby_places import address_for

            found["address"] = await address_for(found, city)
            return {"places": [found], "reply": "Нашёл в каталоге Remanso."}
    prompt = f"Найди конкретное место «{query}» {body.address} в городе {city}. Уточни тип и адрес."
    agent, cards = await answer_question(trip, [], prompt, search_places=True, selected_day=body.day)
    cards = [p for p in cards if valid_coords(p) and norm(p["city"]) == norm(city)]
    if points:
        # Never attach a similarly named branch at a different address.
        from app.places import _km

        for point in points:
            close = next((p for p in cards if _km((p["lat"], p["lon"]), (point["lat"], point["lon"])) < 0.12), None)
            if close:
                point.update(category=close["category"], description=close.get("description") or point["description"])
        cards = points
    return {"places": cards, "reply": agent.output.reply, "sources": agent.sources or []}


class BatchStop(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    lat: float = Field(ge=-85.051129, le=85.051129)
    lon: float = Field(ge=-180, le=180)
    description: str | None = Field(default=None, max_length=1500)
    address: str | None = Field(default=None, max_length=400)
    category: Literal["sight", "food", "walk", "activity", "nature", "shopping", "nightlife"] = "sight"
    duration_min: int = Field(default=60, ge=5, le=720)
    url: str | None = Field(default=None, max_length=1024)
    photo: str | None = Field(default=None, max_length=1024)
    meal: Literal["lunch", "dinner"] | None = None


class VisitBatch(BaseModel):
    day: int = Field(ge=1, le=60)
    visits: list[BatchStop] = Field(min_length=2, max_length=MAX_SELECTED_PLACES)
    expected_revision: str = Field(min_length=1, max_length=64)
    commit: bool = False
    order: list[int] = Field(default_factory=list, max_length=400)


@router.post("/{trip_id}/visit-batch")
async def visit_batch(trip_id: int, body: VisitBatch, user: CurrentUser, session: SessionDep):
    from app.route_template_data import norm, safe_url, valid_coords

    trip = await _get_own_trip(session, user, trip_id, with_items=True, lock=body.commit)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    source, _ = await asyncio.to_thread(scheduler.input_for, trip)
    if body.day > source.days or not scheduler.supported(trip):
        raise HTTPException(422, "Укажите день поездки")
    before = versions.snapshot(trip)
    existing = [v for v in source.visits if v.day == body.day]
    rows = {r.id: r for r in trip.items if r.day == body.day and r.kind in scheduler.VISIT_KINDS}
    seen = {
        (norm(row.title), round(row.lat, 5), round(row.lon, 5))
        for row in rows.values()
        if row.lat is not None and row.lon is not None
    }
    for index, p in enumerate(body.visits, 1):
        key = (norm(p.title), round(p.lat, 5), round(p.lon, 5))
        if not key[0] or not valid_coords(p.model_dump()) or key in seen:
            raise HTTPException(422, "Проверьте названия, координаты и повторы мест")
        seen.add(key)
        pref = ("19:00" if p.meal == "dinner" else "13:00") if p.category == "food" and p.meal else None
        rows[-index] = TripItem(
            id=-index,
            trip_id=trip_id,
            day=body.day,
            kind="place",
            position=len(existing) + index,
            title=p.title.strip(),
            location_name=p.title.strip(),
            lat=p.lat,
            lon=p.lon,
            url=safe_url(p.url),
            description=p.description,
            data=dict(
                duration_min=p.duration_min,
                manual=True,
                category=p.category,
                address=p.address,
                photo=safe_url(p.photo),
                preferred_time=pref,
                slot_start=pref,
                locked_time=None,
            ),
        )
    if not body.commit:
        visits = tuple(existing + [scheduler.normalize_visit(r, source.timezone) for i, r in rows.items() if i < 0])
        source = replace(source, visits=visits)
        result = await asyncio.to_thread(build_schedule, source, mode="optimize_day", day=body.day)
        day = next(d for d in result.days if d.number == body.day)
        return dict(
            events=[scheduler.encode_event(source, e) for e in day.events],
            order=[v.id for v in day.visits],
            travel=day.travel_minutes,
            unscheduled=[rows[i].title for i in day.unscheduled],
        )
    if set(body.order) != set(rows) or len(body.order) != len(rows):
        raise HTTPException(409, "Состав дня изменился. Повторите расчёт.")
    for pos, identifier in enumerate(body.order):
        row = rows[identifier]
        row.position = pos
        if identifier < 0:
            row.id = None
            session.add(row)
    if trip.status == "draft":
        trip.status = "planned"
        trip.meta = {**(trip.meta or {}), "stage": "planned"}
    trip = await scheduler.recalculate(session, trip, before, only_day=body.day)
    await session.commit()
    return await present_trip(session, trip)


def _new_conflicts(previous, warnings, days):
    from collections import Counter

    def key(w):
        return w["day"], w["code"], tuple(w.get("visit_ids", ()))

    known = Counter(key(w) for w in previous.get("warnings", []) if w.get("hard"))
    for warning in warnings:
        if warning.get("hard") and warning["day"] in days:
            signature = key(warning)
            if known[signature]:
                known[signature] -= 1
            else:
                yield warning["message"]


def edit_conflict(before, trip, days):
    previous = before["meta"].get("schedule") or {}
    schedule = trip.meta.get("schedule") or {}
    reason = next(_new_conflicts(previous, schedule.get("warnings", []), days), None)
    if reason:
        return reason
    unplaced = {i for d in previous.get("days", []) for i in d["unscheduled"]}
    for day in schedule.get("days", []):
        if day["day"] in days and set(day["unscheduled"]) - unplaced:
            return "После правки одно из мест не помещается в расписание с учётом дороги."


@router.post("/{trip_id}/visit-preview")
async def visit_preview(trip_id: int, body: WorkspaceItemChange, user: CurrentUser, session: SessionDep):
    """Evaluate a provisional visit without writing a trip, history entry or revision."""
    from app.route_template_data import valid_coords

    trip = await _get_own_trip(session, user, trip_id, with_items=True)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    existing = next((x for x in trip.items if x.id == body.item_id and x.kind in ("place", "activity")), None)
    if body.item_id is not None and not existing:
        raise HTTPException(409, "Место уже изменилось. Обновите маршрут.")
    if existing and (existing.data or {}).get("confirmed_interval"):
        raise HTTPException(422, "Время подтверждённой экскурсии меняется в бронировании.")
    missing = body.without_point and body.lat is None and body.lon is None
    if (
        body.operation != "save"
        or not body.title
        or not body.day
        or (not missing and not valid_coords({"lat": body.lat, "lon": body.lon}))
        or not scheduler.supported(trip)
    ):
        raise HTTPException(422, "Проверьте параметры посещения")
    source, _ = await asyncio.to_thread(scheduler.input_for, trip)
    if body.day > source.days:
        raise HTTPException(422, "День вне поездки")
    ordered = sorted(
        (v for v in source.visits if v.day == body.day and v.id != body.item_id), key=lambda v: (v.position, v.id)
    )
    index = next((i for i, v in enumerate(ordered) if v.id == body.before_item_id), len(ordered))
    if body.before_item_id and index == len(ordered):
        raise HTTPException(409, "Позиция изменилась. Обновите маршрут.")
    draft = TripItem(
        id=-1,
        day=body.day,
        position=index,
        kind="place",
        title=body.title,
        lat=body.lat,
        lon=body.lon,
        data={
            "manual": True,
            "category": body.category,
            "duration_min": body.duration_min,
            "locked_time": body.start_time if body.lock_time else None,
            "slot_start": body.slot_start,
            "preferred_time": body.preferred_time,
            "check_in_side": body.check_in_side,
            "meal": (existing.data or {}).get("meal") if existing else None,
        },
    )
    from app.scheduling.placement import preview

    day, suggestion = await asyncio.to_thread(
        preview,
        source,
        ordered,
        scheduler.normalize_visit(draft, source.timezone),
        index,
        body.automatic and not body.lock_time,
        body.meal,
    )
    from dataclasses import asdict

    shortage = next(
        (
            w.required_minutes - w.available_minutes
            for w in day.warnings
            if w.code == "INSUFFICIENT_TIME"
            and -1 in w.visit_ids
            and w.required_minutes
            and w.available_minutes is not None
        ),
        None,
    )
    return {
        "events": [scheduler.encode_event(source, e) for e in day.events],
        "shorter_minutes": body.duration_min - shortage if shortage and 0 < shortage < body.duration_min else None,
        "conflicts": list(
            _new_conflicts((trip.meta or {}).get("schedule") or {}, map(asdict, day.warnings), {body.day})
        ),
        "reason": next(
            (w.message for w in day.warnings if -1 in w.visit_ids and w.code != "MISSING_COORDINATES"), None
        ),
        "unscheduled": day.unscheduled,
        "suggestion": suggestion,
    }


@router.post("/{trip_id}/workspace-item", response_model=TripDetail)
async def workspace_item(trip_id: int, body: WorkspaceItemChange, user: CurrentUser, session: SessionDep):
    from datetime import time

    from app.route_template_data import norm, safe_url, valid_coords

    # Serialize manual changes for a trip, including its undo snapshot.
    trip = await _get_own_trip(session, user, trip_id, with_items=True, lock=True)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    before = versions.snapshot(trip)
    item = next((x for x in trip.items if x.id == body.item_id), None)
    if body.item_id is not None and item is None:
        raise HTTPException(404, "Место не найдено")
    if item and item.kind not in ("place", "activity"):
        raise HTTPException(422, "Эту остановку нельзя изменить в редакторе мест")
    days = max(
        1,
        int(((trip.meta or {}).get("brief") or {}).get("days") or 1),
        (trip.end_date - trip.start_date).days + 1 if trip.start_date and trip.end_date else 1,
        *(x.day for x in trip.items),
    )
    affected = set()
    if item:
        affected.add(item.day)
    if body.operation == "reorder" and body.day:
        schedule = (trip.meta or {}).get("schedule")
        saved_day = next((d for d in (schedule or {}).get("days", []) if d["day"] == body.day), None)
        ids = {e["visit_id"] for e in saved_day["events"] if e.get("visit_id")} if saved_day else None
        rows = [x for x in trip.items if x.day == body.day]
        visible = None
        if body.moved_id is not None:
            if body.moved_id not in body.original_ids:
                raise HTTPException(422, "Укажите перемещаемое место")
            # The interface lists unscheduled visits last, regardless of their stored position.
            if saved_day and body.moved_id in saved_day["unscheduled"]:
                visible = [e["visit_id"] for e in saved_day["events"] if e.get("visit_id")]
                visible.extend(saved_day["unscheduled"])
                ids = set(visible)
        if not scheduler.reorder_visits(rows, body.ordered_ids, body.original_ids, ids, visible):
            raise HTTPException(409, "Маршрут изменился. Обновите поездку.")
        if body.moved_id is not None:
            moved = next(row for row in rows if row.id == body.moved_id)
            moved.data = {**(moved.data or {}), "slot_start": None, "check_in_side": None, "pending_placement": False}
        affected.add(body.day)
    elif body.operation == "lock" and item and body.locked is not None:
        item.data = {**(item.data or {}), "locked": body.locked, "locked_day": body.locked}
    elif body.operation == "unlock_time" and item:
        if (item.data or {}).get("confirmed_interval"):
            raise HTTPException(422, "Время подтверждённой экскурсии меняется в бронировании.")
        scheduler.fixed_time(item, None)
    elif body.operation == "delete" and item:
        await session.delete(item)
    elif body.operation == "swap" and item:
        other = next((x for x in trip.items if x.id == body.other_id and x.day == item.day), None)
        if not other or other.id == item.id or other.kind not in ("place", "activity"):
            raise HTTPException(422, "Некорректная позиция")
        item.position, other.position = other.position, item.position
    elif body.operation == "save" and body.day and body.title:
        if item and (item.data or {}).get("confirmed_interval"):
            raise HTTPException(422, "Время подтверждённой экскурсии меняется в бронировании.")
        if body.day > days:
            raise HTTPException(422, "День вне поездки")
        title = body.title.strip()
        if not title:
            raise HTTPException(422, "Укажите название")
        try:
            clock = time.fromisoformat(body.start_time) if body.start_time else None
        except ValueError:
            raise HTTPException(422, "Некорректное время") from None
        if clock and (clock.tzinfo or clock.hour * 60 + clock.minute + body.duration_min > 1440):
            raise HTTPException(422, "Посещение должно закончиться в этот же день")
        candidate = None
        if body.candidate_id:
            if body.candidate_id.startswith("chat:"):
                candidate = next(
                    (
                        r
                        for batch in ((trip.meta or {}).get("chat_place_cards") or {}).values()
                        for r in batch
                        if r.get("id") == body.candidate_id
                    ),
                    None,
                )
            else:
                candidate = next(
                    (
                        r
                        for r in await _editor_candidates(session, trip, title)
                        if str(r.get("id")) == body.candidate_id
                    ),
                    None,
                )
            if not candidate:
                raise HTTPException(422, "Место больше не найдено. Повторите поиск")
            title = candidate["title"][:255]
        manual = body.lat is not None and body.lon is not None
        if body.without_point and (body.candidate_id or body.lat is not None or body.lon is not None):
            raise HTTPException(422, "Укажите точку или выберите добавление без координат.")
        if (
            not body.without_point
            and not candidate
            and not manual
            and (item is None or norm(item.title) != norm(title))
        ):
            exact = [r for r in await _editor_candidates(session, trip, title) if norm(r["title"]) == norm(title)]
            if len(exact) == 1:
                candidate = exact[0]
        if (body.lat is None) != (body.lon is None):
            raise HTTPException(422, "Укажите обе координаты")
        changed_place = (
            item is None
            or norm(item.title) != norm(title)
            or candidate is not None
            or manual
            or (body.without_point and (item.lat is not None or item.lon is not None))
        )
        if manual and not valid_coords({"lat": body.lat, "lon": body.lon}):
            raise HTTPException(422, "Проверьте координаты места")
        if changed_place and not candidate and not manual and not body.without_point:
            raise HTTPException(422, "Выберите найденное место или укажите координаты")
        if body.slot_start and body.slot_start.tzinfo:
            raise HTTPException(422, "Укажите местное время")
        if body.before_item_id is not None and not any(
            row.id == body.before_item_id
            and row.day == body.day
            and row is not item
            and row.kind in ("place", "activity")
            for row in trip.items
        ):
            raise HTTPException(409, "Позиция изменилась. Обновите маршрут.")
        is_new = item is None
        # A second visit is intentional on another day or at a different explicit time.
        if is_new:
            from app.route_edit_data import same_place

            target = candidate or {"title": title, "lat": body.lat, "lon": body.lon}
            requested_time = clock or body.slot_start or body.preferred_time
            for visit in trip.items:
                if visit.day != body.day or visit.kind not in ("place", "activity"):
                    continue
                if requested_time and requested_time != visit.start_time:
                    continue
                saved = dict(title=visit.title, data=visit.data, lat=visit.lat, lon=visit.lon)
                if same_place(saved, target):
                    raise HTTPException(409, "Это место уже есть в маршруте на этот день. Укажите другое время.")
        old_day = item.day if item else body.day
        if is_new:
            item = TripItem(
                trip_id=trip.id,
                day=body.day,
                title=title,
                kind="place",
                position=max((x.position for x in trip.items if x.day == body.day), default=-1) + 1,
                data={},
            )
            session.add(item)
        if changed_place:
            item.lat = float(candidate["lat"]) if candidate else body.lat
            item.lon = float(candidate["lon"]) if candidate else body.lon
            item.location_name = title
            item.description = candidate.get("description") if candidate else None
            item.url = safe_url(candidate.get("url")) if candidate else None
            item.data = {
                "locked": bool((item.data or {}).get("locked_day", (item.data or {}).get("locked"))),
                "locked_time": (item.data or {}).get("locked_time"),
                "preferred_time": (item.data or {}).get("preferred_time"),
                **(
                    {
                        "attraction_id": str(candidate["id"]),
                        **{
                            k: safe_url(candidate[k]) for k in ("wiki_url", "photo", "photo_source") if candidate.get(k)
                        },
                    }
                    if candidate
                    else {}
                ),
            }
        if "address" in body.model_fields_set:
            item.data = {**item.data, "address": (body.address or "").strip()}
        if "description" in body.model_fields_set:
            item.description = (body.description or "").strip() or None
        if manual and body.place_url:
            item.url = safe_url(body.place_url)
        if old_day != body.day:
            item.position = max((x.position for x in trip.items if x.day == body.day), default=-1) + 1
        item.day, item.title = body.day, title
        if body.lock_time is not None or "start_time" in body.model_fields_set:
            scheduler.fixed_time(item, clock if body.lock_time is not False else None)
        if "preferred_time" in body.model_fields_set:
            if body.preferred_time and body.preferred_time.tzinfo:
                raise HTTPException(422, "Укажите местное предпочтительное время.")
            item.data = {
                **(item.data or {}),
                "preferred_time": body.preferred_time.isoformat(timespec="minutes") if body.preferred_time else None,
            }
        if "slot_start" in body.model_fields_set or old_day != body.day or clock:
            item.data = {
                **(item.data or {}),
                "slot_start": body.slot_start.isoformat(timespec="minutes") if body.slot_start and not clock else None,
            }
        if "check_in_side" in body.model_fields_set or old_day != body.day or clock or body.pending_placement:
            item.data = {**item.data, "check_in_side": None if body.pending_placement else body.check_in_side}
        if body.without_point:
            item.data = {**item.data, "without_point": True}
        if not candidate and (manual or body.without_point):
            item.data = {**item.data, "custom_place": True, "located_by_agent": manual and body.located_by_agent}
        if body.pending_placement and (not is_new or clock or body.slot_start or body.preferred_time):
            raise HTTPException(422, "Сохранить без времени можно только новое место без привязки к расписанию.")
        if body.pending_placement or (item.data or {}).get("pending_placement"):
            item.data = {**(item.data or {}), "pending_placement": body.pending_placement}
        if body.lock_time and clock is None:
            raise HTTPException(422, "Укажите точное время.")
        item.data = {**(item.data or {}), "category": body.category, "duration_min": body.duration_min, "manual": True}
        affected.add(body.day)
        if trip.status == "draft":
            trip.status = "planned"
            trip.meta = {**(trip.meta or {}), "stage": "planned"}
    else:
        raise HTTPException(422, "Некорректное изменение")
    trip = await versions.reload_trip(session, trip_id)
    for day in affected:
        rows = sorted((x for x in trip.items if x.day == day), key=lambda x: (x.position, x.id))
        if body.operation == "save" and day == body.day and "before_item_id" in body.model_fields_set:
            rows.remove(item)
            index = next((i for i, row in enumerate(rows) if row.id == body.before_item_id), len(rows))
            rows.insert(index, item)
        for index, row in enumerate(rows):
            row.position = index
    trip = await scheduler.recalculate(
        session, trip, before, only_day=affected, preserve_order=body.operation == "reorder"
    )
    if body.operation == "save" and body.protect_schedule and not body.pending_placement:
        schedule = (trip.meta or {}).get("schedule") or {}
        planned = next((d for d in schedule.get("days", []) if d["day"] == body.day), None)
        if not planned or not any(e.get("visit_id") == item.id for e in planned["events"]):
            raise HTTPException(409, "Место не поместилось. Выберите другой промежуток или сократите посещение.")
        previous = (before.get("meta") or {}).get("schedule") or {}
        conflict = next(_new_conflicts(previous, schedule.get("warnings", []), affected), None)
        if conflict:
            raise HTTPException(409, conflict)
        for day in affected:
            old = next((d for d in previous.get("days", []) if d["day"] == day), {})
            new = next((d for d in schedule.get("days", []) if d["day"] == day), {})
            scheduled = {e.get("visit_id") for e in new.get("events", [])}
            if any(
                e.get("visit_id") and e["visit_id"] != item.id and e["visit_id"] not in scheduled
                for e in old.get("events", [])
            ):
                raise HTTPException(409, "Другое посещение останется без времени. Выберите другой промежуток.")
        if body.check_in_side:
            hotel = next((e for e in planned["events"] if e["kind"] == "check_in"), None)
            visit = next(e for e in planned["events"] if e.get("visit_id") == item.id)
            if (
                not hotel
                or (body.check_in_side == "before" and visit["end"] > hotel["start"])
                or (body.check_in_side == "after" and visit["start"] < hotel["end"])
            ):
                raise HTTPException(409, "Не получается совместить посещение с заселением. Выберите другое время.")
    await session.commit()
    return await present_trip(session, trip)


def check_revision(trip, expected):
    if expected is not None and expected != (trip.meta or {}).get(scheduler.REVISION_KEY, "legacy"):
        raise HTTPException(409, "Поездка изменилась. Обновите маршрут и повторите действие.")


class OptimizeRequest(BaseModel):
    mode: Literal["optimize_day", "optimize_trip"]
    day: int | None = Field(default=None, ge=1)
    expected_revision: str = Field(min_length=1, max_length=64)


async def optimize_itinerary(trip_id, body, user, session):
    trip = await _get_own_trip(session, user, trip_id, True)
    if not scheduler.supported(trip):
        raise HTTPException(422, "Оптимизация доступна для поездки в один город.")
    check_revision(trip, body.expected_revision)
    stamp = scheduler.revision(trip)
    source, warnings = await asyncio.to_thread(scheduler.input_for, trip)
    if (body.mode == "optimize_day" and (body.day is None or body.day > source.days)) or (
        body.mode == "optimize_trip" and body.day is not None
    ):
        raise HTTPException(422, "Укажите существующий день для оптимизации дня.")
    # Release the read transaction before the search. All route writers lock the trip.
    await session.commit()
    result = await asyncio.to_thread(build_schedule, source, mode=body.mode, day=body.day)
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    if scheduler.revision(trip) != stamp:
        raise HTTPException(409, "Поездка изменилась. Обновите маршрут и повторите действие.")
    if result.improved:
        before = versions.snapshot(trip)
        scheduler.apply_result(trip, source, result, warnings, only_day=body.day)
        scheduler.bump(trip)
        await route_history.record(
            session, trip, before, f"Оптимизирован день {body.day}" if body.day else "Маршрут оптимизирован"
        )
        versions.remember(trip, before)
    await session.commit()
    after = await present_trip(session, trip)
    return dict(
        trip=after,
        warnings=(after.meta.get("schedule") or {}).get("warnings", [asdict(w) for w in [*warnings, *result.warnings]]),
        optimization=dict(
            mode=body.mode,
            improved=result.improved,
            before=asdict(result.before),
            after=asdict(result.after),
            saved_minutes=result.before.travel_minutes - result.after.travel_minutes,
            moved_places=result.moved_places,
        ),
    )


@router.post("/{trip_id}/optimize")
async def optimize_trip(trip_id: int, body: OptimizeRequest, user: CurrentUser, session: SessionDep):
    return await optimize_itinerary(trip_id, body, user, session)


class BreakChange(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=64)
    day: int = Field(ge=1)
    key: str = Field(min_length=1, max_length=120)
    start: time | None = None
    duration: int | None = Field(default=None, ge=1, le=1440)
    deleted: bool = False


@router.patch("/{trip_id}/schedule/break", response_model=TripDetail)
async def update_break(trip_id: int, body: BreakChange, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    meta = trip.meta or {}
    event = next(
        (
            event
            for day in (meta.get("schedule") or {}).get("days", [])
            if day["day"] == body.day
            for event in day["events"]
            if event["id"] == body.key and event["kind"] in EDITABLE_BREAKS
        ),
        None,
    )
    if event is None or body.key.startswith("block:"):
        raise HTTPException(422, "Перерыв в выбранном дне не найден.")
    if body.start and body.start.tzinfo:
        raise HTTPException(422, "Укажите местное время.")
    start = scheduler.clock(body.start, event["start"])
    duration = body.duration or event["duration"]
    if start + duration > 1440:
        raise HTTPException(422, "Перерыв должен закончиться в этот же день.")
    before = versions.snapshot(trip)
    change = dict(start=start, duration=duration, deleted=body.deleted)
    trip.meta = {**meta, "schedule_breaks": {**(meta.get("schedule_breaks") or {}), body.key: change}}
    from app.route_edit_data import EditError

    try:
        trip = await scheduler.recalculate(session, trip, before, only_day=body.day, edit_ops=[])
    except EditError as exc:
        raise HTTPException(422, str(exc)) from exc
    conflict = edit_conflict(before, trip, {body.day})
    if conflict:
        raise HTTPException(422, conflict)
    if not body.deleted and not any(
        e["id"] == body.key and e["start"] == start and e["duration"] == duration
        for d in trip.meta["schedule"]["days"]
        for e in d["events"]
    ):
        raise HTTPException(422, "Перерыв не помещается в выбранное время.")
    await session.commit()
    return await present_trip(session, trip)


class BlockChange(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=64)
    day: int = Field(ge=1, le=366)
    key: str | None = Field(default=None, pattern=r"^block:[a-f0-9]{32}$")
    kind: Literal["breakfast", "lunch", "dinner", "snack", "meeting", "rest", "custom"] = "custom"
    title: str = Field(default="", max_length=100)
    start: time | None = None
    duration: int | None = Field(default=None, ge=1, le=1440)
    deleted: bool = False


def validate_block(plan, prior, day, key, blocks):
    current = next(d for d in plan["days"] if d["day"] == day)
    old = next((d for d in prior.get("days", []) if d["day"] == day), {})
    ids = {e["id"] for e in current["events"]}
    pinned = {
        e["id"]
        for e in old.get("events", [])
        if e["id"] in blocks or (e.get("booking_id") and e["kind"] not in ("hotel_return", "hotel_departure"))
    }

    def conflicts(schedule):
        return {
            (w["code"], tuple(w.get("visit_ids", [])))
            for w in schedule.get("warnings", [])
            if w["day"] == day and w.get("hard")
        }

    if key not in ids or not pinned <= ids or conflicts(plan) - conflicts(prior):
        raise HTTPException(
            422, "Блок не помещается в расписание. Проверьте время поездки, дорогу и закреплённые события."
        )
    if set(current["unscheduled"]) - set(old.get("unscheduled", [])):
        raise HTTPException(
            422, "Из-за блока часть мест останется без времени. Выберите другой интервал или сократите блок."
        )


class MealChoice(BaseModel):
    day: int = Field(ge=1, le=366)
    key: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=64)
    kind: Literal["cafe", "restaurant"]
    place: str = Field(min_length=1, max_length=100)


@router.patch("/{trip_id}/schedule/meal", response_model=TripDetail)
async def choose_meal(trip_id: int, body: MealChoice, user: CurrentUser, session: SessionDep):
    from app.nearby_places import dining
    from app.route_template_data import valid_coords

    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    meta = trip.meta or {}
    prior = meta.get("schedule") or {}
    events = next((d["events"] for d in prior.get("days", []) if d["day"] == body.day), [])
    meal = next(
        (e for e in events if e["id"] == body.key and e["kind"] in ("breakfast", "lunch", "snack", "dinner")), None
    )
    if not meal:
        raise HTTPException(409, "Время приёма пищи изменилось. Откройте расписание заново.")
    found = await dining(trip, body.day, meal["kind"], body.kind, body.key)
    place = next((p for p in found if p["id"] == body.place and valid_coords(p)), None)
    if not place:
        raise HTTPException(409, "Заведение не найдено. Повторите поиск.")
    before = versions.snapshot(trip)
    blocks = dict(meta.get("schedule_blocks") or {})
    changes = dict(meta.get("schedule_breaks") or {})
    pinned = blocks.pop(body.key, None) or changes.pop(body.key, None)
    trip.meta = {**meta, "schedule_blocks": blocks, "schedule_breaks": changes}
    rows = sorted(
        (x for x in trip.items if x.day == body.day and x.kind in scheduler.VISIT_KINDS),
        key=lambda x: (x.position, x.id),
    )
    following = next((e["visit_id"] for e in events if e.get("visit_id") and e["start"] >= meal["end"]), None)
    index = next((i for i, x in enumerate(rows) if x.id == following), len(rows))
    clock = time(*divmod(meal["start"], 60)).isoformat(timespec="minutes")
    item = TripItem(
        trip_id=trip_id,
        day=body.day,
        kind="place",
        title=place["title"],
        lat=place["lat"],
        lon=place["lon"],
        url=place["url"],
        location_name=place["title"],
        data=dict(
            address=place["address"],
            category="food",
            meal=meal["kind"],
            manual=True,
            locked_day=True,
            duration_min=meal["duration"],
            attraction_id=body.place,
            preferred_time=clock,
            locked_time=clock if pinned else None,
            slot_start=None if pinned else clock,
        ),
    )
    rows.insert(index, item)
    for i, row in enumerate(rows):
        row.position = i
    session.add(item)
    trip = await scheduler.recalculate(session, trip, before, only_day=body.day)
    plan = trip.meta["schedule"]
    chosen = next(
        (e for d in plan["days"] if d["day"] == body.day for e in d["events"] if e.get("visit_id") == item.id), None
    )
    if not chosen or abs(chosen["start"] - meal["start"]) > 90:
        raise HTTPException(422, "Не хватает времени на дорогу. Выберите заведение ближе или измените время.")
    validate_block(plan, prior, body.day, chosen["id"], blocks)
    await session.commit()
    return await present_trip(session, trip)


@router.patch("/{trip_id}/schedule/block", response_model=TripDetail)
async def update_block(trip_id: int, body: BlockChange, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    meta = trip.meta or {}
    blocks = dict(meta.get("schedule_blocks") or {})
    key = body.key or "block:" + uuid4().hex
    if (body.key or body.deleted) and (key not in blocks or blocks[key]["day"] != body.day):
        raise HTTPException(422, "Блок в этом дне не найден.")
    source, _ = await asyncio.to_thread(scheduler.input_for, trip)
    if not scheduler.supported(trip) or body.day > source.days:
        raise HTTPException(422, "Укажите существующий день поездки в один город.")
    before = versions.snapshot(trip)
    if body.deleted:
        del blocks[key]
    else:
        if not body.title.strip() or not body.duration or not body.start:
            raise HTTPException(422, "Укажите название, начало и длительность блока.")
        if body.start.tzinfo or body.start.second or body.start.microsecond:
            raise HTTPException(422, "Укажите местное время в часах и минутах.")
        start = scheduler.clock(body.start)
        if start + body.duration > 1440:
            raise HTTPException(422, "Блок должен закончиться в тот же день.")
        blocks[key] = dict(day=body.day, title=body.title.strip(), kind=body.kind, start=start, duration=body.duration)
    trip.meta = {**meta, "schedule_blocks": blocks}
    trip = await scheduler.recalculate(session, trip, before, only_day=body.day)
    if not body.deleted:
        validate_block(trip.meta["schedule"], meta.get("schedule") or {}, body.day, key, blocks)
    await session.commit()
    return await present_trip(session, trip)


class ScheduleSettings(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=64)
    luggage: bool


@router.patch("/{trip_id}/schedule/settings", response_model=TripDetail)
async def update_schedule_settings(trip_id: int, body: ScheduleSettings, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    check_revision(trip, body.expected_revision)
    if not scheduler.supported(trip):
        raise HTTPException(422, "Настройки расписания доступны для поездки в один город.")
    before = versions.snapshot(trip)
    trip.meta = {**(trip.meta or {}), "schedule_settings": {"luggage": body.luggage}}
    trip = await scheduler.recalculate(session, trip, before)
    await session.commit()
    return await present_trip(session, trip)


@router.delete("/{trip_id}/choice/{kind}", response_model=TripDetail)
async def remove_choice(
    trip_id: int, kind: Literal["hotel", "outbound", "return"], user: CurrentUser, session: SessionDep
):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    before = versions.snapshot(trip)
    meta = dict(trip.meta or {})
    if kind == "hotel":
        meta.pop("hotel_choice", None)
    else:
        tickets = dict(meta.get("ticket_choice") or {})
        tickets.pop(kind, None)
        meta["ticket_choice"] = tickets
        meta.pop("hotels", None)
    trip.meta = meta
    trip = await scheduler.recalculate(session, trip, before)
    await session.commit()
    return await present_trip(session, trip)


class HistoryRestore(BaseModel):
    expected_head: int = Field(ge=1)
    expected_state: str = Field(min_length=64, max_length=64)


@router.get("/{trip_id}/history")
async def route_versions(trip_id: int, user: CurrentUser, session: SessionDep, before: int | None = Query(None, ge=1)):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    digest = versions.fingerprint(route_history.capture(trip))
    head = await route_history.latest(session, trip_id)
    query = select(TripVersion.number, TripVersion.created_at, TripVersion.summary).where(
        TripVersion.trip_id == trip_id
    )
    if before is not None:
        query = query.where(TripVersion.number < before)
    rows = (await session.execute(query.order_by(TripVersion.number.desc()).limit(26))).mappings().all()
    entries = [dict(row) for row in rows[:25]]
    # Old reorder labels predate detailed summaries. Only read their adjacent snapshots.
    legacy = [v for v in entries if v["summary"] == "Изменён порядок посещения" and v["number"] > 1]
    if legacy:
        numbers = {v["number"] - delta for v in legacy for delta in (0, 1)}
        snapshots = dict(
            (
                await session.execute(
                    select(TripVersion.number, TripVersion.snapshot).where(
                        TripVersion.trip_id == trip_id, TripVersion.number.in_(numbers)
                    )
                )
            ).all()
        )
        for entry in legacy:
            n = entry["number"]
            if n - 1 in snapshots:
                entry["summary"] = route_history.describe(snapshots[n - 1], snapshots[n])
    return dict(
        head=head.number if head else 0,
        state=digest,
        current=head.number if head and head.digest == digest else None,
        versions=entries,
        more=len(rows) > 25,
    )


@router.get("/{trip_id}/history/{number}")
async def route_preview(trip_id: int, number: int, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id)
    _require_single_city(trip)
    row = await session.get(TripVersion, (trip_id, number))
    if row is None:
        raise HTTPException(404, "Версия не найдена")
    return route_history.preview(row.snapshot)


@router.post("/{trip_id}/history/{number}/restore", response_model=TripDetail)
async def restore_route(trip_id: int, number: int, body: HistoryRestore, user: CurrentUser, session: SessionDep):
    trip = await _get_own_trip(session, user, trip_id, True, lock=True)
    _require_single_city(trip)
    head = await route_history.latest(session, trip_id)
    current = versions.fingerprint(route_history.capture(trip))
    if not head or head.number != body.expected_head or body.expected_state != current:
        raise HTTPException(409, "Маршрут изменился. Обновите историю и проверьте последнюю версию.")
    row = await session.get(TripVersion, (trip_id, number))
    if row is None:
        raise HTTPException(404, "Версия не найдена")
    if current != row.digest:
        trip = await route_history.restore(session, trip, row.snapshot, f"Восстановлена версия №{number}")
        await session.commit()
        prefetch.after_form(booking_search.trip_brief(trip, user.preferences))
    return await present_trip(session, await versions.reload_trip(session, trip_id))
