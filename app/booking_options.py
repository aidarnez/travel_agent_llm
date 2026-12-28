"""Booking queries and selections shared by the booking screen and chat."""

import asyncio
from datetime import date, datetime, timedelta
from itertools import product

from app import booking_search, prefetch
from app.booking_filters import effective_filters, hotel_match, qualified, ticket_match
from app.config import get_settings
from app.tutu import checkout_link, fetch_hotel_details


def _hotel_query(brief, hotel):
    args = prefetch.hotel_args(brief)
    if not args:
        return None
    nights = (date.fromisoformat(args["check_out"]) - date.fromisoformat(args["check_in"])).days
    budget = hotel["budget"]
    # The provider's per-night filter is a coarse preselection. The stay total is checked below.
    if budget is not None:
        args["price_max_per_night"] = budget if hotel["budget_unit"] == "night" else (budget + nights - 1) // nights
    if hotel["min_rating"] is not None:
        args["min_rating"] = hotel["min_rating"]
    if hotel["hotel_type"]:
        args["hotel_types"] = ["guesthouse" if hotel["hotel_type"] == "guest_house" else hotel["hotel_type"]]
    if hotel["stars"]:
        args["stars"] = [hotel["stars"]]
    if hotel["landmark"]:
        args["landmark"] = hotel["landmark"]
    args["include_rates"] = (
        any(
            hotel[k]
            for k in (
                "private_room",
                "private_bath",
                "free_cancellation",
                "bed",
                "kitchen",
                "air_conditioning",
                "parking",
                "pets",
            )
        )
        or hotel["breakfast"] != "any"
    )
    args["expanded"] = True
    return args


def _direction_query(brief, kind, filters):
    args = prefetch.ticket_args(brief, kind)
    if not args:
        return None
    args.update(mode=filters["mode"], sort=filters["sort"], include_fares=True)
    if filters["max_transfers"] == 0:
        args["direct_only"] = True
    if filters["budget"] is not None:
        args["price_max"] = filters["budget"]
    if filters["airline"]:
        args["airline"] = filters["airline"]
    if filters["service_class"]:
        args["service_class"] = filters["service_class"]
    if filters["seat_category"]:
        args["seat_category"] = filters["seat_category"]
    return args


def _query_set(brief, filters):
    out = _direction_query(brief, "outbound", filters)
    back = _direction_query(brief, "return", filters)
    if filters["itinerary"] == "outbound":
        return {"outbound": out}
    if filters["itinerary"] == "return":
        return {"return": back}
    return {
        **(
            {"outbound": {**out, "mode": "rail"} if out else None, "return": {**back, "mode": "rail"} if back else None}
            if filters["mode"] != "avia"
            else {}
        ),
        **(
            {"linked": {**out, "mode": "avia", "return_date": back["date"]} if out and back else None}
            if filters["mode"] != "rail"
            else {}
        ),
    }


def _poll(kind, args, refresh=False):
    if not get_settings().tutu_enabled:
        return "disabled", {}
    if args is None:
        return "unavailable", {}
    state, result = prefetch.poll(kind, args, retry=refresh)
    return state, result or {}


def _sort_tickets(items, sort, arrival_day=None):
    if sort == "duration":
        def key(item):
            return (item.get("duration_min") or float("inf"), item.get("price_total") or float("inf"))
    elif sort == "departure":
        def key(item):
            return (str(item.get("departure_at") or "9999"), item.get("price_total") or float("inf"))
    else:
        def key(item):
            return (item.get("price_total") or float("inf"), item.get("duration_min") or float("inf"))
    if not arrival_day:
        return sorted(items, key=key)

    from app.stay import local_time

    def rank(item):
        legs = item.get("legs") or []
        arrival = local_time(legs[0] if len(legs) == 2 else item, True)
        # A late evening arrival leaves almost no time in the city, even on the right date.
        same_day = arrival and arrival.date().isoformat() == arrival_day
        return (not same_day, bool(same_day and arrival.hour >= 15), key(item))

    return sorted(items, key=rank)


def _fits_order(outbound, backward):
    try:
        return datetime.fromisoformat(outbound["arrival_at"]) < datetime.fromisoformat(backward["departure_at"])
    except (KeyError, ValueError, TypeError):
        return False


def _ticket_price(item):
    return (
        item.get("price_total")
        if isinstance(item.get("price_total"), (int, float)) and item["price_total"] > 0
        else None
    )


def _rail_pairs(outbound, backward, filters, arrival_day=None):
    # The cheapest eligible combinations use the front of each price-sorted leg.
    head = _sort_tickets(outbound, "price", arrival_day)[:10]
    tail = _sort_tickets(backward, "price")[:10]
    pairs = []
    for out, back in product(head, tail):
        price_a, price_b = _ticket_price(out), _ticket_price(back)
        if not (price_a and price_b) or out.get("currency") != back.get("currency") or not _fits_order(out, back):
            continue
        price = price_a + price_b
        comparable = out.get("currency", "RUB") == "RUB"
        if filters["budget"] is not None and comparable and price > filters["budget"]:
            continue
        identifier = booking_search._query_key("rail_pair", {"out": out["id"], "back": back["id"]})
        pairs.append(
            {
                "id": identifier,
                "mode": "rail",
                "legs": [out, back],
                "price_total": price,
                "currency": out.get("currency"),
                "price_estimate": True,
                "separate_tickets": True,
                "carrier": out.get("carrier"),
                "departure_at": out.get("departure_at"),
                "duration_min": (out.get("duration_min") or 0) + (back.get("duration_min") or 0),
                "unverified": list(
                    dict.fromkeys(
                        [
                            *(out.get("unverified") or []),
                            *(back.get("unverified") or []),
                            *(["бюджет в рублях"] if filters["budget"] is not None and not comparable else []),
                        ]
                    )
                ),
            }
        )
    return pairs


def _linked_items(items, filters):
    exact, close = [], []
    for item in items:
        legs = item.get("legs") or []
        if len(legs) != 2 or not _fits_order(*legs):
            continue
        checks = [
            ticket_match(leg, filters, filters[direction])
            for leg, direction in zip(legs, ("outbound", "return"), strict=False)
        ]
        if any(check is None for check in checks):
            continue
        price = _ticket_price(item)
        comparable = item.get("currency", "RUB") == "RUB"
        if filters["budget"] is not None and comparable and price and price > filters["budget"]:
            continue
        missing = list(dict.fromkeys(label for check in checks for label in check))
        if not price:
            missing.append("цена")
        if filters["budget"] is not None and not comparable:
            missing.append("бюджет в рублях")
        if missing:
            close.append({**item, "unverified": missing})
        else:
            exact.append(item)
    return exact, close


def _overnight_query(args, filters, direction):
    if not args or args["mode"] == "avia":
        return None
    leg = filters[direction]
    enabled = leg["include_overnight"]
    if not (filters["flexible_dates"] if enabled is None else enabled):
        return None
    outbound = direction == "outbound"
    period = leg["departure"]["period"]
    if period not in ("any", "exact", "evening" if outbound else "night"):
        return None
    try:
        day = date.fromisoformat(args["date"]) + timedelta(days=-1 if outbound else 1)
    except (ValueError, OverflowError):
        return None
    if day < date.today():
        return None
    if (filters["earliest_date"] and str(day) < filters["earliest_date"]) or (
        filters["latest_date"] and str(day) > filters["latest_date"]
    ):
        return None
    return {**args, "date": str(day), "mode": "rail"}


def _rail_dates(items, direction, day, leg, *, adjacent=None):
    """Provider times are local to their respective stations, including the date."""
    for item in items:
        if item.get("mode") != "rail":
            if not adjacent:
                yield item
            continue
        dep = str(item.get("departure_at") or "")
        arr = str(item.get("arrival_at") or "")
        if not adjacent:
            if dep and dep[:10] != day:
                continue
            if direction == "outbound" and leg["arrival"]["period"] != "any" and arr and arr[:10] != day:
                continue
            yield item
            continue
        if dep[:10] != adjacent or len(dep) < 16 or len(arr) < 16:
            continue
        try:
            departure, arrival = datetime.fromisoformat(dep), datetime.fromisoformat(arr)
            if arrival <= departure:
                continue
        except (ValueError, TypeError):
            continue
        if direction == "outbound":
            if departure.hour < 18 or arr[:10] != day:
                continue
        elif departure.hour >= 6:
            continue
        yield {**item, "overnight": "previous_evening" if direction == "outbound" else "next_night"}


def _limit_tickets(items, limit):
    # A full page of daytime offers should not hide the only overnight train.
    page = items[:limit]
    if len(items) > limit and not any(x.get("overnight") for x in page):
        extra = next((x for x in items[limit:] if x.get("overnight")), None)
        if extra:
            page[-1] = extra
    return page


def _transport(brief, filters, *, refresh=False):
    rules = _query_set(brief, filters)
    queries = {section: _poll("tickets", args, refresh) for section, args in rules.items()}
    singles, closest = {}, {}
    for direction in ("outbound", "return"):
        args = rules.get(direction)
        leg = filters[direction]
        _, result = queries.get(direction, ("unavailable", {}))
        items = list(_rail_dates(result.get("items") or [], direction, args["date"], leg)) if args else []
        extra = _overnight_query(args, filters, direction)
        if extra:
            extra_key = direction + "_overnight"
            queries[extra_key] = _poll("tickets", extra, refresh)
            _, extra_result = queries[extra_key]
            items.extend(
                _rail_dates(extra_result.get("items") or [], direction, args["date"], leg, adjacent=extra["date"])
            )
        budget = filters["budget"] if filters["itinerary"] != "roundtrip" else None
        singles[direction], closest[direction] = qualified(
            items,
            lambda item, direction=direction, budget=budget: ticket_match(
                item, filters, filters[direction], budget=budget
            ),
        )
    itinerary = filters["itinerary"]
    arrival_day = prefetch._iso(brief.get("start_date")) if itinerary != "return" else None
    if itinerary == "roundtrip":
        air, close_air = _linked_items(queries.get("linked", ("", {}))[1].get("items") or [], filters)
        rail = _rail_pairs(singles["outbound"], singles["return"], filters, arrival_day)
        close_rail = [pair for pair in rail if pair["unverified"]]
        rail = [pair for pair in rail if not pair["unverified"]]
        if not rail and (closest["outbound"] or closest["return"]):
            close_rail = _rail_pairs(
                [*singles["outbound"], *closest["outbound"]],
                [*singles["return"], *closest["return"]],
                filters,
                arrival_day,
            )
        exact, close = [*air, *rail], [*close_air, *close_rail]
    else:
        exact, close = singles[itinerary], closest[itinerary]
    status_values = [status for status, _ in queries.values()]
    failed = any(status == "error" or result.get("errors") for status, result in queries.values())
    pending = "loading" in status_values
    if pending:
        status = "loading"
    elif exact or close:
        status = "partial" if failed else "ready"
    elif failed:
        status = "error"
    elif "disabled" in status_values:
        status = "disabled"
    elif "ready" in status_values:
        status = "empty"
    else:
        status = "unavailable"
    ranked = _sort_tickets(exact, filters["sort"])
    # Reserve the best arrival per mode before truncation, keeping inexpensive
    # later arrivals available for manual selection in the remaining slots.
    if ranked:
        preferred = _sort_tickets(ranked, filters["sort"], arrival_day)
        first_by_mode = {}
        for item in preferred:
            first_by_mode.setdefault(item.get("mode"), item)
        ids = {item["id"] for item in first_by_mode.values()}
        ranked = [*first_by_mode.values(), *(item for item in ranked if item["id"] not in ids)]
    # Reserve seats in the page, then restore the sort promised by the UI.
    page = _sort_tickets(_limit_tickets(ranked, 24), filters["sort"], arrival_day)
    nearest = [] if ranked else _limit_tickets(_sort_tickets(close, filters["sort"], arrival_day), 8)
    return status, page, nearest


def _identifier(section, brief, filters):
    context = {k: str(brief.get(k) or "") for k in ("origin", "destination", "start_date", "end_date", "travelers")}
    if section == "hotel":
        from app.stay import dates

        context["stay"] = dates(brief)
    return booking_search._query_key(section, {**context, "filters": filters})


def hotel_date_conflict(brief, key):
    """Detect a hotel preview made without the currently selected transport."""
    from app.stay import dates

    original = {k: v for k, v in brief.items() if k not in ("arrival", "departure", "stay_unknown")}
    start, end = dates(brief)
    if (start, end) == dates(original):
        return None
    filters = effective_filters(original).hotel.model_dump(mode="json")
    if key != _identifier("hotel", original, filters):
        return None
    if not start or not end or start >= end:
        message = booking_search._unavailable(brief, "hotel")
    else:
        period = " – ".join(date.fromisoformat(d).strftime("%d.%m") for d in (start, end))
        message = f"По билетам проживание нужно на {period}. Обновите страницу и выберите отель на эти даты."
    return dict(code="hotel_dates_changed", check_in=start, check_out=end, message=message)


def _hotel(brief, filters, refresh):
    args = _hotel_query(brief, filters)
    status, found = _poll("hotels", args, refresh)
    if not args or not found:
        return status, found, [], []
    from app.stay import available

    found = available(brief, found)
    exact, nearby = qualified(found.get("hotels") or [], lambda item: hotel_match(item, filters))
    exact.sort(key=lambda item: (item.get("price_total") or float("inf"), -(item.get("rating") or 0)))
    if filters["breakfast"] == "preferred":
        exact.sort(key=lambda item: item.get("breakfast") is not True)
    status = "partial" if found.get("errors") else "ready" if exact or nearby else "empty"
    return status, found, exact[:48], nearby[:8] if not exact else []


def _public(item):
    return booking_search._public_item(
        {**item, **({"legs": [_public(leg) for leg in item["legs"]]} if isinstance(item.get("legs"), list) else {})}
    )


def snapshot(brief, *, refresh=False, scope="all", expose=True, split=False):
    """Resolve the current filters against one set of trip dates."""
    effective, preliminary = prefetch.booking_dates(brief)
    settings = effective_filters(effective).model_dump(mode="json", by_alias=True)
    rows = {}
    if scope in ("all", "hotel"):
        hotel = settings["hotel"]
        status, found, items, close = _hotel(effective, hotel, refresh)
        row = {
            "status": status,
            "key": _identifier("hotel", effective, hotel),
            "result": {k: v for k, v in found.items() if k not in ("hotels", "errors")},
        }
        row["result"].update(items=items, nearest=close)
        if status == "unavailable":
            row["message"] = booking_search._unavailable(effective, "hotel")
        rows["hotel"] = row
    if scope in ("all", "tickets"):
        requested = settings["tickets"]
        # The two columns are independent, including their time and price constraints.
        sections = ("outbound", "return") if split else (requested["itinerary"],)
        for section in sections:
            filters = {**requested, "itinerary": section}
            status, items, close = _transport(effective, filters, refresh=refresh)
            rows[section] = {
                "status": status,
                "key": _identifier(section, effective, filters),
                "result": {"items": items, "nearest": close, "passengers": prefetch._people(effective)},
            }
            if status == "unavailable":
                rows[section]["message"] = booking_search._unavailable(effective, section)
    for row in rows.values():
        row.update(
            preliminary=preliminary,
            search_dates={
                "start_date": prefetch._iso(effective.get("start_date")),
                "end_date": prefetch._iso(effective.get("end_date")),
            },
        )
        if expose:
            for key in ("items", "nearest"):
                row["result"][key] = [_public(item) for item in row["result"][key]]
    if "hotel" in rows and (args := prefetch.hotel_args(effective)):
        rows["hotel"]["search_dates"] = dict(start_date=args["check_in"], end_date=args["check_out"])
    return {
        "sections": rows,
        "filters": settings,
        "suggested_budget": effective_filters({**effective, "booking_filters": {}}).tickets.budget,
    }


def lookup(brief, section, item_id, key):
    if section in ("outbound", "return"):
        # Revalidate only the selected direction, without starting a second supplier search.
        stored = brief.get("booking_filters") or {}
        brief = {**brief, "booking_filters": {**stored, "tickets": {**stored.get("tickets", {}), "itinerary": section}}}
    rows = snapshot(brief, scope="hotel" if section == "hotel" else "tickets", expose=False)["sections"]
    row = rows.get(section, {})
    if not key or row.get("key") != key or row.get("preliminary"):
        return None
    result = row.get("result") or {}
    item = next(
        (item for item in [*result.get("items", []), *result.get("nearest", [])] if str(item["id"]) == item_id), None
    )
    return (item, result) if item else None


async def details(brief, item_id, key):
    match = lookup(brief, "hotel", item_id, key)
    if not match:
        return None
    offer, stay = match
    return await fetch_hotel_details(
        offer.get("hotel_id") or offer["id"], stay["check_in"], stay["check_out"], stay["adults"]
    )


async def _with_checkout(item):
    result = _public(item)
    if item.get("checkout_ref") or not result.get("url"):
        try:
            result["url"] = await asyncio.wait_for(checkout_link(item), timeout=5)
        except TimeoutError:
            # A provider outage should not prevent saving the itinerary choice.
            result["url"] = item.get("url")
    return _public(result)


async def select_offer(brief, section, item_id, key):
    match = lookup(brief, section, item_id, key)
    if not match:
        return None
    offer, result = match
    if section == "hotel":
        chosen = await _with_checkout(offer)
        chosen.update(check_in=result.get("check_in"), check_out=result.get("check_out"), adults=result.get("adults"))
        return {"hotel": chosen}
    itinerary = section
    if itinerary == "roundtrip" and offer.get("separate_tickets"):
        legs = await asyncio.gather(*(_with_checkout(leg) for leg in offer["legs"]))
        choices = dict(zip(("outbound", "return"), legs, strict=False))
    elif itinerary == "roundtrip":
        selected = await _with_checkout(offer)
        # A linked fare is paid once; both legs retain the same checkout URL.
        choices = {
            direction: {
                **leg,
                "id": selected["id"] + ":" + direction,
                "url": selected.get("url"),
                "price_total": selected.get("price_total") if direction == "outbound" else None,
                "currency": selected.get("currency"),
                "passengers": selected.get("passengers"),
                "roundtrip_price": selected.get("price_total"),
                "roundtrip_id": selected["id"],
            }
            for direction, leg in zip(("outbound", "return"), selected["legs"], strict=False)
        }
    else:
        choices = {itinerary: await _with_checkout(offer)}
    return {"tickets": choices}


def compatible_legs(legs):
    out, back = legs.get("outbound"), legs.get("return")
    return not out or not back or not (out.get("arrival_at") and back.get("departure_at")) or _fits_order(out, back)


def apply_selection(trip, selection):
    meta = dict(trip.meta or {})
    if selection.get("hotel"):
        hotel = selection["hotel"]
        saved = meta.get("hotel_choice") or {}
        meta["hotel_choice"] = (
            {**hotel, "booked": True} if saved.get("id") == hotel.get("id") and saved.get("booked") else hotel
        )
    if selection.get("tickets"):
        previous = dict(meta.get("ticket_choice") or {})
        for direction, ticket in selection["tickets"].items():
            saved = previous.get(direction) or {}
            # One leg of a linked fare can't be retained as a separate ticket.
            if saved.get("roundtrip_id") and len(selection["tickets"]) == 1:
                previous = {k: v for k, v in previous.items() if (v or {}).get("roundtrip_id") != saved["roundtrip_id"]}
            previous[direction] = (
                {**ticket, "booked": True} if saved.get("id") == ticket.get("id") and saved.get("booked") else ticket
            )
        meta["ticket_choice"] = previous
        meta.pop("hotels", None)
    trip.meta = meta
