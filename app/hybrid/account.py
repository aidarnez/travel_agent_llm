"""Persist the final, server-validated plan in one transaction."""

from datetime import time

from sqlalchemy import select

from app.db import SessionLocal
from app.models import ChatMessage, Trip, TripItem, User
from app.route_status import summary

from .labels import best_name


def materialize(trip, job, result):
    for j, d in enumerate(result["days"], 1):
        for pos, p in enumerate(d["route"]):
            role = p["role"]
            name = (
                best_name(job.city, p["uid"], p["title"])
                if job.city in ("D", "S") and p["source"] != "personal"
                else p["title"]
            )
            meal = {"breakfast": "breakfast", "meal": "lunch", "dinner": "dinner"}.get(role)
            if meal and p["source"] == "pause":
                name = "Свободный перерыв"
            start = time(*divmod(p["start"], 60))
            locked = p["uid"] in job.pins
            data = dict(
                category="restaurant"
                if meal
                else ("walk" if role == "walk" else "sight"),
                duration_min=p["end"] - p["start"],
                manual=p["source"] == "personal",
                locked_day=locked,
                address=p.get("address", ""),
                hybrid_role=role,
                source=p["source"],
                preferred_time=start.strftime("%H:%M"),
                hybrid_uid=p["uid"],
            )
            if p.get("leg_mode"):
                data["hybrid_leg"]=dict(mode=p["leg_mode"],minutes=p["travel_min"],
                                          km=p["leg_km"],origin=p["leg_from"])
            if meal:
                data["meal"] = meal
                if p.get("amenity") == "cafe":
                    data["category"] = "cafe"
                if p.get("summary"):
                    data["dining_summary"] = p["summary"]
                for field in ("photo", "photo_source", "photo_credit", "wiki_url"):
                    if p.get(field):
                        data[field] = p[field]
            if role == "museum" and p.get("opens_min") is not None:
                data["opens_min"]=p["opens_min"]
            if p.get("closes_min") is not None:
                data["closes_min"] = p["closes_min"]
            if role == "event":
                data["locked_time"] = start.strftime("%H:%M")
            if p["source"] == "remanso":
                data["attraction_id"] = p["uid"]
                for field in ("photo", "wiki_url"):
                    if p.get(field):
                        data[field] = p[field]
            lat, lon = p["coordinates"] or (None, None)
            trip.items.append(
                TripItem(
                    day=j,
                    position=pos,
                    kind="activity" if role == "event" else "place",
                    title=name[:255],
                    start_time=start,
                    description=p.get("why", ""),
                    lat=lat,
                    lon=lon,
                    location_name=(p.get("address") or "")[:255] or None,
                    data=data,
                )
            )
    meta = dict(trip.meta)
    meta.pop("_route_pending", None)
    meta.pop("manual_plan", None)
    meta["route_source"] = "hybrid_agent"
    meta["day_titles"] = result.get("titles", {})
    brief = {**meta["brief"], "children": job.form["brief"]["children"]}
    trip.status = "planned"
    trip.meta = dict(
        meta,
        brief=brief,
        stage="planned",
        hybrid_id=job.job_id,
        hybrid=dict(
            concept=result.get("concept", ""),
            decisions=result["decisions"],
            warnings=result["warnings"],
            tickets=job.form["tickets"],
            timezone=job.form["brief"].get("timezone"),
            km=[round(d["km"], 2) for d in result["days"]],
            transit_km=[round(d.get("transit_km",0),2) for d in result["days"]],
        ),
    )
    return trip


async def save(trip, job, result):
    materialize(trip, job, result)
    async with SessionLocal() as db:
        owner = await db.scalar(
            select(User).where(User.id == trip.user_id).with_for_update()
        )
        if not owner:
            raise ValueError("Expired draft")
        prior = await db.scalar(
            select(Trip.id).where(
                Trip.user_id == owner.id,
                Trip.meta["hybrid_id"].as_string() == job.job_id,
            )
        )
        if prior:
            return prior
        db.add(trip)
        await db.flush()
        if "bookings" in job.form:
            from .connections import publish_schedule
            publish_schedule(trip, job.form, result["days"])
        db.add(
            ChatMessage(
                user_id=owner.id,
                trip_id=trip.id,
                role="assistant",
                content=summary(trip),
            )
        )
        await db.commit()
        return trip.id
