"""Derive the stay independently of the transport search dates."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.scheduling import service
from app.scheduling.config import CHECK_IN_MINUTES
from app.scheduling.travel_time import estimate


def local_time(ticket, incoming, zone=None):
    stop = ticket.get("to" if incoming else "from")
    value = ticket.get("arrival_at" if incoming else "departure_at")
    if not isinstance(value, str) or len(value) < 16:
        return None
    try:
        moment = datetime.fromisoformat(value)
        named = zone or (stop.get("timezone") if isinstance(stop, dict) else None)
        if named:
            tz = ZoneInfo(named)
            return moment.astimezone(tz) if moment.tzinfo else moment.replace(tzinfo=tz)
        return moment
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        return None


def context(trip):
    meta = trip.meta or {}
    legs = meta.get("ticket_choice") or {}
    if not legs:
        return {}
    zone = (
        meta.get("timezone")
        or (meta.get("brief") or {}).get("timezone")
        or (meta.get("hybrid") or {}).get("timezone")
        or (meta.get("schedule") or {}).get("timezone")
    )
    result = {}
    for incoming, key in ((True, "outbound"), (False, "return")):
        row = legs.get(key)
        if not row:
            continue
        moment = local_time(row, incoming, zone)
        if not moment:
            return {"stay_unknown": True}
        ticket = service.normalize_ticket(row, incoming, [], trip.destination)
        result["arrival" if incoming else "departure"] = {
            "at": moment.isoformat(),
            "buffer": ticket.buffer,
            "coordinates": ticket.point.coordinates,
        }
    return result


def dates(brief):
    if brief.get("stay_unknown"):
        return None, None
    start, end = (str(brief.get(k) or "")[:10] for k in ("start_date", "end_date"))
    if not start or not end:
        return None, None
    if brief.get("arrival"):
        start = max(start, brief["arrival"]["at"][:10])
    if brief.get("departure"):
        end = min(end, brief["departure"]["at"][:10])
    return start, end


def fits(brief, hotel):
    """Never silently roll a late arrival over to another paid night."""
    start, end = dates(brief)
    if not start or not end or start >= end:
        return False
    if (hotel.get("check_in") or start) != start or (hotel.get("check_out") or end) != end:
        return False
    arrival = brief.get("arrival")
    if not arrival or arrival["at"][:10] != start:
        return True
    moment = datetime.fromisoformat(arrival["at"])
    transfer = estimate(service.Point("terminal", arrival["coordinates"]), service.point("hotel", hotel))
    delay = timedelta(minutes=arrival["buffer"] + transfer.minutes + CHECK_IN_MINUTES)
    finish = (
        (moment.astimezone(UTC) + delay).astimezone(moment.tzinfo)
        if moment.tzinfo
        else moment + delay
    )
    latest = service.clock(hotel.get("check_in_latest"), 1440)
    return (
        finish.date() == moment.date()
        and finish.hour * 60 + finish.minute <= latest
        and service.clock(hotel.get("check_in_time"), 840) + CHECK_IN_MINUTES <= latest
    )


def available(brief, found):
    return {**found, "hotels": [h for h in found.get("hotels", []) if fits(brief, h)]}
