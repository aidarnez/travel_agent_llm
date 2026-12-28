"""Use the same provider and filters as the booking panels; never relax hard criteria."""

import asyncio
import re

import httpx

from app import booking_options, booking_search, prefetch, stay
from app.agent import pick_hotels, pick_tickets
from app.booking_filters import BookingFilters, filter_patch, hotel_match, ticket_match
from app.config import get_settings
from app.place_search import km, optional
from app.places import city_center
from app.route_template_data import norm

KINDS = ("hotel", "outbound", "return")
LABEL = {"hotel": "Отели", "outbound": "Туда", "return": "Обратно"}


def period(value):
    if value in {"morning", "day", "evening", "night"}:
        return {"period": value}
    match = re.fullmatch(r"(>=|<=|>|<|=)?(\d\d?):(\d\d)", value.strip())
    if not match or int(match[2]) > 23 or int(match[3]) > 59:
        raise ValueError("Уточните время в формате ЧЧ:ММ.")
    minutes = int(match[2]) * 60 + int(match[3])
    op = match[1] or "="
    result = {"period": "exact"}
    if op in (">=", ">", "="):
        result["from_minutes"] = minutes + (op == ">")
    if op in ("<=", "<", "="):
        result["to_minutes"] = minutes - (op == "<")
    return result


def constraints(trip, turn, state):
    f = {}
    if turn.hotel:
        state["hotel"] = turn.hotel
    if turn.district:
        f["district"] = turn.district
    if turn.night or turn.stay:
        f.update(budget=turn.night or turn.stay, budget_unit="night" if turn.night else "stay")
    t = {
        key: v
        for key, v in dict(
            mode=turn.mode,
            airline=turn.carrier or None,
            budget=turn.fare,
            max_transfers=turn.transfers,
            bags=turn.bags,
        ).items()
        if v is not None
    }
    if turn.carrier:
        t["mode"] = "avia"
    for side, times in turn.times.items():
        t[side] = {key: period(value) for key, value in times.items()}
    patch = BookingFilters.model_validate({"hotel": f, "tickets": t})
    data = filter_patch(trip.meta.get("booking_filters") or {}, patch)
    trip.meta = {**trip.meta, "booking_filters": data}
    return BookingFilters.model_validate(data).model_dump(mode="json", by_alias=True)


async def search(brief, kind, settings, name, seen=()):
    hotel = kind == "hotel"
    filters = settings["hotel" if hotel else "tickets"]
    args = (
        booking_options._hotel_query(brief, filters)
        if hotel
        else booking_options._direction_query(brief, kind, filters)
    )
    if not args:
        return None, booking_search._unavailable(brief, kind)
    if not get_settings().tutu_enabled:
        return None, "Поиск Туту отключён."
    title = (
        (f"«{name}», " if name else "") + f"{args['check_in']} — {args['check_out']}"
        if hotel
        else args["date"]
    )
    try:
        async with asyncio.timeout(14):
            response = await prefetch.search("hotels" if hotel else "tickets", args)
            if hotel:
                if any(response.get(k) != args[k] for k in ("check_in", "check_out", "adults", "city")):
                    return None, "Даты или гости в ответе поставщика отличаются."
                if name and not any(norm(name) in norm(h.get("name")) for h in response["hotels"]):
                    # Tutu has pages, no hotel-name predicate. Check at most two
                    # additional pages and never put alternatives in named results.
                    pages = await asyncio.gather(
                        *(prefetch.search("hotels", dict(args, page=n)) for n in (2, 3)),
                        return_exceptions=True,
                    )
                    pool = {h["id"]: h for h in response["hotels"]}
                    for page in pages:
                        if isinstance(page, dict) and all(
                            page.get(k) == args[k] for k in ("check_in", "check_out", "adults", "city")
                        ):
                            pool.update({h["id"]: h for h in page.get("hotels", [])})
                    response = {**response, "hotels": list(pool.values())}
                f = dict(filters)
                central = norm(f.get("district") or "") in ("центр", "в центре", "центральный")
                center = await optional(city_center(brief["destination"]), None) if central else None
                if center:
                    f["district"] = ""
                rows = []
                for h in stay.available(brief, response)["hotels"]:
                    if (
                        not h.get("id")
                        or not h.get("name")
                        or h["id"] in seen
                        or name
                        and norm(name) not in norm(h["name"])
                        or hotel_match(h, f) != []
                    ):
                        continue
                    if center and (
                        h.get("lat") is None
                        or h.get("lon") is None
                        or km(center, (h["lat"], h["lon"])) > f["radius_km"]
                    ):
                        continue
                    rows.append(h)
                block = await pick_hotels({**response, "hotels": rows}, None) if rows else None
            else:
                rows = [
                    r
                    for r in response.get("items", [])
                    if r.get("id")
                    and r["id"] not in seen
                    and (filters["mode"] == "both" or r.get("mode") == filters["mode"])
                    and str(r.get("departure_at", ""))[:10] == args["date"]
                    and ticket_match(r, filters, filters[kind], budget=filters.get("budget")) == []
                ]
                block = await pick_tickets({**response, "items": rows}, None) if rows else None
            if block:
                notice = ""
                if hotel and brief.get("arrival"):
                    arrival = brief["arrival"]["at"]
                    if arrival[:10] != str(brief.get("start_date"))[:10]:
                        notice = f" Заезд с местной даты прибытия {arrival[:10]}."
                    if arrival[11:16] < "08:00":
                        notice += " Прибытие в " + arrival[11:16] + ". Ранний заезд не подтверждён."
                return (
                    block,
                    f"{title} · вариантов — {len(block['items'])}. Это предложения, покупок нет." + notice,
                )
            if response.get("errors") or response.get("error"):
                return None, f"{title} · поставщик не вернул полный ответ."
            return None, f"{title} · в выдаче нет подтверждённых совпадений с условиями."
    except (TimeoutError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None, f"{title} · не удалось проверить предложения Туту."


def choose(trip, kind, number, state):
    block = (trip.meta.get("hotels") if kind == "hotel" else (trip.meta.get("tickets") or {}).get(kind)) or {}
    rows = block.get("items") or []
    if not 1 <= number <= len(rows) or rows[number - 1].get("id") not in state.get("shown", {}).get(kind, []):
        raise ValueError("Уточните номер из последней выдачи.")
    row = dict(rows[number - 1])
    brief = booking_search.trip_brief(trip)
    if kind == "hotel":
        row.update({k: block.get(k) for k in ("check_in", "check_out", "adults")})
        if not stay.fits(brief, row):
            raise ValueError("Даты проживания изменились. Нужен новый поиск.")
        selection = {"hotel": row}
        previous = trip.meta.get("hotel_choice") or {}
    else:
        expected = prefetch.ticket_args(brief, kind)
        if not expected or any(
            block.get(k) != expected.get(k) for k in ("date", "passengers", "origin", "destination")
        ):
            raise ValueError("Даты или направление изменились. Нужен новый поиск.")
        tickets = trip.meta.get("ticket_choice") or {}
        previous = tickets.get(kind) or {}
        if not booking_options.compatible_legs({**tickets, kind: row}):
            raise ValueError("Обратный рейс отправляется до прибытия.")
        selection = {"tickets": {kind: row}}
    if previous.get("booked"):
        raise ValueError("Уже есть подтверждённая бронь. Сохранил её.")
    booking_options.apply_selection(trip, selection)
    return row["id"]
