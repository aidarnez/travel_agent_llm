from dataclasses import dataclass

# Bound a single selection to the size supported by guest drafts.
MAX_SELECTED_PLACES = 180


@dataclass(frozen=True, slots=True)
class Pace:
    start: int
    end: int
    breakfast: int
    lunch: int
    dinner: int
    rest: int
    active_limit: int
    gap: int


PACES = {
    "relaxed": Pace(600, 1200, 60, 90, 90, 45, 150, 15),
    "moderate": Pace(540, 1260, 45, 60, 60, 30, 210, 10),
    "packed": Pace(480, 1320, 30, 45, 60, 15, 240, 5),
}

MEALS = {
    "breakfast": (420, 660, 540, "Завтрак"),
    "lunch": (720, 930, 780, "Обед"),
    "dinner": (1080, 1290, 1140, "Ужин"),
}

EDITABLE_BREAKS = (*MEALS, "rest", "free_time")
CHECK_IN_MINUTES = 20
CHECK_OUT_MINUTES = 15
LUGGAGE_MINUTES = 15
FREE_TIME_THRESHOLD = 45

DURATIONS = {
    "museum": 90, "large_museum": 120, "architecture": 30, "monument": 20,
    "religious": 40, "viewpoint": 30, "park": 60, "street": 60,
    "restaurant": 75, "cafe": 45,
}


def pace_for(value):
    value = str(value or "").strip().casefold()
    if value in ("active", "насыщенный", "активный"):
        value = "packed"
    elif value in ("спокойный", "неторопливый", "без спешки"):
        value = "relaxed"
    return PACES.get(value, PACES["moderate"])
