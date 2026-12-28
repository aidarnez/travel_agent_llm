"""Фоновый поиск билетов и отелей сразу после анкеты «Новая поездка».

Из анкеты уже известны город, даты, откуда едем и сколько людей. Пока агент обсуждает
с человеком идеи, мы в фоне ищем билеты туда и обратно и отели. Когда агент дойдёт до
поиска и вызовет инструмент с теми же параметрами, результат берётся из кэша мгновенно.

Кэш в памяти процесса (uvicorn запущен одним процессом), живёт CACHE_TTL. Если параметры
агента отличаются (другая дата, фильтр по цене, только прямые) — обычный поиск в Туту.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date, timedelta

from app.config import get_settings
from app.tutu import search_hotels, search_tickets

logger = logging.getLogger(__name__)

ERROR_TTL = 60
CACHE_TTL = 30 * 60  # цены за полчаса почти не меняются, а человек успевает обсудить идеи
_cache: dict[str, tuple[float, asyncio.Task]] = {}

_SEARCHERS: dict[str, Callable[[dict], Awaitable[dict]]] = {"tickets": search_tickets, "hotels": search_hotels}

# Значения по умолчанию, как их подставляет tutu.py, — чтобы «не указано» и «указано по умолчанию» совпадали
_DEFAULTS = {
    "tickets": {"mode": "both", "passengers": 1, "sort": "price"},
    "hotels": {"adults": 2},
}


def _key(kind: str, args: dict) -> str:
    norm = {**_DEFAULTS.get(kind, {}), **{k: v for k, v in args.items() if v not in (None, "", [], False)}}
    for k in ("origin", "destination", "city", "mode", "sort"):
        if isinstance(norm.get(k), str):
            norm[k] = norm[k].strip().lower().replace("ё", "е")
    for k in ("passengers", "adults"):
        if k in norm:
            try:
                norm[k] = int(norm[k])
            except (TypeError, ValueError):
                pass
    return kind + ":" + json.dumps(norm, ensure_ascii=False, sort_keys=True)


def _alive(task: asyncio.Task) -> bool:
    return not (task.done() and (task.cancelled() or task.exception()))


def _cleanup() -> None:
    now = time.monotonic()
    for k in [
        k for k, (ts, task) in _cache.items() if task.done() and now - ts > (CACHE_TTL if _alive(task) else ERROR_TTL)
    ]:
        _cache.pop(k, None)


def _start(kind: str, args: dict, *, retry: bool = False) -> asyncio.Task:
    _cleanup()
    key = _key(kind, args)
    hit = _cache.get(key)
    if hit and (not retry or not hit[1].done()):
        return hit[1]
    task = asyncio.create_task(_SEARCHERS[kind](dict(args)))
    _cache[key] = (time.monotonic(), task)

    def _done(t: asyncio.Task) -> None:
        if _cache.get(key, (0, None))[1] is t:
            _cache[key] = (time.monotonic(), t)
        if t.cancelled() or t.exception():
            if not t.cancelled():
                logger.warning("prefetch %s failed: %s", kind, t.exception())

    task.add_done_callback(_done)
    return task


def schedule(kind: str, args: dict | None) -> None:
    """Запустить поиск в фоне и не ждать его."""
    if args and get_settings().tutu_enabled:
        logger.info("prefetch start %s %s", kind, json.dumps(args, ensure_ascii=False))
        _start(kind, args)


# Фильтры билетов, которые можно применить к уже найденному списку, не спрашивая Туту заново
_TICKET_FILTERS = ("direct_only", "price_max", "sort")


def _filter_tickets(found: dict, args: dict) -> dict:
    items = list(found.get("items") or [])
    if args.get("direct_only"):
        items = [t for t in items if not t.get("transfers")]
    if args.get("price_max"):
        items = [t for t in items if t.get("price_total") and t["price_total"] <= float(args["price_max"])]
    sort = args.get("sort") or "price"
    key = {
        "price": lambda t: t.get("price_total") or 1e12,
        "duration": lambda t: t.get("duration_min") or 1e9,
        "departure": lambda t: str(t.get("departure_at") or ""),
    }.get(sort)
    if key:
        items.sort(key=key)
    return {**found, "items": items}


async def search(kind: str, args: dict) -> dict:
    """Поиск для инструмента агента: если такой же поиск уже идёт или был недавно — берём его результат.

    Если агент добавил к билетам фильтры (только прямые, лимит цены, сортировка), берём тот же поиск
    без фильтров из кэша и фильтруем сами. В Туту идём, только если после фильтра ничего не осталось.
    """
    _cleanup()
    hit = _cache.get(_key(kind, args))
    if hit and _alive(hit[1]):
        logger.info("prefetch %s hit", kind)
        return await asyncio.shield(hit[1])
    if kind == "tickets" and any(args.get(k) for k in _TICKET_FILTERS):
        base = _cache.get(_key(kind, {k: v for k, v in args.items() if k not in _TICKET_FILTERS}))
        if base and _alive(base[1]):
            try:
                filtered = _filter_tickets(await asyncio.shield(base[1]), args)
                if filtered["items"]:
                    logger.info("prefetch %s hit (filtered locally)", kind)
                    return filtered
            except Exception:
                pass
    if _cache:
        logger.info("prefetch %s miss %s", kind, json.dumps(args, ensure_ascii=False))
    return await asyncio.shield(_start(kind, args, retry=bool(hit and not _alive(hit[1]))))


# --- Параметры поиска из брифа поездки (как их заполнила анкета) ---

_AVIA = re.compile(r"самол|авиа|перел[её]т", re.IGNORECASE)
_RAIL = re.compile(r"поезд|ж/?д|жд\b|сапсан|ласточк", re.IGNORECASE)
_NO_HOTEL = re.compile(r"есть жиль|не нуж|без отел", re.IGNORECASE)
_OWN = re.compile(r"сво\w* ходом|на машин|на авто", re.IGNORECASE)


def _iso(value) -> str | None:
    s = str(value or "")[:10]
    try:
        parsed = date.fromisoformat(s)
        return s if parsed >= date.today() else None
    except ValueError:
        return None


def _people(brief: dict) -> int:
    m = re.search(r"\d+", str(brief.get("travelers") or ""))
    return max(1, int(m.group())) if m else 1


def booking_dates(brief: dict, today: date | None = None) -> tuple[dict, bool]:
    """Illustrative prices require an explicit weekend preview. Never date a draft implicitly."""
    if brief.get("start_date") or brief.get("end_date") or brief.get("preview_weekend") is not True:
        return brief, False
    today = today or date.today()
    start = today + timedelta(days=(5 - today.weekday()) % 7)
    try:
        days = max(1, min(60, int(brief.get("days") or 2)))
    except (TypeError, ValueError):
        days = 2
    return {**brief, "start_date": start.isoformat(), "end_date": (start + timedelta(days=days - 1)).isoformat()}, True


def ticket_args(brief: dict, direction: str) -> dict | None:
    """Аргументы search_tickets по брифу или None, если чего-то не хватает или билеты не нужны."""
    brief, _ = booking_dates(brief)
    origin, dest = str(brief.get("origin") or "").strip(), str(brief.get("destination") or "").strip()
    date = _iso(brief.get("start_date") if direction == "outbound" else brief.get("end_date"))
    transport = str(brief.get("transport") or "")
    if (
        not (origin and dest and date)
        or origin.casefold().replace("ё", "е") == dest.casefold().replace("ё", "е")
        or _OWN.search(transport)
        or _people(brief) > 6
    ):
        return None
    avia, rail = bool(_AVIA.search(transport)), bool(_RAIL.search(transport))
    return {
        "direction": direction,
        "mode": "avia" if avia and not rail else "rail" if rail and not avia else "both",
        "origin": origin if direction == "outbound" else dest,
        "destination": dest if direction == "outbound" else origin,
        "date": date,
        "passengers": _people(brief),
    }


def hotel_args(brief: dict) -> dict | None:
    """Аргументы search_hotels по брифу или None, если отель не нужен или не хватает дат."""
    brief, _ = booking_dates(brief)
    if _NO_HOTEL.search(str(brief.get("accommodation") or "")):
        return None
    from app.stay import dates

    city = str(brief.get("destination") or "").strip()
    ci, co = map(_iso, dates(brief))
    if not (city and ci and co) or co <= ci or _people(brief) > 6:
        return None
    return {"city": city, "check_in": ci, "check_out": co, "adults": _people(brief)}


def after_form(brief: dict) -> None:
    """Анкета заполнена — в фоне ищем билеты туда, обратно и отели."""
    try:
        brief, _ = booking_dates(brief)
        schedule("tickets", ticket_args(brief, "outbound"))
        schedule("tickets", ticket_args(brief, "return"))
        schedule("hotels", hotel_args(brief))
    except Exception as exc:  # фоновая подготовка не должна ломать ответ
        logger.warning("prefetch after form failed: %s", exc)


def poll(kind: str, args: dict, *, retry: bool = False) -> tuple[str, dict | None]:
    """Start/reuse a shared task, without awaiting the provider in an HTTP request."""
    if not get_settings().tutu_enabled:
        return "disabled", None
    task = _start(kind, args, retry=retry)
    if not task.done():
        return "loading", None
    if not _alive(task):
        return "error", None
    return "ready", task.result()
