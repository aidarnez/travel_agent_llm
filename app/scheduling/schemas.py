from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

ScheduleMode = Literal["reschedule", "optimize_day", "optimize_trip"]
Coordinates = tuple[float, float]


@dataclass(frozen=True, slots=True)
class Point:
    key: str
    coordinates: Coordinates | None = None
    airport: bool = False


@dataclass(frozen=True, slots=True)
class Visit:
    id: int
    title: str
    day: int
    position: int
    point: Point
    duration: int
    kind: str = "place"
    locked_day: bool = False
    locked_time: int | None = None
    preferred_time: int | None = None
    meal: str | None = None
    manual: bool = False
    source: str | None = None
    fixed_date: date | None = None
    fixed_fold: int = 0
    duration_estimated: bool = False
    slot_start: int | None = None
    pending_placement: bool = False
    selected: bool = False
    agent_meal: bool = False
    check_in_side: Literal["before", "after"] | None = None
    agent_museum: bool = False
    not_before: int = 0
    closes: int | None = None
    opens: int | None = None


@dataclass(frozen=True, slots=True)
class Ticket:
    key: str
    title: str
    point: Point
    at: datetime
    buffer: int
    estimated: bool = True
    rail: bool = False


@dataclass(frozen=True, slots=True)
class Hotel:
    key: str
    title: str
    point: Point
    check_in: date | None = None
    check_out: date | None = None
    earliest: int = 840
    latest: int = 1440
    checkout: int = 720
    breakfast: bool = False
    luggage: bool | None = None
    estimated: bool = True


@dataclass(frozen=True, slots=True)
class BreakOverride:
    start: int | None = None
    duration: int | None = None
    deleted: bool = False


@dataclass(frozen=True, slots=True)
class ScheduleBlock:
    key: str
    day: int
    kind: str
    title: str
    start: int
    duration: int


@dataclass(frozen=True, slots=True)
class TripScheduleInput:
    days: int
    visits: tuple[Visit, ...]
    start: date | None = None
    timezone: str = "UTC"
    pace: str = "moderate"
    arrival: Ticket | None = None
    departure: Ticket | None = None
    hotel: Hotel | None = None
    breaks: dict[str, BreakOverride] = field(default_factory=dict)
    luggage: bool = True
    city: str | None = None
    travelers: int = 1
    revision: str | None = None
    blocks: tuple[ScheduleBlock, ...] = ()
    manual_bounds: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class Warning:
    code: str
    day: int
    message: str
    visit_ids: tuple[int, ...] = ()
    hard: bool = False
    required_minutes: int | None = None
    available_minutes: int | None = None
    suggested_days: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Event:
    id: str
    kind: str
    day: int
    start: int
    end: int
    title: str
    point: Point | None = None
    visit_id: int | None = None
    booking_id: str | None = None
    generated: bool = True
    estimated: bool = False
    distance_km: float | None = None


@dataclass(slots=True)
class Day:
    number: int
    visits: tuple[Visit, ...]
    events: list[Event] = field(default_factory=list)
    warnings: list[Warning] = field(default_factory=list)
    unscheduled: list[int] = field(default_factory=list)
    travel_minutes: int = 0
    distance_km: float | None = 0.0
    available: int = 0
    used: int = 0
    overload: int = 0


@dataclass(frozen=True, slots=True)
class Metrics:
    travel_minutes: int
    distance_km: float | None
    scheduled_places: int
    unscheduled_places: int
    overloaded_days: int


@dataclass(slots=True)
class ScheduleResult:
    days: list[Day]
    warnings: list[Warning]
    before: Metrics
    after: Metrics
    improved: bool = False
    moved_places: int = 0
