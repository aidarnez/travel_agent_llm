"""Conservative city-transfer estimates, never a claim about a specific service."""

import re
from math import ceil, isfinite

WALK_LIMIT = 3500
ACCESS = 350  # metres to/from stops, included in the transfer time
MIN_RIDE = 1500
MAX_RIDE = 14000
MAX_RIDES = 2


def allowed(brief):
    text = " ".join(str(brief.get(k) or "") for k in ("request", "notes", "transport"))
    return not re.search(
        r"(?:только|исключительно|везде|строго) пешком|без (?:общественного |городского )?транспорта|"
        r"не (?:хотим|хочу) (?:ездить|пользоваться транспортом)|пеший маршрут|walk(?:ing)? only",
        text,
        re.I,
    ) and str(brief.get("transport", "")).casefold() not in ("walk", "walking", "пешком")


def ride(meters, walked, rides):
    if (
        not isfinite(meters)
        or meters <= MIN_RIDE
        or meters > MAX_RIDE
        or rides >= MAX_RIDES
        or walked + ACCESS > WALK_LIMIT
    ):
        return None
    # Use the distance matrix already checked for this trip. Include access,
    # a wait/boarding margin and an urban speed assumption of 18 km/h.
    return 5 * ceil((15 + meters / 300) / 5)
