"""Turn explicit chat requests into the same commands as the stop editor."""
import asyncio
import json
import re
from datetime import date
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from app.llm import complete_json
from app.multicity_geo import normalize
from app.routers.multicity import CityInput, StopInput, WorkspaceEdit, chain, save_workspace

_ACTION = re.compile(
    r"^(?:пожалуйста[, ]+)?(?:добавь|исключи|убери|удали|поменяй|перенеси|переставь|измени|поставь)\b", re.I
)
_STOPS = re.compile(r"город|стран|остановк|между|перед|после", re.I)
_TRIP = re.compile(r"маршрут|поездк|путешеств|посетить|хочу в|едем|поехать", re.I)
_QUESTION = re.compile(r"^(?:а\s+)?(?:как|что|где|когда|сколько|можно ли|стоит ли|почему|расскажи)\b", re.I)
_ARROW = re.compile(r"\s*(?:→|->|⇒)\s*")
_WORDS = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4,
          "пять": 5, "шесть": 6, "семь": 7}


class ProposedStop(BaseModel):
    city: str = Field(min_length=1, max_length=160)
    days: int = Field(default=2, ge=1, le=60)
    old_index: int | None = Field(default=None, ge=1, le=20)


class Proposal(BaseModel):
    action: Literal["none", "stops"]
    stops: list[ProposedStop] = Field(default_factory=list, max_length=20)
    ordered: bool = True
    start_date: date | None = None
    origin: str | None = Field(default=None, max_length=160)
    return_to_origin: bool = False


def _arrow_proposal(message):
    parts = _ARROW.split(message.strip())
    if not 2 <= len(parts) <= 20 or _QUESTION.match(parts[0]):
        return None
    first = re.sub(r"^.*?(?:путешествие|поездку|маршрут)(?:\s+по|\s+в)?\s*[:—]?\s+", "", parts[0], flags=re.I)
    parts[0] = re.sub(r"^(?:хочу|едем)\s+(?:в\s+)?", "", first, flags=re.I)
    total = re.search(r"\s+на\s+(\d+)\s+(?:день|дня|дней)\s*[.!]?$", parts[-1], re.I)
    days = max(len(parts), min(60, int(total[1]))) if total else 2 * len(parts)
    if total:
        parts[-1] = parts[-1][:total.start()]
    if not all(re.fullmatch(r"[\w ,.'()\-]{2,100}", p.strip()) for p in parts):
        return None
    base, extra = divmod(days, len(parts))
    return Proposal(action="stops", stops=[
        ProposedStop(city=p.strip(" ."), days=base + (i < extra)) for i, p in enumerate(parts)
    ])


def _explicit_add(message, current):
    m = re.fullmatch(r"(?:пожалуйста[, ]+)?добавь\s+(?:(?:город|страну)\s+)?(.+?)"
                     r"(?:\s+на\s+(\d+|один|одну|два|две|три|четыре|пять|шесть|семь)"
                     r"\s+(день|дня|дней|ночь|ночи|ночей))?[.!]?",
                     message.strip(), re.I)
    if not m or not current or re.search(r"\b(?:между|после|перед|вместо|и)\b", m[1], re.I):
        return None
    if not _STOPS.search(message) and not re.fullmatch(r"[А-ЯЁA-Z][\w\-]+(?:[ ,]+[А-ЯЁA-Z][\w\-]+)*", m[1]):
        return None
    value = m[2] or "2"
    days = (int(value) if value.isdigit() else _WORDS[value.casefold()]) + bool(m[3] and m[3].startswith("ноч"))
    if not 1 <= days <= 60:
        return None
    return Proposal(action="stops", stops=[
        *[ProposedStop(city=x["city"], days=x["days"], old_index=i) for i, x in enumerate(current, 1)],
        ProposedStop(city=m[1], days=days)
    ])


def _as_input(proposal, current):
    output = []
    for stop in proposal.stops:
        if stop.old_index:
            index = stop.old_index - 1
            if not 0 <= index < len(current):
                return []
            row = current[index]
            output.append(StopInput(id=row.get("id"), city=CityInput(query=row["city"], key=row.get("key")),
                                    days=stop.days))
        else:
            output.append(StopInput(city=CityInput(query=stop.city), days=stop.days))
    return output


async def chat_multicity(session, user, trip, message, brief=None):
    """Return a structured change/reply, or None for an unrelated message."""
    active = bool(trip.route_revision)
    ordered = _arrow_proposal(message)
    text = message.strip()
    command = _ACTION.match(text)
    explicit = command and (active or _STOPS.search(text))
    unordered = not _QUESTION.match(text) and _TRIP.search(text) and re.search(
        r"[А-ЯЁA-Z][а-яёa-z][\w-]+(?:\s*,\s*|\s+и\s+)[А-ЯЁA-Z][а-яёa-z][\w-]+", text)
    if not ordered and not explicit and not unordered:
        return None
    old_stops, _ = await chain(session, trip.id) if active else ([], [])
    current = [{"id": s.id, "city": s.city["query"], "key": s.city["key"], "days": s.days} for s in old_stops]
    if not current and explicit and trip.destination:
        days = (trip.meta or {}).get("brief", {}).get("days") or (
            (trip.end_date - trip.start_date).days + 1 if trip.end_date and trip.start_date else 2)
        current = [{"id": None, "city": trip.destination, "days": min(60, max(1, int(days)))}]
    if ordered and active:
        # Keep the identities of existing visits when the user explicitly
        # restates the chain. Purchased connections remain attached to them.
        seen = set()
        for stop in ordered.stops:
            name = normalize(stop.city.split(",")[0])
            match = next((i for i, row in enumerate(current, 1) if i not in seen
                          and normalize(row["city"].split(",")[0]) == name), None)
            if match:
                stop.old_index = match
                seen.add(match)
    proposal = ordered or _explicit_add(text, current)
    if not proposal:
        request = {"current": [{"index": i, "city": row["city"], "days": row["days"]}
                               for i, row in enumerate(current, 1)],
                   "request": text}
        try:
            raw = await asyncio.wait_for(complete_json([
                {"role": "system", "content": (
                    'Преобразуй явный запрос о нескольких городах в JSON {action:"none"|"stops",'
                    'stops:[{city:город в именительном падеже со страной при необходимости,days:число дней,'
                    'old_index:номер существующей остановки или null}],ordered:boolean,start_date:YYYY-MM-DD|null,'
                    'origin:город отправления или null,return_to_origin:boolean}. '
                    'Верни весь новый список остановок. При изменении сохраняй индексы и длительность '
                    'существующих остановок, кроме явно меняемых. Используй ordered=false только для '
                    'списка городов без явного порядка. Для последней остановки прибавь один день к указанным ночам. '
                    'У промежуточной остановки число дней соответствует числу ночей. '
                    'Если неизвестно, сколько дней в новом городе, используй 2. '
                    'Для обычного вопроса, запроса про место в одном городе и переноса достопримечательности '
                    'action=none. '
                    'Для добавления страны верни её название как запрос остановки, без выбора выдуманного города. '
                    'Извлекай только явно заданные даты и отправление.')},
                {"role": "user", "content": json.dumps(request, ensure_ascii=False)},
            ], max_tokens=650, reasoning_effort="none", retries=0, label="multicity_intent"), 6)
            proposal = Proposal.model_validate(raw)
        except (ValidationError, ValueError, TimeoutError, RuntimeError):
            return ("Укажите города по порядку, например «Вена → Прага → Берлин»,"
                    " или откройте редактор остановок.", [], trip, False)
    stop_inputs = _as_input(proposal, current)
    if proposal.action != "stops" or not stop_inputs or not (active or len(stop_inputs) > 1):
        return None
    meta = (trip.meta or {}).get("multicity") or {}
    origin = proposal.origin or (meta.get("origin") or {}).get("query")
    origin_key = None if proposal.origin else (meta.get("origin") or {}).get("key")
    if not origin and trip.destination and not active:
        origin = ((trip.meta or {}).get("brief") or {}).get("origin")
    date_value = (brief or {}).get("start_date")
    try:
        start = proposal.start_date or (date.fromisoformat(str(date_value)[:10]) if date_value else trip.start_date)
        body = WorkspaceEdit(revision=trip.route_revision, stops=stop_inputs, start_date=start,
                             origin=CityInput(query=origin, key=origin_key) if origin else None,
                             travelers=meta.get("travelers") or (brief or {}).get("travelers") or 1,
                             return_to_origin=proposal.return_to_origin or meta.get("return_to_origin", False),
                             suggest_order=not proposal.ordered, interests=(brief or {}).get("interests"))
        trip = await save_workspace(session, user, trip, body, persist=False)
    except ValidationError:
        return ("Проверьте даты, количество дней и названия городов.", [], trip, False)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": exc.detail}
        choices = [f'Добавь город {c["name"]}, {c["country"]}' for c in detail.get("choices", [])[:4]]
        conflicts = " ".join(c["message"] for c in detail.get("conflicts", []))
        return (" ".join(p for p in (detail.get("message"), conflicts) if p), choices, trip, False)
    if body.suggest_order:
        return (f"Предлагаю порядок: {trip.title}. Его можно изменить в редакторе остановок.", [], trip, True)
    return (f"Маршрут обновлён: {trip.title}. Переезды и предложения появятся в разделе «Брони».", [], trip, True)
