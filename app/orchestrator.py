"""All itinerary creation uses the same agent as the live planning form."""

import re

from app import perf, prefetch, stay
from app.agent import run_agent, trip_stage
from app.route_edit import try_route_edit
from app.route_templates import resolve_brief
from app.routers.favorites import route_favorites_for


def _current_offer(search, expected):
    if not search or not expected:
        return False
    # Mode can be narrower than the form ("rail" within "both").
    return all(
        str(search.get(key) or "").strip().casefold() == str(value).strip().casefold()
        for key, value in expected.items()
        if key != "mode"
    )


def _carry_offers(agent, built, trip):
    """Keep the hybrid itinerary and only the supplier offers matching its final brief."""
    brief = {**(built.output.brief or {}), **stay.context(trip)}
    for side in ("outbound", "return"):
        search = agent.ticket_searches.get(side)
        if _current_offer(search, prefetch.ticket_args(brief, side)):
            built.ticket_searches[side] = search
    ticket_ids = {row["id"] for search in built.ticket_searches.values() for row in search["items"]}
    built.output.ticket_ids = [i for i in agent.output.ticket_ids or [] if i in ticket_ids] or None
    if _current_offer(agent.hotel_search, prefetch.hotel_args(brief)):
        built.hotel_search = agent.hotel_search
        hotel_ids = {row["id"] for row in agent.hotel_search["hotels"]}
        built.output.hotel_ids = [i for i in agent.output.hotel_ids or [] if i in hotel_ids] or None
    return built


def has_explicit_order(message, form):
    return bool(
        re.search(
            r"в (?:этом|указанном|таком|следующем) порядке|по порядку|"
            r"сначала .+ (?:затем|потом|дальше)",
            message + " " + str(form.get("notes") or ""),
            re.I | re.S,
        )
    )


async def plan(session, user, trip, form, history, message, favorites, *, parameter_update=False, selected_day=None):
    from app.hybrid.chat_plan import build

    prior = (trip.meta or {}).get("brief") or {}
    initial = not trip.items
    rebuild = requests_route(message)
    if not form and not parameter_update and trip_stage(trip) == "planned" and not rebuild:
        saved = await route_favorites_for(session, user.id, trip.destination) if trip.destination else []
        agent, edited = await try_route_edit(session, trip, message, saved, selected_day=selected_day)
        if agent:
            return agent, edited

    brief = {**prior, **form}
    if initial and not form and not (brief.get("destination") and brief.get("days")):
        brief.update(await resolve_brief(session, {}, message) or {})
    if (
        (parameter_update or rebuild or initial and (form or not prior))
        and brief.get("destination")
        and brief.get("days")
    ):
        return await build(trip, brief, message), False

    perf.bind(route_source="llm")
    agent = await run_agent(
        user,
        trip,
        [{"role": m.role, "content": m.content} for m in history],
        message,
        favorites,
    )
    # Dialogue can supply missing parameters, but its draft is never published as a route.
    if agent.output.trip and (initial or rebuild or parameter_update):
        plan = agent.output.trip
        brief.update({k: v for k, v in (agent.output.brief or {}).items() if v})
        brief.setdefault("destination", plan.destination)
        brief.setdefault("days", len(plan.days))
        # A model can propose destinations, never confirm a supplier date.
        for field in ("start_date", "end_date"):
            value = form.get(field) or prior.get(field)
            if value:
                brief[field] = value
            else:
                brief.pop(field, None)
        built = await build(trip, brief, message)
        return _carry_offers(agent, built, trip), False
    return agent, False


def requests_route(message):
    return bool(
        re.match(
            r"\s*(?:пожалуйста[, ]+)?(?:пересобери|перестрой|составь|собери|построй)\s+"
            r"(?:заново\s+|новый\s+)?(?:весь\s+)?маршрут\b",
            message,
            re.I,
        )
    )
