"""Adapter for rebuilding saved routes through the same planner used by SSE."""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

from app.agent import AgentOutput, AgentResult, PlanDay, PlanItem, TripPlan
from app.config import get_settings
from app.llm import LLMError

from .account import materialize
from .personal import InvalidPlan
from .planner import run
from .stream import Journal
from .world import prepare


async def build(trip, brief, message):
    key = get_settings().polza_api_key
    if not key:
        raise LLMError("Агент планирования временно недоступен.")
    days = brief.get("days")
    if not brief.get("destination") or type(days) is not int or not 1 <= days <= 60:
        raise LLMError("Уточните город и продолжительность поездки.")
    brief = dict(brief)
    same = (trip.destination or "").casefold() == brief["destination"].casefold()
    meta = dict(trip.meta or {})
    if not same and trip.destination:
        for k in ("ticket_choice", "hybrid", "hotel_choice"):
            meta.pop(k, None)
        brief.pop("place_ids", None)
    brief.setdefault("travelers", 1)
    if brief.get("pace") == "packed":
        brief["pace"] = "active"
    if "start_date" not in brief and trip.start_date:
        brief["start_date"] = trip.start_date.isoformat()
    start = date.fromisoformat(brief["start_date"]) if brief.get("start_date") else None
    end = start + timedelta(days=days - 1) if start else None
    brief["end_date"] = end.isoformat() if end else None
    draft = SimpleNamespace(
        destination=brief["destination"], meta={**meta, "brief": brief}, items=[], start_date=start, end_date=end
    )
    body = SimpleNamespace(
        manual=(meta.get("hybrid") or {}).get("tickets") or {},
        children=brief.get("children") or 0,
        extras=[],
    )
    try:
        city, form = await prepare(draft, body)
    except InvalidPlan as exc:
        raise LLMError(str(exc)) from exc
    form["brief"]["request"] = message[:1000]
    job = Journal(city, form)
    job.job_id = meta.get("hybrid_id")
    result = {}

    def emit(stage, **info):
        if stage in ("done", "failed"):
            result.update(info)

    await asyncio.to_thread(run, city, key, emit, job)
    if not result.get("days"):
        raise LLMError(result.get("reason") or "Агент не смог собрать маршрут.")
    materialize(draft, job, result)
    plan = TripPlan(
        title=trip.title if same else brief["destination"],
        destination=brief["destination"],
        start_date=start,
        end_date=end,
        days=[PlanDay(day=i + 1, title=draft.meta.get("day_titles", {}).get(str(i + 1))) for i in range(days)],
    )
    for row in draft.items:
        item = PlanItem(
            kind=row.kind,
            title=row.title,
            description=row.description,
            start_time=row.start_time,
            location_name=row.location_name,
            lat=row.lat,
            lon=row.lon,
            attraction_id=row.data.get("attraction_id"),
        )
        item._agent_data = row.data
        plan.days[row.day - 1].items.append(item)
    trip.meta = draft.meta
    return AgentResult(
        route_source="hybrid_agent",
        output=AgentOutput(
            stage="planned",
            reply="Проверяю расписание.",
            trip=plan,
            brief=brief,
        ),
    )
