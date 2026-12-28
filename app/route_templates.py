"""Initial city itinerary, assembled from the live attractions catalog."""

import asyncio
import re

from app import perf
from app.agent import AgentOutput, AgentResult, PlanItem, TripPlan
from app.catalog_data import location_names, places_in_location
from app.llm import complete_json
from app.osm_routes import city_query, load_osm_places
from app.route_dedupe import dedupe_plan_days
from app.route_intent import DAY_PATTERN, INTENT, mentioned_cities, simple_request, split_origin, unknown_simple_request
from app.route_template_data import (
    TEMPLATE_ID,
    assemble_data,
    city_keys,
    distance,
    eligible,
    item,
    norm,
    valid_coords,
    visit_minutes,
)


async def load_template(session, days=3, favorites=(), city="Москва", interests=(), pace="moderate", *, travel_days=()):
    # Read-only savepoint: a missing catalog or schema mismatch must not break the chat transaction.
    with perf.span("route_template_lookup", template_id=TEMPLATE_ID) as trace:
        try:
            async with session.begin_nested():
                names = await location_names(session)
                selected_city = next((name for name in names if norm(name) == norm(city)), None)
                if selected_city is None:
                    selected_city = next((name for name in names if norm(name) in city_keys(city)), None)
                if selected_city is None:
                    trace["status"] = "miss"
                    return None
                rows = await places_in_location(session, selected_city)
                data = assemble_data(rows, days, favorites, selected_city, interests, pace, travel_days=travel_days)
                plan = dedupe_plan_days(TripPlan.model_validate(data)) if data else None
        except Exception as exc:
            trace["status"] = "error"
            trace["error_type"] = type(exc).__name__
            return None
        trace["status"] = "hit" if plan else "miss"
        return plan


async def resolve_brief(session, form, message):
    if eligible(form, message):
        return form
    if form or not INTENT.search(message):
        return None
    try:
        async with session.begin_nested():
            cities = await location_names(session)
    except Exception:
        cities = []
    brief = simple_request(message, cities)
    if brief:
        perf.event("route_intent", method="rules")
        return brief
    # A complex request may use one compact extraction call, but only for a unique
    # destination and preferences the deterministic builder can honor.
    destination_text, origin = split_origin(message, cities)
    candidates = mentioned_cities(destination_text, cities)
    if len(candidates) > 1 or not re.search(DAY_PATTERN + r"|выходные", destination_text):
        return None
    if not candidates:
        brief = unknown_simple_request(destination_text if origin else message)
        if brief:
            perf.event("route_intent", method="rules_osm")
            return {**brief, **({"origin": origin} if origin else {})}
    try:
        raw = await asyncio.wait_for(
            complete_json(
                [
                    {
                        "role": "system",
                        "content": "Извлеки параметры НОВОЙ поездки. JSON: {destination: название единственного города "
                        "в именительном падеже (при необходимости с указанием страны), origin: город отправления "
                        "или null, days: целое 1-60 или null, interests: массив русских категорий мест, pace: "
                        "relaxed/moderate/packed, supported: boolean}. supported=true только если пользователь "
                        "просит маршрут по указанному городу, явно указал длительность (выходные=2) и все "
                        "пожелания сводятся к интересам и темпу. Для дат, бюджета, билетов, отелей, исключений, "
                        "конкретных обязательных мест, иных ограничений или неоднозначности supported=false. Не "
                        "придумывай параметры. destination должен быть городом, а не регионом, страной или "
                        "несколькими городами.",
                    },
                    {"role": "user", "content": destination_text},
                ],
                retries=0,
                reasoning_effort="none",
                max_tokens=200,
                label="route_intent",
            ),
            timeout=5,
        )
        days = raw.get("days")
        if raw.get("supported") is not True or type(days) is not int or not 1 <= days <= 60:
            return None
        interests = raw.get("interests", [])
        pace = raw.get("pace", "moderate")
        if (
            not isinstance(interests, list)
            or not all(isinstance(x, str) for x in interests)
            or pace not in ("relaxed", "moderate", "packed")
        ):
            return None
        city = candidates[0] if candidates else raw.get("destination")
        if not isinstance(city, str) or not 1 <= len(city.strip()) <= 120:
            return None
        raw_origin = raw.get("origin")
        origin = origin or (
            raw_origin.strip() if isinstance(raw_origin, str) and 1 <= len(raw_origin.strip()) <= 120 else None
        )
        perf.event("route_intent", method="llm")
        return {
            "destination": city.strip(),
            "days": days,
            "interests": [x[:60] for x in interests[:8]],
            "pace": pace,
            **({"origin": origin} if origin else {}),
        }
    except Exception as exc:
        perf.event("route_intent_fallback", error_type=type(exc).__name__)
        return None


def day_summary(days):
    lines = []
    for day in days[:7]:
        names = [e["title"] for e in day["events"] if e.get("visit_id") is not None]
        line = " → ".join(names) or "Свободный день"
        if day.get("unscheduled"):
            line += f" · без времени ещё {len(day['unscheduled'])}"
        lines.append(f"День {day['day']}. {line}")
    return "\n".join(lines)


async def selected_places(session, brief):
    """Look up submitted identifiers within this destination, never trust client coordinates."""
    keys = brief.get("place_ids")
    if not keys:
        return []
    city = next((name for name in await location_names(session) if norm(name) == norm(brief.get("destination"))), None)
    rows = await places_in_location(session, city) if city else []
    if not any(valid_coords(row) and row.get("title") for row in rows):
        query = city_query(brief.get("destination"), brief.get("country"))
        if not query or not any(key.startswith(("wiki_", "osm_")) for key in keys):
            return []
        rows = await load_osm_places(query, brief.get("days") or 3)
    by_id = {
        str(row["id"]): dict(row, catalog_id=str(row["id"])) for row in rows if row.get("title") and valid_coords(row)
    }
    return [by_id[key] for key in dict.fromkeys(keys) if key in by_id]


def include_selected_places(plan, places):
    """Keep all explicit picks, including stops the scheduler may leave without a time."""
    if not plan or not plan.days:
        return
    for row in places:
        matches = [
            (day, i, visit)
            for day in plan.days
            for i, visit in enumerate(day.items)
            if visit.attraction_id == row["catalog_id"] or norm(visit.title) == norm(row["title"])
        ]
        if matches:
            day, index, visit = matches[0]
            day.items[index] = visit.model_copy(
                update={
                    "attraction_id": row["catalog_id"],
                    "title": row["title"],
                    "lat": float(row["lat"]),
                    "lon": float(row["lon"]),
                }
            )
            continue

        def score(day, row=row):
            points = [{"lat": v.lat, "lon": v.lon} for v in day.items if v.lat is not None and v.lon is not None]
            return len(points) * 2 + min((distance(p, row) for p in points), default=0)

        day = min(plan.days, key=score)
        day.items.append(PlanItem.model_validate(item(row, None, visit_minutes(row))))


async def initial_template(session, brief, message, favorites=(), *, travel_days=()):
    plan = await load_template(
        session,
        brief["days"],
        favorites,
        brief["destination"],
        brief.get("interests", ()),
        brief.get("pace", "moderate"),
        travel_days=travel_days,
    )
    source = "template"
    rows = []
    if not plan:
        rows = await load_osm_places(city_query(brief["destination"], brief.get("country")), brief["days"])
        data = assemble_data(
            rows,
            brief["days"],
            favorites,
            brief["destination"],
            brief.get("interests", ()),
            brief.get("pace", "moderate"),
            travel_days=travel_days,
        )
        if not data:
            return None
        plan = TripPlan.model_validate(data)
        has_wiki = any(r.get("source") == "wikipedia" or (r.get("wiki_url") and r.get("description")) for r in rows)
        has_osm = any(str(r["id"]).startswith("osm_") for r in rows)
        source = "hybrid" if has_wiki and has_osm else "wikipedia" if has_wiki else "osm"
    plan = dedupe_plan_days(plan, [{**r, "catalog_id": r.get("id")} for r in rows if r.get("title")])
    perf.bind(route_source=source, template_id=TEMPLATE_ID)
    perf.event("route_template_selected", template_id=TEMPLATE_ID, days=brief["days"], route_source=source)
    return AgentResult(
        route_source=source,
        output=AgentOutput(
            reply=plan_reply(plan, source, favorites),
            stage="planned",
            brief=brief,
            trip=plan,
            quick_replies=["Изменить маршрут", "Подобрать билеты", "Подобрать отель"],
        ),
    )


def plan_reply(plan, source, favorites, schedule=None):
    days = len(plan.days)
    word = "дней" if 11 <= days % 100 <= 14 else {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(days % 10, "дней")
    favorite_note = " Приоритет отдал местам из избранного." if favorites else ""
    description = "\n".join(f"День {d.day}. " + " → ".join(i.title for i in d.items) for d in plan.days[:7])
    if schedule:
        description = day_summary(schedule["days"])
    more = "\nОстальные дни — в полном маршруте." if days > 7 else ""
    attribution = (
        "\nИсточник локаций: © OpenStreetMap contributors (https://www.openstreetmap.org/copyright)."
        if source in ("osm", "hybrid")
        else ""
    )
    if source in ("wikipedia", "hybrid"):
        attribution += "\nИсточник описаний: Wikipedia (CC BY-SA, ссылки на статьи в маршруте)."
    return (
        f"Маршрут по дням · {plan.destination}, {days} {word}.{favorite_note}\n\n"
        f"{description}{more}\n\n"
        f"Время ориентировочное, часы работы пока не проверены.{attribution} "
        f"Хочешь что-нибудь изменить?"
    )
