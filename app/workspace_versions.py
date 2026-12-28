"""Bounded, server-side undo for itinerary and parameter changes."""

import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Trip, TripItem
from app.schemas import TripDetail, TripItemCreate

KEY = "_workspace_undo"
FIRST_PLAN_KEY = "_first_plan_at"  # = app.llm_obs.FIRST_PLAN_KEY


def snapshot(trip):
    data = TripDetail.model_validate(trip).model_dump(mode="json")
    meta = dict(data["meta"])
    meta.pop(KEY, None)
    meta.pop("_schedule_revision", None)
    meta.pop("chat_place_cards", None)  # consultation history is independent of route undo
    meta.pop("chat_sources", None)
    meta.pop("_edit_option", None)
    meta.pop("_dialog", None)
    meta.pop("_chat_receipts", None)
    meta.pop(FIRST_PLAN_KEY, None)  # метка первого маршрута (метрики C4/P1) откатом не снимается
    return {
        **{k: data[k] for k in ("title", "destination", "start_date", "end_date", "status")},
        "meta": meta,
        "items": [item for item in sorted(data["items"], key=lambda x: (x["day"], x["position"], x["id"]))],
    }


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def reload_trip(session, trip_id):
    await session.flush()
    trip = await session.scalar(
        select(Trip)
        .where(Trip.id == trip_id, Trip.deleted_at.is_(None))
        .options(selectinload(Trip.items))
        .execution_options(populate_existing=True)
    )
    if trip is None:
        raise HTTPException(404, "Trip not found")
    return trip


def remember(trip, before):
    after = snapshot(trip)
    if before != after:
        trip.meta = {**(trip.meta or {}), KEY: {"before": before, "after": fingerprint(after)}}


async def restore(session, trip, data):
    from datetime import date

    saved_ids = {item["id"] for item in data["items"] if "id" in item}
    existing = {item.id: item for item in trip.items}
    for item_id, item in existing.items():
        if item_id not in saved_ids:
            await session.delete(item)
    await session.flush()
    history = {
        k: v
        for k, v in (trip.meta or {}).items()
        if k in ("chat_place_cards", "chat_sources", "_chat_receipts", FIRST_PLAN_KEY)
    }
    for k in ("title", "destination", "status", "meta"):
        setattr(trip, k, data[k])
    if history:
        trip.meta = {**(trip.meta or {}), **history}
    for k in ("start_date", "end_date"):
        setattr(trip, k, date.fromisoformat(data[k]) if data[k] else None)
    for item in data["items"]:
        fields = TripItemCreate.model_validate(item).model_dump()
        row = existing.get(item.get("id"))
        if row is None:
            session.add(TripItem(trip_id=trip.id, **({"id": item["id"]} if "id" in item else {}), **fields))
        else:
            for key, value in fields.items():
                setattr(row, key, value)
