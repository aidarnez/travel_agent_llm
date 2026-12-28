from dataclasses import dataclass
from math import asin, ceil, cos, radians, sin, sqrt

from .schemas import Point

UNKNOWN_TRAVEL_MINUTES = 20
ROAD_FACTOR = 1.3


@dataclass(frozen=True, slots=True)
class Leg:
    minutes: int
    km: float | None
    title: str
    walking: bool = False


ZERO = Leg(0, 0, "")
UNKNOWN = Leg(UNKNOWN_TRAVEL_MINUTES, None, "Дорога · оценка без координат")


def estimate(a: Point, b: Point) -> Leg:
    if a == b:
        return ZERO
    if a.coordinates is None or b.coordinates is None:
        if a.airport or b.airport:
            return Leg(75, None, "Дорога в аэропорт или из него · оценка без координат")
        return UNKNOWN
    if a.coordinates == b.coordinates:
        return ZERO
    lat_a, lon_a = map(radians, a.coordinates)
    lat_b, lon_b = map(radians, b.coordinates)
    h = sin((lat_b - lat_a) / 2)**2 + cos(lat_a) * cos(lat_b) * sin((lon_b - lon_a) / 2)**2
    km = 6371.0088 * 2 * asin(min(1, sqrt(h))) * ROAD_FACTOR
    speed, extra, title = (4.5, 0, "Пешком") if km <= 1.5 else (
        (18, 10, "Общественный транспорт") if km <= 5 else (25, 15, "Транспорт"))
    return Leg(5 * ceil((60 * km / speed + extra) / 5), km, title, km <= 1.5)


class DistanceMatrix:
    def __init__(self, points, estimator=estimate):
        unique = tuple(dict.fromkeys(points))
        self.legs = {(a, b): estimator(a, b) for a in unique for b in unique if a != b}

    def __call__(self, a, b):
        return ZERO if a is None or b is None or a == b else self.legs[a, b]
