"""Authenticated, ephemeral planner for Remanso's single-process API."""

import asyncio
import json
import logging
import re
from collections import deque
from threading import Lock
from time import monotonic

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StrictBool

from app.config import get_settings
from app.deps import CurrentUser
from app.routers.chat import (
    PrepareTripRequest,
    resolve_draft,
)
from app.scheduling.config import MAX_SELECTED_PLACES

from .account import save
from .geo import CITIES
from .labels import Labels
from .lookup import lookup
from .personal import InvalidPlan
from .planner import run
from .stream import END, Journal
from .venue_import import ensure_ready
from .world import city_info, prepare

router = APIRouter(prefix="/chat/hybrid", tags=["hybrid"])

log = logging.getLogger(__name__)
lock = Lock()
jobs = {}
starts = deque()
TTL = 900


def expire():
    with lock:
        now = monotonic()
        for key, job in list(jobs.items()):
            if now - job.started > TTL:
                del jobs[key]
        while starts and starts[0][0] < now - 3600:
            starts.popleft()


async def maintenance():
    # Run the optional OSM update outside both the event loop and paid requests.
    due = 0
    while True:
        expire()
        if monotonic() >= due:
            for k in CITIES:
                try:
                    await asyncio.to_thread(ensure_ready, k)
                except Exception as exc:
                    log.warning("Hours refresh %s: %s", k, type(exc).__name__)
            due = monotonic() + 43200
        await asyncio.sleep(60)


class Pin(BaseModel):
    uid: str = Field(min_length=1, max_length=150)
    on: StrictBool


class Plan(PrepareTripRequest):
    manual: dict[str, dict] = Field(default_factory=dict)
    extras: list[dict] = Field(default_factory=list, max_length=MAX_SELECTED_PLACES)
    children: int = Field(default=0, ge=0, le=59)


async def generate(job, key, trip, body):
    try:
        job.publish("search")
        k, form = await prepare(trip, body)
        job.city = k
        job.labels = Labels(k)
        job.form = form
        job.required = {p["uid"]: p["title"] for p in form["required"]}
        job.pins = dict(job.required)
        completed = {}

        def emit(stage, **info):
            if stage == "done":
                completed.update(info)
            elif stage != "search":
                job.publish(stage, **info)

        await asyncio.to_thread(run, k, key, emit, job)
        if completed:
            trip_id = await save(trip, job, completed)
            job.publish("done", trip_id=trip_id, **completed)
    except InvalidPlan as exc:
        job.publish("failed", reason=str(exc))
    except Exception as exc:
        log.warning("Hybrid job failed (%s)", type(exc).__name__)
        job.publish(
            "failed", reason="Не удалось сохранить маршрут. Попробуйте ещё раз."
        )


@router.post("/plan/{job_id}")
async def plan(job_id: str, body: Plan, user: CurrentUser):
    if not re.fullmatch("[a-f0-9]{24}", job_id) or body.empty or body.guest:
        raise HTTPException(400)
    if (
        not all(
            type(body.brief.get(s)) is int and 1 <= body.brief[s] <= 60
            for s in ("days", "travelers")
        )
        or body.children >= body.brief["travelers"]
    ):
        raise HTTPException(
            422,
            "Выберите от 1 до 60 дней и путешественников, включая хотя бы одного взрослого.",
        )
    picks = body.brief.get("place_ids", [])
    if not isinstance(picks, list):
        raise HTTPException(422, "Проверьте выбранные места.")
    if len(picks) + len(body.extras) > MAX_SELECTED_PLACES:
        raise HTTPException(422, f"Можно выбрать до {MAX_SELECTED_PLACES} мест и событий.")
    key = get_settings().polza_api_key
    if not key:
        raise HTTPException(503, "Агент планирования временно недоступен.")
    owner = user.id
    expire()
    with lock:
        if (owner, job_id) in jobs:
            return Response(status_code=204)
    trip = await resolve_draft(body, user)
    with lock:
        if (owner, job_id) in jobs:
            return Response(status_code=204)
        active = [
            uid
            for (uid, _), job in jobs.items()
            if not job.events or job.events[-1]["stage"] not in END
        ]
        if owner in active:
            raise HTTPException(409, "Дождитесь завершения предыдущего расчёта.")
        if (
            len(active) >= 3
            or len(starts) >= 60
            or sum(uid == owner for _, uid in starts) >= 10
        ):
            raise HTTPException(429, "Достигнут лимит расчётов. Попробуйте позже.")
        job = Journal("world")
        job.job_id = job_id
        jobs[owner, job_id] = job
        starts.append((monotonic(), owner))
        job.task = asyncio.create_task(generate(job, key, trip, body))
    return Response(status_code=204)


@router.post("/locate")
async def locate(body: dict, user: CurrentUser):
    name = str(body.get("destination") or "")[:255]
    q = str(body.get("q") or "").strip()[:150]
    if not name or len(q) < 2:
        raise HTTPException(422, "Введите название места или адрес.")
    city = await city_info(
        dict(destination=name, country=str(body.get("country") or "")[:120])
    )
    if not city:
        return []
    center = (city["lat"], city["lon"])
    try:
        return await asyncio.to_thread(lookup, None, q, center)
    except Exception:
        raise HTTPException(503, "Поиск временно недоступен.") from None


def owned(owner, job_id):
    with lock:
        job = jobs.get((owner, job_id))
        if not job or monotonic() - job.started > TTL:
            raise HTTPException(404)
        return job


@router.post("/pin/{job_id}")
def pin(job_id: str, body: Pin, user: CurrentUser):
    status = owned(user.id, job_id).set_pin(body.uid, body.on)
    if status != "ok":
        return PlainTextResponse(status, 409)
    return Response(status_code=204)


@router.get("/events/{job_id}")
async def events(job_id: str, user: CurrentUser, after: int = 0):
    job = owned(user.id, job_id)
    with job.cv:
        if not 0 <= after <= len(job.events):
            raise HTTPException(400)

    async def stream():
        cursor = after
        while True:
            with job.cv:
                batch = job.events[cursor:]
                done = bool(job.events and job.events[-1]["stage"] in END)
            for event in batch:
                cursor = event["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if done:
                return
            await asyncio.sleep(0.08)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "private, no-store, no-transform",
            "X-Accel-Buffering": "no",
        },
    )
