"""Shared criteria for search from chat and from the booking screen."""

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Money = int
TimePeriod = Literal["any", "morning", "day", "evening", "night", "exact"]


class Criteria(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TimeFilter(Criteria):
    period: TimePeriod = "any"
    minutes: int = Field(default=720, ge=0, le=1439)
    from_minutes: int | None = Field(default=None, ge=0, le=1439)
    to_minutes: int | None = Field(default=None, ge=0, le=1439)

    @model_validator(mode="after")
    def ordered_time_window(self):
        if self.from_minutes is not None and self.to_minutes is not None and self.from_minutes > self.to_minutes:
            raise ValueError("Конец диапазона раньше начала")
        return self


class LegFilters(Criteria):
    # None follows the trip's date flexibility until the user makes a choice.
    include_overnight: bool | None = None
    departure: TimeFilter = Field(default_factory=TimeFilter)
    arrival: TimeFilter = Field(default_factory=TimeFilter)


class TicketFilters(Criteria):
    itinerary: Literal["outbound", "return", "roundtrip"] = "outbound"
    mode: Literal["both", "avia", "rail"] = "both"
    budget: Money | None = Field(default=None, ge=1, le=10_000_000)
    outbound: LegFilters = Field(default_factory=LegFilters)
    return_: LegFilters = Field(default_factory=LegFilters, alias="return")
    max_transfers: int | None = Field(default=None, ge=0, le=4)
    max_duration: int | None = Field(default=None, ge=15, le=4320)
    airline: str = Field(default="", max_length=85)
    station: str = Field(default="", max_length=120)
    bags: bool = False
    refundable: bool = False
    service_class: Literal["", "economy", "business", "first"] = ""
    seat_category: Literal["", "SEDENTARY", "RESERVED_SEAT", "COMPARTMENT", "LUX", "SOFT", "SHARED"] = ""
    sort: Literal["price", "duration", "departure"] = "price"
    flexible_dates: bool = True
    earliest_date: date | None = None
    latest_date: date | None = None

    @model_validator(mode="after")
    def ordered_flexible_dates(self):
        if self.earliest_date and self.latest_date and self.latest_date < self.earliest_date:
            raise ValueError("Конец диапазона раньше начала")
        return self


class HotelFilters(Criteria):
    budget: Money | None = Field(default=None, ge=1, le=10_000_000)
    budget_unit: Literal["night", "stay"] = "stay"
    private_room: bool = False
    private_bath: bool = False
    breakfast: Literal["any", "included", "excluded", "preferred"] = "any"
    free_cancellation: bool = False
    min_rating: float | None = Field(default=None, ge=0, le=10)
    district: str = Field(default="", max_length=120)
    landmark: str = Field(default="", max_length=140)
    radius_km: float = Field(default=2, ge=0.1, le=30)
    hotel_type: Literal["", "hotel", "apartments", "hostel", "guest_house", "room"] = ""
    stars: int | None = Field(default=None, ge=1, le=5)
    bed: str = Field(default="", max_length=100)
    kitchen: bool = False
    air_conditioning: bool = False
    parking: bool = False
    pets: bool = False


class BookingFilters(Criteria):
    tickets: TicketFilters = Field(default_factory=TicketFilters)
    hotel: HotelFilters = Field(default_factory=HotelFilters)


def _merge(stored, patch):
    return {
        **stored,
        **{
            key: _merge(stored.get(key, {}), value)
            if isinstance(value, dict) and isinstance(stored.get(key, {}), dict)
            else value
            for key, value in patch.items()
        },
    }


def filter_patch(stored, patch: BookingFilters) -> dict:
    """Keep explicitly cleared fields, including null for an unlimited budget."""
    result = _merge(
        stored if isinstance(stored, dict) else {}, patch.model_dump(mode="json", exclude_unset=True, by_alias=True)
    )
    return BookingFilters.model_validate(result).model_dump(mode="json", exclude_unset=True, by_alias=True)


def estimated_ticket_budget(brief) -> int | None:
    text = str(brief.get("budget") or "")
    amount = re.search(r"\d+(?:[ \u00a0\u202f]\d{3})*(?:[,.]\d+)?", text)
    if not amount:
        return None
    number = float(re.sub(r"\s", "", amount.group()).replace(",", "."))
    if re.match(r"\s*(?:тыс|k\b)", text[amount.end() :], re.I):
        number *= 1000
    if not 0 < number <= 10_000_000:
        return None
    accommodation = str(brief.get("accommodation") or "")
    rate = 0.55 if re.search(r"есть жиль|не нуж|без отел", accommodation, re.I) else 0.35
    return max(1, round(number * rate))


def effective_filters(brief) -> BookingFilters:
    try:
        stored = BookingFilters.model_validate(brief.get("booking_filters") or {})
    except ValidationError:
        stored = BookingFilters()
    tickets = stored.tickets
    if "mode" not in tickets.model_fields_set:
        transport = str(brief.get("transport") or "")
        air = bool(re.search(r"самол|авиа|перел[её]т", transport, re.I))
        rail = bool(re.search(r"поезд|ж/?д|сапсан|ласточк", transport, re.I))
        tickets.mode = "avia" if air and not rail else "rail" if rail and not air else "both"
    if (
        "itinerary" not in tickets.model_fields_set
        and brief.get("end_date")
        and brief.get("end_date") != brief.get("start_date")
    ):
        tickets.itinerary = "roundtrip"
    if "flexible_dates" not in tickets.model_fields_set and re.search(
        r"фиксированн|даты не меня|без перенос|только эти даты",
        str(brief.get("notes") or ""),
        re.I,
    ):
        tickets.flexible_dates = False
    return stored


_PERIODS = {"night": (0, 360), "morning": (360, 720), "day": (720, 1080), "evening": (1080, 1440)}


def _time_matches(value, criteria, departure):
    if not criteria or criteria["period"] == "any":
        return True
    try:
        local = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    minutes = local.hour * 60 + local.minute
    if criteria["period"] == "exact":
        if criteria.get("from_minutes") is not None or criteria.get("to_minutes") is not None:
            start = criteria.get("from_minutes")
            end = criteria.get("to_minutes")
            return (start is None or minutes >= start) and (end is None or minutes <= end)
        return minutes >= criteria["minutes"] if departure else minutes <= criteria["minutes"]
    start, end = _PERIODS[criteria["period"]]
    return start <= minutes < end


def ticket_match(item, filters, window, *, budget=None):
    """Keep unknown mandatory ticket facts distinct from verified matches."""
    checks = (
        ("время отправления", _time_matches(item.get("departure_at"), window.get("departure"), True)),
        ("время прибытия", _time_matches(item.get("arrival_at"), window.get("arrival"), False)),
    )
    checks = list(checks)
    for field, label, maximum in (
        ("price_total", "цена", budget),
        ("transfers", "число пересадок", filters.get("max_transfers")),
        ("duration_min", "время в пути", filters.get("max_duration")),
    ):
        if maximum is not None:
            value = item.get(field) if field != "price_total" or item.get("currency", "RUB") == "RUB" else None
            checks.append((label, value <= maximum if isinstance(value, (int, float)) else None))
    for flag, label in (("bags", "багаж"), ("refundable", "возврат")):
        if item.get("mode") == "avia" and filters.get(flag):
            checks.append((label, item.get(flag)))
    if filters.get("station"):
        locations = " ".join(str(item.get(field) or "") for field in ("from", "to"))
        checks.append(
            (
                "аэропорт или вокзал",
                filters["station"].casefold() in locations.casefold() if locations.strip() else None,
            )
        )
    if item.get("mode") == "avia":
        if filters.get("airline"):
            carrier = str(item.get("carrier") or "")
            checks.append(("авиакомпания", filters["airline"].casefold() in carrier.casefold() if carrier else None))
    return None if any(ok is False for _, ok in checks) else [label for label, ok in checks if ok is None]


def hotel_match(item, filters):
    checks = []
    if filters.get("min_rating") is not None:
        rating = item.get("rating")
        checks.append(("оценка", float(rating) >= filters["min_rating"] if isinstance(rating, (int, float)) else None))
    if filters.get("budget") is not None:
        price, nights = item.get("price_total"), item.get("nights")
        if item.get("currency", "RUB") != "RUB":
            price = None
        maximum = filters["budget"]
        if filters["budget_unit"] == "night" and isinstance(nights, int) and nights > 0:
            maximum *= nights
        elif filters["budget_unit"] == "night":
            price = None
        checks.append(("бюджет", price <= maximum if isinstance(price, (int, float)) else None))
    for attr, label in (
        ("private_room", "отдельная комната"),
        ("private_bath", "свой санузел"),
        ("free_cancellation", "бесплатная отмена"),
        ("kitchen", "кухня"),
        ("air_conditioning", "кондиционер"),
        ("parking", "парковка"),
        ("pets", "размещение с питомцем"),
    ):
        if filters.get(attr):
            checks.append((label, item.get(attr)))
    meal = filters.get("breakfast")
    if meal in ("included", "excluded"):
        included = item.get("breakfast")
        checks.append(("питание", included == (meal == "included") if isinstance(included, bool) else None))
    if filters.get("bed"):
        beds = str(item.get("bed_summary") or "")
        checks.append(("тип кровати", filters["bed"].casefold() in beds.casefold() if beds else None))
    if filters.get("district"):
        district = str(item.get("district") or "").casefold()
        address = str(item.get("address") or "").casefold()
        wanted = filters["district"].casefold()
        checks.append(("район", True if wanted in address else wanted in district if district else None))
    if filters.get("landmark"):
        distance = item.get("distance_to_landmark_km")
        checks.append(
            (
                "расстояние до «" + filters["landmark"] + "»",
                distance <= filters["radius_km"] if isinstance(distance, (int, float)) else None,
            )
        )
    return None if any(ok is False for _, ok in checks) else [label for label, ok in checks if ok is None]


def qualified(items, match):
    exact, nearby = [], []
    for item in items:
        missing = match(item)
        if missing is None:
            continue
        if missing:
            nearby.append({**item, "unverified": missing})
        else:
            exact.append(item)
    return exact, sorted(nearby, key=lambda item: (len(item["unverified"]), item.get("price_total") or float("inf")))
