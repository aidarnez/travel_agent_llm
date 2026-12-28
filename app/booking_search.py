"""Provider-only booking search. Offers are transient; confirmed choices live on the trip."""

import hashlib

from app import prefetch
from app.config import get_settings
from app.tutu import checkout_link, fetch_hotel_details, hotel_photos


def trip_brief(trip, preferences=None):
    brief = dict((trip.meta or {}).get("brief") or {})
    if "booking_filters" in (trip.meta or {}):
        brief["booking_filters"] = trip.meta["booking_filters"]
    # Persisted trip city/dates are authoritative, including explicitly cleared dates.
    brief.update(destination=trip.destination, start_date=trip.start_date, end_date=trip.end_date)
    if "origin" not in brief:
        brief["origin"] = (preferences or {}).get("home_city")
    if not brief.get("travelers"):
        brief["travelers"] = (preferences or {}).get("travelers") or 1
    from app.stay import context

    return {**brief, **context(trip)}


def _query_key(kind, args):
    return hashlib.sha256(prefetch._key(kind, args).encode()).hexdigest()


def queries(brief):
    brief, _ = prefetch.booking_dates(brief)
    return {
        "hotel": ("hotels", prefetch.hotel_args(brief)),
        "outbound": ("tickets", prefetch.ticket_args(brief, "outbound")),
        "return": ("tickets", prefetch.ticket_args(brief, "return")),
    }


def _unavailable(brief, section):
    if not brief.get("destination"):
        return "Укажите город поездки."
    if section == "hotel" and prefetch._NO_HOTEL.search(str(brief.get("accommodation") or "")):
        return "Жильё уже есть — поиск отеля не нужен."
    if section != "hotel":
        transport = str(brief.get("transport") or "")
        origin = str(brief.get("origin") or "").strip().casefold().replace("ё", "е")
        destination = str(brief.get("destination") or "").strip().casefold().replace("ё", "е")
        if prefetch._OWN.search(transport) or origin == destination:
            return "Билеты не нужны: поездка своим ходом или в своём городе."
        if not origin:
            return "Укажите город отправления."
    if prefetch._people(brief) > 6:
        return "Туту поддерживает поиск не более чем для 6 путешественников за раз."
    if section == "hotel":
        from app.stay import dates

        start, end = dates(brief)
        if brief.get("stay_unknown"):
            return "Для подбора жилья нужно уточнить местное время рейса."
        if start and end and start >= end and (brief.get("arrival") or brief.get("departure")):
            return "Между прибытием и отправлением нет ночёвки."
    if (
        section == "hotel"
        and prefetch._iso(brief.get("start_date")) == prefetch._iso(brief.get("end_date"))
        and prefetch._iso(brief.get("start_date"))
    ):
        return "Поездка на один день — ночёвка не запланирована."
    return "Укажите будущие даты поездки в параметрах."


def _public_item(item):
    # Provider references are internal. Do not expose arbitrary URI schemes.
    result = {k: v for k, v in item.items() if k != "checkout_ref"}
    for key in ("url", "photo"):
        if result.get(key) and not (isinstance(result[key], str) and result[key].startswith(("https://", "http://"))):
            result[key] = None
    if "photos" in result:
        result["photos"] = hotel_photos(result["photos"])
    return result


def public_result(kind, found):
    items = found.get("hotels" if kind == "hotels" else "items") or []
    result = {k: v for k, v in found.items() if k not in ("hotels", "items", "errors")}
    result.update(source="tutu", items=[_public_item(i) for i in items])
    return result


def search_snapshot(brief, refresh=False):
    """Independent partial results: a failed train search never hides hotels."""
    sections = {}
    effective, preliminary = prefetch.booking_dates(brief)
    for section, (kind, args) in queries(effective).items():
        if not get_settings().tutu_enabled:
            sections[section] = {"status": "disabled", "message": "Поиск Туту отключён."}
        elif not args:
            sections[section] = {"status": "unavailable", "message": _unavailable(effective, section)}
        else:
            state, found = prefetch.poll(kind, args, retry=refresh)
            row = {"status": state, "key": _query_key(kind, args)}
            if found is not None:
                if section == "hotel":
                    from app.stay import available

                    found = available(effective, found)
                row["result"] = public_result(kind, found)
                row["status"] = "partial" if found.get("errors") else "ready" if row["result"]["items"] else "empty"
            sections[section] = row
        sections[section].update(
            preliminary=preliminary,
            search_dates={
                "start_date": prefetch._iso(effective.get("start_date")),
                "end_date": prefetch._iso(effective.get("end_date")),
            },
        )
        if section == "hotel" and args:
            sections[section]["search_dates"] = dict(start_date=args["check_in"], end_date=args["check_out"])
    return sections


async def choose_offer(brief, section, item_id, key):
    """Resolve a selection only against the current server-side provider query."""
    if prefetch.booking_dates(brief)[1]:
        return None  # Preliminary estimates must not become confirmed choices.
    kind, args = queries(brief)[section]
    if not args or key != _query_key(kind, args):
        return None
    state, found = prefetch.poll(kind, args)
    if state != "ready" or found is None:
        return None
    items = found.get("hotels" if kind == "hotels" else "items") or []
    item = next((i for i in items if str(i.get("id")) == item_id), None)
    if not item:
        return None
    if section == "hotel":
        from app.stay import fits

        if not fits(brief, item):
            return None
    result = _public_item(item)
    if item.get("checkout_ref") or not result.get("url"):
        result["url"] = await checkout_link(item)
        result = _public_item(result)
    if section == "hotel":
        # Keep the selected stay's own dates and guest count, not future search parameters.
        result.update(check_in=found.get("check_in"), check_out=found.get("check_out"), adults=found.get("adults"))
    return result


async def hotel_details(brief, item_id, key, saved=None):
    """Fetch details only for a real cached offer or the trip's saved hotel."""
    if not get_settings().tutu_enabled:
        return None
    if saved and str(saved.get("id")) == item_id:
        check_in, check_out = prefetch._iso(saved.get("check_in")), prefetch._iso(saved.get("check_out"))
        adults = saved.get("adults")
    else:
        check_in = check_out = adults = None
    if not (check_in and check_out and adults):
        kind, args = queries(brief)["hotel"]
        if not args or key != _query_key(kind, args):
            return None
        state, found = prefetch.poll(kind, args)
        if (
            state != "ready"
            or not found
            or not any(str(item.get("id")) == item_id for item in found.get("hotels") or [])
        ):
            return None
        check_in, check_out, adults = args["check_in"], args["check_out"], args["adults"]
    if not isinstance(adults, int) or not 1 <= adults <= 6:
        return None
    hotel_id = saved.get("hotel_id") if saved and str(saved.get("id")) == item_id else None
    return await fetch_hotel_details(hotel_id or item_id, check_in, check_out, adults)
