"""Presentation data for saved trips, independent of the itinerary."""

import asyncio
import re
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Trip, TripItem, TripStop, User
from app.multicity_geo import local_city_country, normalize
from app.schemas import TripDetail, TripOut, TripSummary
from app.single_city import visible_trip


def stop_country_codes(cities: Sequence[dict]) -> list[str]:
    codes = [(city or {}).get("country_code") for city in cities]
    return sorted({code.upper() for code in codes if isinstance(code, str) and re.fullmatch(r"[a-zA-Z]{2}", code)})


def automatic_icon_for_stops(cities: Sequence[dict]) -> str:
    codes = [(city or {}).get("country_code") for city in cities]
    known = stop_country_codes(cities)
    if len(known) > 1:
        return "globe"
    if not known or any(not isinstance(code, str) or code.upper() not in known for code in codes):
        return "planning"
    return next(iter(known))


def _single_city_icon(destination: str | None, brief: dict | None) -> str:
    destination = (destination or "").strip()
    if not isinstance(brief, dict):
        brief = {}
    brief_city, country = brief.get("destination"), brief.get("country")
    if not isinstance(country, str) or (
        isinstance(brief_city, str) and normalize(brief_city) != normalize(destination)
    ):
        country = ""
    return local_city_country(destination, country.strip()) or "planning"


async def present_trips[TripResponse: TripOut](
    session: AsyncSession, trips: Sequence[Trip], response: type[TripResponse]
) -> list[TripResponse]:
    records = [response.model_validate(trip) for trip in trips]
    multicity_ids = [trip.id for trip in records if trip.route_revision]
    cities = defaultdict(list)
    if multicity_ids:
        rows = await session.execute(select(TripStop.trip_id, TripStop.city).where(TripStop.trip_id.in_(multicity_ids)))
        for trip_id, city in rows:
            cities[trip_id].append(city)
    # Building the local GeoNames index on first use can take a moment.
    icons = await asyncio.to_thread(
        lambda: [
            automatic_icon_for_stops(cities[trip.id])
            if trip.route_revision
            else _single_city_icon(trip.destination, (trip.meta or {}).get("brief"))
            for trip in records
        ]
    )
    for trip, icon in zip(records, icons, strict=False):
        if trip.meta:
            from app.terminals import fill_event_points

            trip.meta = fill_event_points(
                {k: v for k, v in trip.meta.items() if k not in ("_edit_option", "_dialog", "_chat_receipts")},
                trip.destination,
            )
        trip.automatic_icon = icon
        trip.country_codes = (
            stop_country_codes(cities[trip.id]) if trip.route_revision else ([] if icon == "planning" else [icon])
        )
    return records


async def present_trip(session: AsyncSession, trip: Trip) -> TripDetail:
    return (await present_trips(session, [trip], TripDetail))[0]


def _metadata_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _positive_count(value) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


async def present_trip_summaries(session: AsyncSession, user: User) -> list[TripSummary]:
    """Fetch only the fields needed by the trip list, including legacy metadata."""
    owned = (Trip.user_id == user.id, Trip.deleted_at.is_(None), Trip.route_revision == 0)
    item_counts = (
        select(
            TripItem.trip_id,
            func.max(TripItem.day).label("last_day"),
            func.count(TripItem.id).filter(TripItem.kind.in_(("place", "activity"))).label("points"),
        )
        .where(TripItem.trip_id.in_(select(Trip.id).where(*owned)))
        .group_by(TripItem.trip_id)
        .subquery()
    )
    # Reading metadata once here is cheaper than repeatedly extracting JSONB
    # fields in PostgreSQL for older trips with large toasted documents.
    rows = (
        await session.execute(
            select(
                Trip.id,
                Trip.title,
                Trip.destination,
                Trip.start_date,
                Trip.end_date,
                Trip.status,
                Trip.display_title,
                Trip.icon,
                Trip.tags,
                Trip.route_revision,
                Trip.meta,
                item_counts.c.last_day,
                item_counts.c.points,
            )
            .outerjoin(item_counts, Trip.id == item_counts.c.trip_id)
            .where(*owned)
            .order_by(Trip.created_at.desc())
        )
    ).all()
    rows = [row for row in rows if visible_trip(row)]
    icons = await asyncio.to_thread(
        lambda: [_single_city_icon(row.destination, (row.meta or {}).get("brief")) for row in rows]
    )
    default_pax = _positive_count((user.preferences or {}).get("travelers")) or 1
    summaries = []
    for row, icon in zip(rows, icons, strict=False):
        span = (row.end_date - row.start_date).days + 1 if row.start_date and row.end_date else 0
        meta = _metadata_dict(row.meta)
        brief = _metadata_dict(meta.get("brief"))
        tickets = _metadata_dict(meta.get("tickets"))
        hotels = _metadata_dict(meta.get("hotels"))
        days = min(60, max(1, span, _positive_count(brief.get("days")), row.last_day or 0))
        pax = (
            _positive_count(brief.get("travelers"))
            or _positive_count(_metadata_dict(tickets.get("outbound")).get("passengers"))
            or _positive_count(_metadata_dict(tickets.get("return")).get("passengers"))
            or _positive_count(hotels.get("adults"))
            or default_pax
        )
        stage = meta.get("stage")
        if not isinstance(stage, str) or not stage:
            stage = "planned" if row.last_day is not None else "discovery"
        summaries.append(
            TripSummary(
                id=row.id,
                title=row.title,
                destination=row.destination,
                start_date=row.start_date,
                end_date=row.end_date,
                status=row.status,
                display_title=row.display_title,
                icon=row.icon,
                tags=row.tags or [],
                automatic_icon=icon,
                country_codes=[] if icon == "planning" else [icon],
                days=days,
                pax=pax,
                stage="transport" if stage == "logistics" else stage,
                manual_plan=bool(meta.get("manual_plan")),
                point_count=row.points or 0,
            )
        )
    return summaries
