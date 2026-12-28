"""Курс: детерминированные проверки плана поездки — V10 must_include и V11 arrival_departure.

Чистые функции: без IO, БД и LLM. Принимают и ORM/pydantic-объекты, и словари ответа API.

- **V10 must_include** (`must_include`): каждый обязательный uid (`brief.place_ids`, серверные id
  каталога) есть в итоговом плане — по `TripItem.data.attraction_id` или `data.hybrid_uid`, — либо
  попал в явный отказ планировщика (`trip.meta.hybrid.warnings` / `unresolved` / `rejected` /
  `decisions` с uid или названием; глобальный отказ «уберите часть мест или добавьте дни»).
- **V11 arrival_departure** (`arrival_departure`): каждый пункт дня начинается и заканчивается
  (`start_time + data.duration_min`) внутри окна дня; окна — минуты от полуночи, как
  `app.hybrid.personal.trip_bounds`: `[(lo, hi), …]` из явных `bounds`, `tickets`
  (`outbound.time + buffer`, `return.time - buffer`, `offset` в днях) или `trip.meta.hybrid.tickets`.

Реестр проверок и их подписи — `app/eval/checks.py` (CHECKS, source="course"). Вызываются из
интеграционного прогона (`app/eval/integration.py`): `expect.must_include` / `expect.arrival_departure`
шага и флаги V10/V11 в `trip_planned.checks` для `expect_checks`.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from app.eval.validators import Check

UID_FIELDS = ("attraction_id", "hybrid_uid")
# глобальный отказ планировщика: «Не удалось вместить все места… Уберите часть мест или добавьте дни.»
_REFUSAL = re.compile(
    r"(уберите\s+часть\s+мест|убрать\s+часть\s+мест|добавьте\s+дни|добавить\s+дни|"
    r"не\s+удалось\s+вместить\s+все\s+места|не\s+хватает\s+времени\s+на\s+посещения)",
    re.I,
)
_REFUSAL_KEYS = ("warnings", "unresolved", "rejected", "decisions", "issues", "notices")


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Поле словаря или атрибут объекта (утиная типизация, как в validators)."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _seq(value: Any) -> list:
    if value is None or isinstance(value, (str, bytes, Mapping)):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def item_data(item: Any) -> Mapping[str, Any]:
    """`TripItem.data` (или `PlanItem._agent_data`); у словаря без data — плоские uid-поля."""
    if isinstance(item, Mapping):
        data = item.get("data")
        if isinstance(data, Mapping):
            return data
        return {key: item[key] for key in UID_FIELDS if key in item}
    data = _get(item, "data")
    if isinstance(data, Mapping):
        return data
    agent = getattr(item, "_agent_data", None)
    return agent if isinstance(agent, Mapping) else {}


def item_uids(items: Iterable[Any]) -> set[str]:
    """uid обязательных/выбранных мест, которые реально есть в пунктах плана."""
    out: set[str] = set()
    for item in _seq(items):
        data = item_data(item)
        for key in UID_FIELDS:
            value = data.get(key)
            if value is not None and str(value):
                out.add(str(value))
    return out


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for inner in value.values():
            yield from _strings(inner)
    elif isinstance(value, (list, tuple, set)):
        for inner in value:
            yield from _strings(inner)


def refusal_texts(meta: Any = None, stats: Any = None, extra: Iterable[Any] = ()) -> list[str]:
    """Строки явного отказа: warnings/unresolved/rejected/decisions/issues из meta.hybrid (и stats)."""
    texts: list[str] = []
    for container in (_mapping(meta).get("hybrid"), meta, stats):
        if isinstance(container, Mapping):
            for key in _REFUSAL_KEYS:
                texts.extend(_strings(container.get(key)))
    texts.extend(_strings(list(extra or ())))
    return texts


def is_explicit_refusal(text: Any) -> bool:
    """Глобальный отказ «уберите часть мест / добавьте дни» (текст LLMError/InvalidPlan)."""
    return bool(_REFUSAL.search(str(text or "")))


@dataclass(frozen=True, slots=True)
class MustIncludeResult:
    """Результат V10: required / included / excused / missing (uid)."""

    required: tuple[str, ...] = ()
    included: tuple[str, ...] = ()
    excused: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def check(self) -> Check:
        detail = f"required={len(self.required)} included={len(self.included)} excused={len(self.excused)}"
        if self.missing:
            detail += " missing=" + ",".join(self.missing[:20])
        return Check("V10", not self.missing, detail)

    @property
    def rate(self) -> float | None:
        """Доля обязательных мест, реально включённых в план (отказ не считается включением)."""
        if not self.required:
            return None
        return round(len(self.included) / len(self.required), 4)

    def as_dict(self) -> dict[str, Any]:
        return {"required": list(self.required), "included": list(self.included),
                "excused": list(self.excused), "missing": list(self.missing)}


def must_include(
    place_ids: Sequence[str] | Iterable[str],
    items: Iterable[Any],
    *,
    meta: Any = None,
    stats: Any = None,
    refusals: Iterable[Any] = (),
    titles: Mapping[str, str] | None = None,
) -> MustIncludeResult:
    """V10: каждый uid из place_ids включён в план или явно отклонён планировщиком."""
    required = tuple(dict.fromkeys(str(uid) for uid in _seq(place_ids) if str(uid)))
    present = item_uids(items)
    texts = [text.casefold() for text in refusal_texts(meta, stats, refusals)]
    global_refusal = any(is_explicit_refusal(text) for text in texts)
    by_title = {str(k): str(v).strip().casefold() for k, v in _mapping(titles).items() if str(v).strip()}
    included, excused, missing = [], [], []
    for uid in required:
        if uid in present:
            included.append(uid)
            continue
        title = by_title.get(uid, "")
        named = any(uid.casefold() in text or (title and title in text) for text in texts)
        if named or global_refusal:
            excused.append(uid)
        else:
            missing.append(uid)
    return MustIncludeResult(tuple(required), tuple(included), tuple(excused), tuple(missing))


def check_must_include(place_ids: Iterable[str], items: Iterable[Any], **context: Any) -> Check:
    """V10 как Check (для тестов и прямых вызовов)."""
    return must_include(place_ids, items, **context).check


# ---------- V11: окна дня ----------

@dataclass(frozen=True, slots=True)
class Violation:
    """Нарушение окна: день, пункт, время начала/конца и окно (минуты от полуночи)."""

    day: int
    item: str
    start: int | None
    end: int | None
    window: tuple[int, int] | None

    def as_dict(self) -> dict[str, Any]:
        return {"day": self.day, "item": self.item, "start": fmt_minutes(self.start), "end": fmt_minutes(self.end),
                "window": [fmt_minutes(self.window[0]), fmt_minutes(self.window[1])] if self.window else None}

    @property
    def text(self) -> str:
        window = f"{fmt_minutes(self.window[0])}–{fmt_minutes(self.window[1])}" if self.window else "нет окна"
        return f"день {self.day} «{self.item}» {fmt_minutes(self.start)}–{fmt_minutes(self.end)} вне окна {window}"


def fmt_minutes(value: int | None) -> str:
    """Минуты от полуночи → «HH:MM» (None → «—»). Значения вне суток печатаются как есть."""
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    value = abs(int(value))
    return f"{sign}{value // 60:02d}:{value % 60:02d}"


def to_minutes(value: Any) -> int | None:
    """Время пункта (datetime.time | «HH:MM[:SS]» | int-минуты) → минуты от полуночи."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        parts = value.strip().split(":")
        if len(parts) >= 2 and all(part.strip().isdigit() for part in parts[:2]):
            return int(parts[0]) * 60 + int(parts[1])
        return None
    clock_hour, clock_minute = getattr(value, "hour", None), getattr(value, "minute", None)
    return (clock_hour * 60 + clock_minute
            if isinstance(clock_hour, int) and isinstance(clock_minute, int) else None)


def item_duration(item: Any) -> int:
    """Длительность пункта из data.duration_min (нет/не число → 0; отрицательная → 0)."""
    data = item_data(item)
    value = data.get("duration_min")
    if value is None:
        value = _get(item, "duration_minutes")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _pair(value: Any) -> tuple[int, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 2 and all(
            type(v) is int and 0 <= v <= 1440 for v in value):
        return int(value[0]), int(value[1])
    return None


def windows_from_tickets(tickets: Mapping[str, Any], days: int) -> tuple[tuple[int, int], ...]:
    """Окна дней из нормализованных билетов — та же арифметика, что `personal.trip_bounds`.

    tickets = {"outbound": {time, buffer, offset?, mode?}, "return": {...}}; значения — минуты от
    полуночи, offset — сдвиг даты в днях. Возвращает дни от дня заезда: [(lo, hi), …] длины days.
    """
    start, finish = 0, days * 1440
    for side, leg in _mapping(tickets).items():
        leg = _mapping(leg)
        at, reserve = leg.get("time"), leg.get("buffer", 0)
        offset = leg.get("offset", 0) or 0
        if type(at) is not int or type(reserve) is not int or type(offset) is not int:
            raise ValueError("tickets: time/buffer/offset — целые минуты")
        if side == "outbound":
            start = offset * 1440 + at + reserve
        elif side == "return":
            finish = (days - 1) * 1440 + offset * 1440 + at - reserve

    def clamp(n: int) -> int:
        return max(0, min(1440, n))

    return tuple((clamp(start - j * 1440), clamp(finish - j * 1440)) for j in range(days))


def _moment(value: Any) -> datetime | None:
    if isinstance(value, str) and len(value) >= 16:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def windows_from_choice(choice: Any, start_date: Any, end_date: Any) -> tuple[tuple[int, int], ...] | None:
    """Окна из trip.meta.ticket_choice (если hybrid.tickets ещё нет): arrival_at/return departure_at."""
    choice = _mapping(choice)
    start_day = date.fromisoformat(start_date) if isinstance(start_date, str) else start_date
    end_day = date.fromisoformat(end_date) if isinstance(end_date, str) else end_date
    if not isinstance(start_day, date) or not isinstance(end_day, date):
        return None
    days = (end_day - start_day).days + 1
    if days < 1:
        return None
    tickets: dict[str, dict[str, int]] = {}
    for side in ("outbound", "return"):
        ticket = _mapping(choice.get(side))
        moment = _moment(ticket.get("arrival_at" if side == "outbound" else "departure_at"))
        if moment is None:
            continue
        mode = ticket.get("mode") or ticket.get("transport") or "other"
        if side == "outbound":
            buffer = 90 if mode == "avia" else 45
            offset = (moment.date() - start_day).days
        else:
            buffer = 180 if mode == "avia" else 45
            offset = (moment.date() - end_day).days
        tickets[side] = {"time": moment.hour * 60 + moment.minute, "buffer": buffer, "offset": offset}
    return windows_from_tickets(tickets, days) if tickets else None


def resolve_windows(spec: Any = None, meta: Any = None, *, days: int | None = None) -> tuple[
        tuple[tuple[int, int], ...] | None, str]:
    """Окна для V11: явные bounds → tickets → meta.hybrid.tickets → ticket_choice.

    spec — `expect.arrival_departure` (true | {bounds?: [[lo,hi],…], tickets?: {…}, days?: N}).
    Возвращает (окна | None, источник: bounds|tickets|hybrid.tickets|ticket_choice|нет).
    """
    spec = _mapping(spec) if isinstance(spec, Mapping) else {}
    meta = _mapping(meta)
    brief = _mapping(meta.get("brief"))
    hybrid = _mapping(meta.get("hybrid"))
    day_count = days or spec.get("days") or brief.get("days") or hybrid.get("days")
    day_count = day_count if type(day_count) is int and day_count > 0 else None

    def explicit_bounds(value: Any) -> tuple[tuple[int, int], ...] | None:
        pairs = [_pair(pair) for pair in _seq(value)]
        if not pairs or any(pair is None for pair in pairs):
            return None
        return tuple(pair for pair in pairs if pair is not None)

    for candidate, source in (
        (spec.get("bounds"), "bounds"),
        (meta.get("bounds"), "bounds"),
        (brief.get("bounds"), "bounds"),
        (hybrid.get("bounds"), "bounds"),
    ):
        bounds = explicit_bounds(candidate)
        if bounds:
            return bounds, source

    def from_tickets(candidate: Any, source: str) -> tuple[tuple[tuple[int, int], ...], str] | None:
        candidate = _mapping(candidate)
        if not candidate:
            return None
        count = day_count or (max(len(_seq(v)) for v in candidate.values()) if candidate else None)
        if not count:
            return None
        try:
            return windows_from_tickets(candidate, count), source
        except ValueError:
            return None

    for candidate, source in (
        (spec.get("tickets"), "tickets"),
        (meta.get("tickets"), "tickets"),
        (brief.get("tickets"), "tickets"),
        (hybrid.get("tickets"), "hybrid.tickets"),
    ):
        found = from_tickets(candidate, source)
        if found:
            return found

    choice = meta.get("ticket_choice") or hybrid.get("ticket_choice")
    if choice and day_count:
        start_date, end_date = meta.get("start_date"), meta.get("end_date")
        if start_date is None or end_date is None:
            start_date, end_date = brief.get("start_date"), brief.get("end_date")
        if start_date is not None and end_date is not None:
            try:
                bounds = windows_from_choice(choice, start_date, end_date)
            except (TypeError, ValueError):
                bounds = None
            if bounds:
                return bounds, "ticket_choice"
    return None, "нет"


@dataclass(frozen=True, slots=True)
class ArrivalDepartureResult:
    """Результат V11: окна дней и список нарушений."""

    bounds: tuple[tuple[int, int], ...] = ()
    violations: tuple[Violation, ...] = ()
    checked: int = 0

    @property
    def check(self) -> Check:
        if self.violations:
            return Check("V11", False, "; ".join(v.text for v in self.violations[:20]))
        return Check("V11", True, f"days={len(self.bounds)} items={self.checked}")

    def as_dict(self) -> dict[str, Any]:
        return {"bounds": [list(pair) for pair in self.bounds],
                "violations": [v.as_dict() for v in self.violations], "checked": self.checked}


def arrival_departure(items: Iterable[Any], *, bounds: Sequence[Sequence[int]], days: int | None = None
                      ) -> ArrivalDepartureResult:
    """V11: start_time каждого пункта и start+duration_min внутри окна его дня; дни без окна — нарушение."""
    windows = tuple(pair for pair in (_pair(list(bound)) for bound in _seq(bounds)) if pair is not None)
    entries = _seq(items)
    inferred = max((_day_of(item) for item in entries), default=0)
    day_count = days or max(len(windows), inferred)
    violations: list[Violation] = []
    for day in range(1, day_count + 1):
        if day > len(windows):
            violations.append(Violation(day, "—", None, None, None))
    for item in entries:
        day = _day_of(item)
        window = windows[day - 1] if 1 <= day <= len(windows) else None
        start = to_minutes(_get(item, "start_time"))
        end = start + item_duration(item) if start is not None else None
        title = str(_get(item, "title") or "?")
        if window is None or start is None or start < window[0] or end is None or end > window[1]:
            violations.append(Violation(day, title, start, end, window))
    violations.sort(key=lambda v: (v.day, v.start if v.start is not None else 1440, v.item))
    return ArrivalDepartureResult(bounds=windows, violations=tuple(violations), checked=len(entries))


def _day_of(item: Any) -> int:
    try:
        return int(_get(item, "day") or 0)
    except (TypeError, ValueError):
        return 0


def check_arrival_departure(items: Iterable[Any], *, bounds: Sequence[Sequence[int]] | None = None,
                            tickets: Mapping[str, Any] | None = None, meta: Any = None,
                            days: int | None = None, spec: Any = None) -> Check:
    """V11 как Check: окна из bounds/tickets/meta (приоритет — bounds, tickets, hybrid.tickets)."""
    if bounds is not None:
        windows: tuple[tuple[int, int], ...] | None = tuple(
            pair for pair in (_pair(list(bound)) for bound in _seq(bounds)) if pair is not None)
        if not windows:
            windows = None
    elif tickets:
        count = days or max((_day_of(item) for item in _seq(items)), default=0) or 1
        try:
            windows = windows_from_tickets(tickets, count)
        except ValueError:
            windows = None
    else:
        if spec is None:
            spec = True
        windows, _source = resolve_windows(spec, meta, days=days)
    if not windows:
        return Check("V11", False, "нет окна: bounds/tickets не заданы")
    return arrival_departure(items, bounds=windows, days=days).check


# ---------- проверка формы expect ----------

def validate_must_include(spec: Any) -> list[str]:
    """Ошибки схемы expect.must_include: {place_ids: [uid, …], titles?: {uid: название}}."""
    if not isinstance(spec, dict):
        return ["must_include: объект {place_ids: [uid, …]}"]
    errors = [f"must_include: неизвестное поле {key!r}" for key in sorted(set(spec) - {"place_ids", "titles"})]
    ids = spec.get("place_ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(uid, str) or not uid.strip() for uid in ids):
        errors.append("must_include.place_ids: непустой список uid (строк)")
    titles = spec.get("titles")
    if titles is not None and (not isinstance(titles, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in titles.items())):
        errors.append("must_include.titles: {uid: название}")
    return errors


def validate_arrival_departure(spec: Any) -> list[str]:
    """Ошибки схемы expect.arrival_departure: true | {} | {bounds?, tickets?, days?}."""
    if spec is True or spec == {}:
        return []
    if not isinstance(spec, dict):
        return ["arrival_departure: true или {bounds?: [[lo, hi], …], tickets?: {…}, days?: N}"]
    errors = [f"arrival_departure: неизвестное поле {key!r}"
              for key in sorted(set(spec) - {"bounds", "tickets", "days"})]
    if "bounds" in spec:
        bounds = spec["bounds"]
        if not isinstance(bounds, list) or not bounds or any(
                not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int for v in pair)
                or not 0 <= pair[0] <= pair[1] <= 1440 for pair in bounds):
            errors.append("arrival_departure.bounds: [[lo, hi], …] — минуты 0..1440, lo <= hi")
    if "tickets" in spec and not isinstance(spec["tickets"], dict):
        errors.append("arrival_departure.tickets: {outbound?: {time, buffer, offset?}, return?: {…}}")
    if "days" in spec and not (type(spec["days"]) is int and spec["days"] >= 1):
        errors.append("arrival_departure.days: целое >= 1")
    return errors
