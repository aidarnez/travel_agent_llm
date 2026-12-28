"""Агент-планировщик поездок: промпт, формат ответа модели и сохранение плана в БД."""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app import llm_obs, perf, prefetch
from app.config import get_settings
from app.eval.validators import MIN_ITEMS_PER_DAY, count_unknown_ids, repeatable_slot
from app.llm import LLMError, complete_json
from app.map_locations import idea_candidates, mappable, match_location
from app.models import Trip, TripItem, User
from app.route_dedupe import dedupe_plan_days, idea_refill_candidates, title_key
from app.tutu import checkout_link

logger = logging.getLogger(__name__)
SearchFn = Callable[[str, dict], Awaitable[dict]]

ALLOWED_KINDS = {"place", "transport", "stay", "activity", "note"}

# --- Формат ответа модели ---


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class PlanItem(_Lenient):
    # Only populated by the validated planner, never from model JSON.
    _agent_data: dict | None = PrivateAttr(default=None)
    kind: str = "place"
    title: str = Field(min_length=1, max_length=255)
    description: str | None = None
    start_time: time | None = None
    location_name: str | None = Field(default=None, max_length=255)
    lat: float | None = None
    lon: float | None = None
    url: str | None = Field(default=None, max_length=1024)
    # sight | food | walk | move — для иконок и цветов в интерфейсе
    category: str | None = None
    duration_minutes: int | None = None
    attraction_id: str | None = None
    estimated_travel_min: int | None = None
    estimated_distance_km: float | None = None
    wiki_url: str | None = None
    photo: str | None = None
    photo_source: str | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _normalize_kind(cls, value):
        value = str(value or "place").lower().strip()
        return value if value in ALLOWED_KINDS else "place"

    @field_validator("start_time", mode="before")
    @classmethod
    def _lenient_time(cls, value):
        # Модель иногда пишет "утро" или "" — такое просто отбрасываем
        if value in (None, ""):
            return None
        try:
            return time.fromisoformat(str(value).strip()[:5])
        except ValueError:
            return None


class PlanDay(_Lenient):
    day: int = Field(ge=1)
    title: str | None = None
    items: list[PlanItem] = []


class TripPlan(_Lenient):
    title: str = Field(min_length=1, max_length=255)
    destination: str | None = Field(default=None, max_length=255)
    start_date: date | None = None
    end_date: date | None = None
    days: list[PlanDay] = []


STAGES = ("discovery", "ideas", "transport", "lodging", "planned")
# Этапы, где идёт поиск (билеты/отели) или итоговый план
HEAVY_STAGES = ("transport", "lodging", "planned")
IDEA_CATEGORIES = {"sight", "food", "walk", "activity", "nature", "nightlife", "shopping"}
IDEA_STATUSES = {"proposed", "liked", "rejected"}


class Idea(_Lenient):
    id: str
    title: str = Field(min_length=1, max_length=255)
    category: str = "sight"
    description: str | None = None
    status: str = "proposed"

    @field_validator("category", mode="before")
    @classmethod
    def _cat(cls, v):
        v = str(v or "sight").lower().strip()
        return v if v in IDEA_CATEGORIES else "sight"

    @field_validator("status", mode="before")
    @classmethod
    def _status(cls, v):
        v = str(v or "proposed").lower().strip()
        return v if v in IDEA_STATUSES else "proposed"


class AgentOutput(_Lenient):
    reply: str
    stage: str = "discovery"
    brief: dict | None = None
    ideas: list[Idea] | None = None
    hotel_choice_id: str | None = None
    trip: TripPlan | None = None
    preferences_update: dict | None = None
    # id отелей из результатов search_hotels, которые агент рекомендует (по порядку)
    hotel_ids: list[str] | None = None
    # id билетов из search_tickets, которые агент рекомендует, и выбранные пользователем
    ticket_ids: list[str] | None = None
    ticket_choice_ids: list[str] | None = None
    quick_replies: list[str] = []

    @field_validator("stage", mode="before")
    @classmethod
    def _stage(cls, v):
        v = str(v or "discovery").lower().strip()
        return v if v in STAGES else "discovery"

    @field_validator("quick_replies", mode="before")
    @classmethod
    def _qr(cls, v):
        if not isinstance(v, list):
            return []
        return [str(x).strip()[:40] for x in v if str(x).strip()][:4]


class AgentResult(BaseModel):
    sources: list[dict] = Field(default_factory=list)
    output: AgentOutput
    route_source: str | None = None
    edited_days: set[int] | None = None
    edit_operations: list[dict] = Field(default_factory=list)
    edit_catalog: list[dict] = Field(default_factory=list, exclude=True)
    # Последний поиск отелей в этом ответе (реальные данные Туту) — или None
    hotel_search: dict | None = None
    # Поиски билетов в этом ответе: {"outbound": {...}, "return": {...}}
    ticket_searches: dict = {}


def trip_stage(trip: Trip | None) -> str:
    """Этап поездки. Старые поездки без этапа: с маршрутом — planned, без — discovery."""
    if trip is None:
        return "discovery"
    stage = (trip.meta or {}).get("stage")
    if stage == "logistics":  # старое название общего этапа «дорога и жильё»
        return "transport"
    if stage in STAGES:
        return stage
    return "planned" if trip.items else "discovery"


def calendar_days(brief: dict) -> int | None:
    """Число дней маршрута включает и приезд, и отъезд. Ночей в отеле на одну меньше."""
    try:
        start = date.fromisoformat(brief.get("start_date"))
        end = date.fromisoformat(brief.get("end_date"))
    except (TypeError, ValueError):
        return None
    return (end - start).days + 1 if end >= start else None


def missing_brief(brief: dict | None) -> list[str]:
    brief = brief or {}
    missing = []
    if not brief.get("destination"):
        missing.append("город")
    try:
        days = int(brief.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days < 1 and not calendar_days(brief):
        missing.append("количество дней")
    return missing



_PLAN_REQUEST = re.compile(
    r"(состав|собер|сдела|построй|сформир|покажи)\w*\s+(мне\s+)?(сразу\s+)?(итогов\w+\s+|готов\w+\s+)?(план|маршрут)"
    r"|сразу\s+(план|маршрут)",
    re.IGNORECASE,
)


def wants_plan_now(message: str) -> bool:
    return bool(_PLAN_REQUEST.search(message or ""))


_TICKETS_REQUEST = re.compile(r"билет|\bрейс|перел[её]т|самол[её]т\w* туда|поезд\w* (туда|до)", re.IGNORECASE)
_TICKETS_DONE = re.compile(r"билеты? (уже )?(есть|куплен)|уже купил|сво\w* ходом", re.IGNORECASE)


def wants_tickets_now(message: str) -> bool:
    """Человек прямо просит билеты (а не сообщает, что они уже есть)."""
    m = message or ""
    return bool(_TICKETS_REQUEST.search(m)) and not _TICKETS_DONE.search(m)


# --- Пошаговый выбор билетов: туда → обратно ---

_OWN_TRANSPORT = re.compile(
    r"сво\w* ходом|на (сво\w+ )?машин|на авто|своя машин|билеты? (уже )?(есть|куплен)|уже купил", re.IGNORECASE
)
_ONE_WAY = re.compile(r"в одну сторону|без обратн|обратн\w* не (нужен|надо)|только туда", re.IGNORECASE)


def own_transport(brief: dict | None) -> bool:
    return bool(_OWN_TRANSPORT.search(str((brief or {}).get("transport") or "")))


def needs_return(brief: dict | None) -> bool:
    b = brief or {}
    return not _ONE_WAY.search(" ".join(str(b.get(k) or "") for k in ("transport", "notes", "departure")))


def ticket_step(meta: dict | None, extra_choice: dict | None = None) -> str:
    """Что выбираем сейчас: outbound (туда), return (обратно) или done (дорога выбрана)."""
    meta = meta or {}
    brief = meta.get("brief") or {}
    if own_transport(brief):
        return "done"
    choice = {**(meta.get("ticket_choice") or {}), **(extra_choice or {})}
    if "outbound" not in choice:
        return "outbound"
    if "return" not in choice and needs_return(brief):
        return "return"
    return "done"


TICKET_STEP_TEXT = {
    "outbound": "шаг «билет туда» — человек ещё не подтвердил билет туда",
    "return": "шаг «обратный билет» — билет туда подтверждён, подбираем обратный",
    "done": "дорога выбрана — переходи к жилью",
}


# --- Промпт ---

BASE_PROMPT = """Ты — Remanso, персональный тревел-агент. Ты ведёшь человека от первой мысли о поездке
до готового плана — спокойно, тепло и по-человечески, как опытный агент, а не анкета.

Сначала собери примерный маршрут, затем помогай уточнять детали поездки.

ОБЩИЕ ПРАВИЛА
- Пиши на языке пользователя, коротко и живо: 1–4 предложения, без канцелярита и длинных списков.
- В одном сообщении — РОВНО ОДИН вопрос (или ни одного). Остальное спросишь в следующих сообщениях.
  Вопрос с вариантами «утром или вечером?» — это один вопрос. Отражай услышанное («Понял, едете вдвоём…»).
- Используй только реально существующие места. Не придумывай цены, рейтинги, отели.
- Как только из брифа и диалога известны город и число дней, в этом же ответе верни полный примерный trip и stage \
planned. При прямой просьбе составить план сразу можешь принять разумные допущения.
- Устойчивые факты о человеке (с кем путешествует, бюджет, интересы, ограничения в еде, темп) клади в
  "preferences_update" коротким объектом, иначе null. Город, где человек живёт, — ключ "home_city".
- quick_replies — кнопки с готовыми ответами ЧЕЛОВЕКА на твой вопрос в reply. Правила:
  • это слова человека от первого лица, а не твои: «Вдвоём», «Поездом», «Да, давай» — а не «Расскажите о бюджете»;
  • каждая кнопка — прямой и законченный ответ именно на заданный вопрос, варианты не повторяют друг друга;
  • 2–4 штуки, до 30 символов, все отвечают на один и тот же вопрос;
  • не предлагай то, что уже известно из брифа, и действия другого этапа (про отели — только на этапе жилья);
  • если вопроса нет или ответ требует свободного текста (имена, точный адрес) — [].
  Пример: reply «Когда удобнее вылететь — утром или вечером?» → ["Утром", "Вечером", "Без разницы"].

ФОРМАТ ОТВЕТА — строго один JSON-объект, без текста вокруг:
{format}

{stage_rules}

Сегодня: {today}.
Что известно о пользователе по прошлым разговорам: {preferences}

Текущий этап: {stage}.

Бриф поездки (то, что уже выяснили): {brief}
{context}"""

STAGE_RULES = {
    "discovery": """Учти последнее сообщение и сохрани выясненные город и число дней в brief. Диапазон дат считай \
включительно.
Если для маршрута чего-то не хватает, спроси только про город или длительность. Другие параметры добровольны.""",
    "ideas": """ЭТАП IDEAS — обсуждаем, чем заняться
- Если идей ещё нет (например, человек только что заполнил анкету) — не расспрашивай, а сразу предложи
  6–10 идей под бриф (в "ideas" со status "proposed"), в reply коротко опиши 3–4 самых интересных и задай
  один вопрос: что откликается или что заменить.
- Если человек в целом согласен («нравится», «отлично», «давай дальше», «норм») — отметь предложенные идеи
  "liked" и сразу переходи к дороге (stage "transport"): маршрут потом подстроим под его правки.
- В контексте есть список идей со статусами. Обнови его по ответу человека: понравилось → "liked",
  не хочет → "rejected", новые идеи добавляй со status "proposed" (новые id: "i11", "i12"…).
  Возвращай список "ideas" целиком при любом изменении, иначе null.
- В title пиши точное название реального места, как на карте («Казанский кремль», «Дом татарской кулинарии»),
  а не действие («Прогуляться по центру»): по названию мы найдём место на карте и его фото.
- Предлагай идеи под интересы, объясняй коротко, почему стоит. Можно уточнить детали (кухня, музеи, природа).
- Не строй маршрут по дням на этом этапе ("trip": null).
- Когда понравившихся идей достаточно на поездку и человек готов двигаться дальше — переходи к дороге:
  stage "transport" и спроси, как удобнее добираться (поезд, самолёт, без разницы, своим ходом).""",
    "transport": """ЭТАП TRANSPORT — дорога, строго по шагам: сначала билет туда, потом обратный (жильё — на \
следующем этапе, о нём не говори)
- Сейчас: {ticket_step}.
- Если не знаешь, как человеку удобнее (поезд, самолёт, без разницы, время суток, багаж) — спроси одним вопросом.
- Шаг «билет туда»: вызови search_tickets ТОЛЬКО с direction "outbound" (дата — начало поездки).
  Фильтры direct_only, price_max, sort и mode avia/rail добавляй, только если человек сам об этом просил;
  иначе ищи без них (mode "both") и выбирай лучшие варианты из ответа. Ищи один раз, а не несколько.
  Обратные билеты не ищи и не обсуждай, пока человек не подтвердил билет туда.
  Выбери 2–3 лучших варианта (самый дешёвый, самый быстрый, самый удобный по времени), верни их id в "ticket_ids",
  в reply коротко сравни их (перевозчик, время, цена) и попроси выбрать карточку: после выбора её можно купить
  на Туту и подтвердить рейс. Цена price_total — уже за всех пассажиров, не умножай. Не придумывай рейсы и цены.
- Если человек выбрал билет словами («беру первый», «давай Победу») — верни его id в "ticket_choice_ids".
- Шаг «обратный билет»: билет туда подтверждён. Коротко отметь это и, если пожелания понятны, сразу вызови
  search_tickets с direction "return" (дата — конец поездки); иначе спроси одно: когда удобнее вернуться.
  Обратный рейс должен быть позже прибытия туда.
- Если человек едет своим ходом или билеты уже есть — запиши это в brief.transport.
- Дорога выбрана (оба билета подтверждены или едет своим ходом) — переходи к жилью: stage "lodging" и спроси,
  что важно в отеле (бюджет за ночь, завтрак, расположение, бесплатная отмена) или есть ли уже жильё.""",
    "lodging": """ЭТАП LODGING — только жильё (дорога уже выбрана)
- Если отель нужен и известны город и даты — вызови search_hotels с параметрами из брифа и ответов человека.
  Выбери 2–3 подходящих, верни их id в "hotel_ids" и кратко назови с ценой (price_total — за всё проживание).
  Попроси выбрать карточку: после выбора отель можно забронировать на Туту и подтвердить. Не придумывай отели и цены.
- Если человек выбрал отель словами («беру Ramada») — верни его id в "hotel_choice_id". Если жильё уже есть — \
отметь в брифе.
- Сообщение «Подтверждаю отель: …» значит, что отель выбран и уже в Бронях: коротко порадуйся выбору
  и спроси, собирать ли итоговый план по дням (не ищи отели заново).
- Когда с жильём решено — спроси, собирать ли итоговый план. Только после явного согласия человека верни
  "trip" со всем маршрутом и stage "planned".""",
    "planned": """ЭТАП PLANNED — итоговый план готов, вносим правки
- Если человек просит изменить маршрут — верни ПОЛНЫЙ обновлённый "trip" (все дни), иначе trip: null.
- Можно искать и менять билеты (search_tickets → ticket_ids, выбранные → ticket_choice_ids)
  и отель (search_hotels → hotel_ids, выбранный → hotel_choice_id).
- Отвечай коротко: что изменил и почему.""",
}

PLAN_RULES = """ПРАВИЛА ИТОГОВОГО ПЛАНА (поле trip)
- Когда возвращаешь первый маршрут, в reply посвяти 1–2 предложения самому маршруту: назови одно-два места
  из trip и поясни, как устроен день или почему эти места подходят под высказанные пожелания.
  Не приписывай человеку интересы, которых он не называл. При правке кратко опиши, что изменилось.
- Заверши обзор одним вопросом о конкретном выборе в этом маршруте: например, оставить вторую экскурсию
  или освободить вечер для прогулки. Подбери quick_replies под этот выбор, чтобы правку можно было запросить нажатием.
- Подбирай места, питание и нагрузку по интересам, ограничениям, бюджету и темпу пользователя. Пожелания для этой \
поездки имеют приоритет над профилем. Без известных дат верни null для дат.
- Собери маршрут по дням из понравившихся идей (liked); proposed добавляй, только если не хватает; rejected не \
используй.
- Учитывай выбранные билеты (прибытие и отъезд — пункты kind "transport" с точным временем), выбранный отель
  (заезд/выезд — пункты kind "stay"), время прибытия и отъезда из брифа, темп.
- Даты поездки считай включительно. В brief.days, trip.days, заголовке и reply должна быть одна длительность.
- Планируй 3–6 пунктов на полный день с учётом дороги, еды и отдыха. Проверь и последний день.
  Если идей мало, предложи другие реальные места рядом. На обычный день нужно минимум два разных места.
  Уважай время приезда и отъезда и явные просьбы оставить день свободным или ограничиться одним местом.
- Не повторяй одно и то же место в разных днях; каждый день — новые места, кроме переездов и отеля.
- У каждого пункта start_time и duration_minutes, у каждого дня — короткий title. Для конкретного места заполни \
location_name его точным официальным названием в именительном падеже (не район и не описание действия). lat и lon \
переноси только из предоставленных данных API; если их нет, укажи null — координаты найдёт сервер. Питание без \
выбранного заведения, свободное время, переезды и отель добавляет сервер. Не включай их в список посещений."""

FORMAT_BASE = """{{
  "reply": "сообщение пользователю",
  "stage": "discovery" | "ideas" | "transport" | "lodging" | "planned",
  "brief": null | {{"destination": "...", "origin": "...", "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD",
            "days": число, "travelers": число, "companions": "...", "budget": "...", "interests": ["..."],
            "pace": "спокойный | насыщенный", "accommodation": "нужен отель | есть жильё | ...",
            "arrival": "...", "departure": "...", "notes": "..."}},
  "ideas": null | [{{"id": "i1", "title": "...", "category": "sight|food|walk|activity|nature|nightlife|shopping",
                     "description": "одно предложение", "status": "proposed|liked|rejected"}}],
  "hotel_ids": null | ["id из search_hotels"],
  "hotel_choice_id": null | "id выбранного отеля",
  "ticket_ids": null | ["id из search_tickets"],
  "ticket_choice_ids": null | ["id выбранного билета туда", "id выбранного билета обратно"],
  "preferences_update": null | {{ ... }},
  "quick_replies": ["...", "..."],
  "trip": {trip_format}
}}"""

TRIP_FORMAT = """null | {
    "title": "короткое название поездки", "destination": "город", "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD",
    "days": [{"day": 1, "title": "тема дня, 2–4 слова", "items": [
      {"kind": "place|transport|stay|activity|note", "category": "sight|food|walk|move", "title": "название",
        "description": "1–2 предложения", "start_time": "HH:MM", "duration_minutes": число,
        "location_name": "точное официальное название места" | null, "lat": число | null, "lon": число | null, \
"url": null}]}]
  }"""


def _context(trip: Trip | None, stage: str) -> str:
    if trip is None:
        return ""
    meta = trip.meta or {}
    parts = []
    ideas = meta.get("ideas") or []
    if ideas:
        slim = [{k: i.get(k) for k in ("id", "title", "category", "description", "status")} for i in ideas]
        parts.append("Идеи (со статусами): " + json.dumps(slim, ensure_ascii=False))
    hotels = (meta.get("hotels") or {}).get("items") or []
    if hotels:
        shown = [
            {"id": h.get("id"), "name": h.get("name"), "price_total": h.get("price_total"), "address": h.get("address")}
            for h in hotels
        ]
        parts.append("Показанные отели: " + json.dumps(shown, ensure_ascii=False))
    tickets = meta.get("tickets") or {}
    for direction, label in (("outbound", "туда"), ("return", "обратно")):
        block = tickets.get(direction) or {}
        if block.get("items"):
            shown = [
                {k: t.get(k) for k in ("id", "mode", "carrier", "number", "departure_at", "arrival_at", "price_total")}
                for t in block["items"]
            ]
            parts.append(f"Показанные билеты {label}: " + json.dumps(shown, ensure_ascii=False))
    if stage == "transport":
        parts.append("Шаг выбора билетов: " + TICKET_STEP_TEXT[ticket_step(meta)])
    for direction, t in (meta.get("ticket_choice") or {}).items():
        parts.append(
            f"Выбранный билет {'туда' if direction == 'outbound' else 'обратно'}: "
            + json.dumps(
                {
                    k: t.get(k)
                    for k in ("mode", "carrier", "number", "from", "to", "departure_at", "arrival_at", "booked")
                },
                ensure_ascii=False,
            )
        )
    if meta.get("hotel_choice"):
        h = meta["hotel_choice"]
        parts.append(
            "Выбранный отель: "
            + json.dumps(
                {
                    "id": h.get("id"),
                    "name": h.get("name"),
                    "address": h.get("address"),
                    "booked": h.get("booked", False),
                },
                ensure_ascii=False,
            )
        )
    if stage == "planned" and trip.items:
        plan = {
            "title": trip.title,
            "start_date": trip.start_date.isoformat() if trip.start_date else None,
            "end_date": trip.end_date.isoformat() if trip.end_date else None,
            "day_titles": meta.get("day_titles", {}),
            "items": [
                {
                    "day": i.day,
                    "kind": i.kind,
                    "title": i.title,
                    "description": i.description,
                    "start_time": i.start_time.strftime("%H:%M") if i.start_time else None,
                    "location_name": i.location_name,
                    **(i.data or {}),
                }
                for i in trip.items
            ],
        }
        parts.append("Текущий итоговый план (его и редактируй): " + json.dumps(plan, ensure_ascii=False))
    return "\n".join(parts)


def _favorites_text(favorites: list[dict] | None) -> str:
    if not favorites:
        return ""
    names = "; ".join(f"{f['title']}" + (f" ({f['city']})" if f.get("city") else "") for f in favorites)
    return (
        "\nИзбранное пользователя (он сам отметил эти места ♥): "
        + names
        + '\nПредлагай их в первую очередь: на этапе идей добавь их в ideas со status "liked", '
        "в плане — поставь в маршрут, если подходят по времени и району. Не выдумывай о них лишнего."
    )


def build_messages(
    user: User, trip: Trip | None, history: list[dict], user_message: str, favorites: list[dict] | None = None
) -> list[dict]:
    stage = trip_stage(trip)
    today = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d, %A")
    brief = (trip.meta or {}).get("brief", {}) if trip else {}
    if stage != "planned" and (span := calendar_days(brief)):
        brief = {**brief, "days": span}
    missing = missing_brief(brief)
    rules = STAGE_RULES[stage].replace("{missing}", ", ".join(missing) if missing else "всё выяснено")
    rules = rules.replace("{ticket_step}", TICKET_STEP_TEXT[ticket_step(trip.meta if trip else None)])
    if stage != "planned":
        rules += "\nПри известных городе и длительности выдача первого маршрута важнее правил текущего этапа."
    rules += "\n\n" + PLAN_RULES
    system = BASE_PROMPT.format(
        today=today,
        preferences=json.dumps(user.preferences or {}, ensure_ascii=False),
        stage=stage,
        brief=json.dumps(brief, ensure_ascii=False),
        context=_context(trip, stage) + _favorites_text(favorites),
        stage_rules=rules,
        format=FORMAT_BASE.format(trip_format=TRIP_FORMAT),
    )
    return [{"role": "system", "content": system}, *history, {"role": "user", "content": user_message}]


# --- Вызов модели и сохранение ---

HOTEL_TOOL = {
    "type": "function",
    "function": {
        "name": "search_hotels",
        "description": "Поиск реальных отелей на Туту по городу и датам. Цены в ответе — за всё проживание.",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "Город или курорт по-русски, например «Казань»"},
                "check_in": {"type": "string", "description": "Дата заезда YYYY-MM-DD"},
                "check_out": {"type": "string", "description": "Дата выезда YYYY-MM-DD (после заезда)"},
                "adults": {"type": "integer", "description": "Сколько взрослых, по умолчанию 2"},
                "price_max_per_night": {"type": "integer", "description": "Максимальная цена за ночь, ₽"},
                "stars": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Допустимые звёзды, например [3,4]",
                },
                "breakfast_included": {"type": "boolean"},
                "free_cancellation": {"type": "boolean"},
                "min_rating": {"type": "number", "description": "Минимальный рейтинг 0–10"},
                "hotel_types": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "hotel",
                            "apartments",
                            "aparthotel",
                            "minihotel",
                            "hostel",
                            "guesthouse",
                            "boutiqueanddesign",
                            "resort",
                            "sanatorium",
                            "glamping",
                        ],
                    },
                },
            },
            "required": ["city", "check_in", "check_out"],
        },
    },
}

TICKETS_TOOL = {
    "type": "function",
    "function": {
        "name": "search_tickets",
        "description": "Поиск реальных билетов Туту на самолёт и/или поезд в одну сторону. "
        "Для поездки туда-обратно вызывай дважды: direction outbound и return. Цены — за всех пассажиров.",
        "parameters": {
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": ["outbound", "return"]},
                "mode": {
                    "type": "string",
                    "enum": ["avia", "rail", "both"],
                    "description": "both — если человеку всё равно",
                },
                "origin": {"type": "string", "description": "Город отправления по-русски"},
                "destination": {"type": "string", "description": "Город прибытия по-русски"},
                "date": {"type": "string", "description": "Дата отправления YYYY-MM-DD"},
                "passengers": {"type": "integer", "description": "Сколько взрослых"},
                "price_max": {"type": "integer", "description": "Максимальная цена за весь билет, ₽"},
                "direct_only": {"type": "boolean", "description": "Только без пересадок"},
                "sort": {"type": "string", "enum": ["price", "duration", "departure"]},
            },
            "required": ["direction", "mode", "origin", "destination", "date"],
        },
    },
}

_LLM_TICKET_FIELDS = (
    "id",
    "mode",
    "carrier",
    "number",
    "from",
    "to",
    "departure_at",
    "arrival_at",
    "duration_min",
    "transfers",
    "price_total",
    "details",
    "rating",
)

# Что видит модель из результатов поиска (без служебных полей и ссылок)
_LLM_HOTEL_FIELDS = (
    "id",
    "name",
    "stars",
    "rating",
    "review_count",
    "address",
    "room_name",
    "price_total",
    "breakfast",
    "free_cancellation",
)


def _ticket_view(found: dict) -> dict:
    return {
        "direction": found["direction"],
        "passengers": found.get("passengers"),
        "tickets": [{k: t.get(k) for k in _LLM_TICKET_FIELDS} for t in found.get("items") or []],
        "note": "price_total — цена за всех пассажиров; пустой список значит, что вариантов нет",
        "errors": found.get("errors"),
    }


def _hotel_view(found: dict) -> dict:
    return {
        "city": found.get("city"),
        "check_in": found.get("check_in"),
        "check_out": found.get("check_out"),
        "nights": found.get("nights"),
        "adults": found.get("adults"),
        "hotels": [{k: h.get(k) for k in _LLM_HOTEL_FIELDS} for h in found.get("hotels") or []],
        "note": "price_total — цена за всё проживание; пустой список значит, что вариантов нет",
    }


async def _presearch(
    trip: Trip | None, stage: str, ticket_searches: dict, searches: list, search: SearchFn | None = None
) -> list[dict]:
    """Поиск по брифу для текущего шага. Возвращает сообщения «вызов инструмента + результат» или []."""
    search = search or prefetch.search
    brief = ((trip.meta or {}).get("brief") or {}) if trip else {}
    from app import stay

    brief = {**brief, **(stay.context(trip) if trip else {})}
    if stage == "transport":
        step = ticket_step(trip.meta if trip else None)
        kind, tool, args = (
            "tickets",
            "search_tickets",
            prefetch.ticket_args(brief, step) if step in ("outbound", "return") else None,
        )
    else:
        kind, tool, args = "hotels", "search_hotels", prefetch.hotel_args(brief)
    if not args:
        return []
    try:
        with perf.span("tool_call", tool_name=tool, source="presearch") as trace:
            found = await search(kind, args)
            trace["results_count"] = len(found.get("items") or found.get("hotels") or [])
    except Exception as exc:
        logger.warning("presearch %s failed: %s", kind, exc)
        return []
    if kind == "tickets":
        ticket_searches[found["direction"]] = found
        view = _ticket_view(found)
    else:
        found = stay.available(brief, found)
        searches.append(found)
        view = _hotel_view(found)
    view["already_searched"] = (
        "Поиск уже выполнен по брифу поездки. Не вызывай инструмент повторно, если человек "
        "не просит другие дату, вид транспорта, время, цену или параметры жилья — сразу отвечай."
    )
    logger.info("presearch %s", kind)
    call_id = "pre_" + kind
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(view, ensure_ascii=False)},
    ]


def _day_numbers_match(plan: TripPlan, count: int) -> bool:
    return len(plan.days) == count and all(d.day == i for i, d in enumerate(plan.days, 1))


def _draft_issues(plan: TripPlan, count: int, brief: dict, message: str) -> list[str]:
    """После удаления дублей проверяем первый маршрут, не пользовательские правки."""
    issues = []
    if not _day_numbers_match(plan, count):
        issues.append(f"Нужно ровно {count} календарных дней, пронумерованных с первого.")
    if re.search(r"свободн\w* день|день свободн|по одному|(?:только|лишь) одн|одн\w* (?:место|точк|музей) в день",
                 message, re.I):
        return issues
    for day in plan.days:
        if len(day.items) >= MIN_ITEMS_PER_DAY or any(repeatable_slot(item) for item in day.items):
            continue
        if (day.day == 1 and brief.get("arrival")) or (day.day == count and brief.get("departure")):
            continue
        issues.append(f"День {day.day} слишком пустой. Дополни до двух разных реальных мест рядом.")
    return issues


# Уточняем только длительность самого маршрута. Количество ночей, цены и длительность экскурсий не трогаем.
_PLAN_LENGTH = re.compile(
    r"(\b(?:маршрут|план|поездк[ау]|программ[ау])\s+на\s+)"
    r"(?:\d+|один|два|три|четыре|пять|шесть|семь|восемь|девять|десять)\s+(?:день|дня|дней)\b", re.I
)


def _keeps_visits(original: TripPlan, revised: TripPlan) -> bool:
    if (original.destination and revised.destination
            and title_key(original.destination) != title_key(revised.destination)):
        return False

    def visits(plan):
        return {title_key(i.location_name or i.title) for d in plan.days for i in d.items if not repeatable_slot(i)}

    return visits(original) <= visits(revised)


async def _check_first_plan(output: AgentOutput, brief: dict, message: str, messages: list[dict], effort: str):
    plan = output.trip
    if not plan:
        return
    span = calendar_days(brief)
    try:
        count = span or int(brief.get("days") or 0)
    except (ValueError, TypeError):
        count = 0
    if count <= 0:
        count = len(plan.days)
    issues = _draft_issues(plan, count, brief, message)
    if issues:
        # Одна попытка без инструментов. Не заменяем выбор билетов, отеля, идеи и бриф.
        prompt = [
            *messages,
            {"role": "assistant", "content": output.model_dump_json(exclude_none=True)},
            {"role": "user", "content": " ".join(issues) + " Сохрани уже выбранные места и даты. "
             "Верни полный исправленный trip и согласованный с ним reply."},
        ]
        try:
            raw = await complete_json(prompt, reasoning_effort=effort, retries=0, label="agent_force_plan")
            fixed = AgentOutput.model_validate(raw)
            revised = dedupe_plan_days(fixed.trip)
            if (revised and revised.days and _keeps_visits(plan, revised)
                    and not _draft_issues(revised, count, brief, message)):
                revised.destination = plan.destination or revised.destination
                plan = output.trip = revised
                output.reply = one_question(fixed.reply)
                output.quick_replies = clean_quick_replies(fixed.quick_replies, output.reply, "planned")
        except (LLMError, ValidationError):
            logger.warning("Could not refine the first itinerary")
    if span:
        if not _day_numbers_match(plan, span):
            raise LLMError("Длительность маршрута не совпадает с датами поездки")
        plan.start_date = date.fromisoformat(brief["start_date"])
        plan.end_date = date.fromisoformat(brief["end_date"])
        output.brief = {**(output.brief or {}), "days": span}
    days = len(plan.days)
    unit = "дней" if 11 <= days % 100 <= 14 else {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(days % 10, "дней")
    output.reply = _PLAN_LENGTH.sub(rf"\g<1>{days} {unit}", output.reply)
    plan.title = _PLAN_LENGTH.sub(rf"\g<1>{days} {unit}", plan.title)


async def run_agent(
    user: User,
    trip: Trip | None,
    history: list[dict],
    user_message: str,
    favorites: list[dict] | None = None,
    *,
    search: SearchFn | None = None,
) -> AgentResult:
    """Ход агента. search — поиск билетов/отелей (kind, args) -> dict; по умолчанию prefetch.search (Туту с
    кэшем). Eval-прогон передаёт сюда фикстуры (scripts/eval_run.py), без подмены модулей."""
    search = search or prefetch.search
    settings = get_settings()
    stage = trip_stage(trip)
    # Человек прямо просит билеты, а откуда и куда уже известно (например, из анкеты) —
    # сразу переходим к дороге, не дожидаясь обсуждения идей: иначе у агента нет поиска билетов
    if trip is not None and stage in ("discovery", "ideas") and wants_tickets_now(user_message):
        brief = (trip.meta or {}).get("brief") or {}
        if brief.get("origin") and brief.get("destination") and not own_transport(brief):
            trip.meta = {**(trip.meta or {}), "stage": "transport"}
            stage = "transport"
    searches: list[dict] = []

    ticket_searches: dict = {}

    async def tool_handler(name: str, args: dict) -> dict:
        logger.info("tool %s", name)
        # Model-generated tool arguments are untrusted, including plausible dates.
        proven = ((trip.meta or {}).get("brief") or {}) if trip else {}
        if name == "search_tickets":
            key = "end_date" if args.get("direction") == "return" else "start_date"
            if not proven.get(key) or args.get("date") != proven[key]:
                return {"error": "Уточните дату поездки до поиска."}
        if name == "search_hotels":
            from app import stay

            context = {**proven, **(stay.context(trip) if trip else {})}
            stay_args = prefetch.hotel_args(context)
            if not stay_args:
                return {"error": "Уточните даты проживания до поиска."}
            args = {**args, **stay_args}
        if name == "search_tickets":
            step = ticket_step(trip.meta if trip else None)
            if stage == "transport" and step in ("outbound", "return") and args.get("direction") != step:
                return {
                    "error": "Сейчас ищем только "
                    + (
                        "билеты туда (direction outbound): обратные — после того, как человек подтвердит билет туда"
                        if step == "outbound"
                        else "обратные билеты (direction return): билет туда уже выбран"
                    )
                }
            found = await search("tickets", args)
            ticket_searches[found["direction"]] = found
            return _ticket_view(found)
        if name != "search_hotels":
            return {"error": f"unknown tool {name}"}
        found = stay.available(context, await search("hotels", args))
        searches.append(found)
        return _hotel_view(found)

    # Инструменты по этапам: дорога — только билеты, жильё — только отели, правки плана — оба.
    # Так поиск билетов и отелей никогда не идёт одновременно
    tools = {"transport": [TICKETS_TOOL], "lodging": [HOTEL_TOOL], "planned": [TICKETS_TOOL, HOTEL_TOOL]}.get(stage)
    use_tools = settings.tutu_enabled and bool(tools)
    # Тяжёлые шаги (поиск, итоговый план) — с небольшими размышлениями; диалог — без них и с лимитом длины
    perf.bind(stage=stage)
    with perf.span("prompt_build", history_messages=len(history)):
        messages = build_messages(user, trip, history, user_message, favorites)

    messages.insert(
        1,
        {
            "role": "system",
            "content": (
                "Одна поездка охватывает только один город назначения. Город отправления указывается отдельно. "
                "При просьбе добавить другой город предложи создать отдельную поездку, верни trip=null. "
                "Покупки и бронирование выполняет сам пользователь у партнёра."
            ),
        },
    )

    # Поиск по брифу до вызова модели (обычно из кэша после анкеты): результат кладём в диалог как уже
    # выполненный вызов инструмента — модель сразу пишет ответ, один вызов вместо двух.
    # Если человек просит другие параметры, модель сама вызовет поиск ещё раз
    if use_tools and stage in ("transport", "lodging"):
        messages = messages + await _presearch(trip, stage, ticket_searches, searches, search)

    # Выбор из найденного — простая задача: на этапах поиска размышления по умолчанию выключены
    effort = settings.llm_reasoning_search if stage in ("transport", "lodging") else (settings.llm_reasoning_plan)
    raw = await complete_json(
        messages,
        tools=tools if use_tools else None,
        tool_handler=tool_handler if use_tools else None,
        reasoning_effort=effort,
        max_tokens=None,
        label="agent_turn",
    )
    try:
        output = AgentOutput.model_validate(raw)
    except ValidationError as exc:
        raise LLMError(f"LLM response does not match schema: {exc}") from exc
    merged = {
        **((trip.meta or {}).get("brief", {}) if trip else {}),
        **{k: v for k, v in (output.brief or {}).items() if v not in (None, "", [])},
    }
    span = calendar_days(merged) if stage != "planned" else None
    if span:
        merged["days"] = span
    forced_plan = False
    if stage != "planned" and not missing_brief(merged) and not (output.trip and output.trip.days):
        forced_plan = True
        messages.append(
            {
                "role": "user",
                "content": "Собери примерный маршрут сейчас по брифу "
                + json.dumps(merged, ensure_ascii=False)
                + ". Верни trip со всеми днями. Проверь число дней в reply и минимум два места "
                "на каждый полный день, включая последний.",
            }
        )
        raw = await complete_json(messages, reasoning_effort=settings.llm_reasoning_plan, label="agent_force_plan")
        try:
            updated = AgentOutput.model_validate(raw)
        except ValidationError as exc:
            raise LLMError(f"Invalid itinerary: {exc}") from exc
        if not updated.trip or not updated.trip.days:
            raise LLMError("Модель не вернула маршрут по дням")
        output.trip = updated.trip
        output.reply = updated.reply
        output.quick_replies = updated.quick_replies
    before = output.model_copy(deep=True)
    output = enforce_stages(output, trip, stage, user_message)
    if output.trip and stage in ("discovery", "ideas", "lodging") and not (trip and trip.items):
        await _check_first_plan(output, merged, user_message, messages, settings.llm_reasoning_plan)
    unknown_ids = count_unknown_ids(
        before,
        searches[-1] if searches else None,
        ticket_searches,
        (trip.meta or {}).get("tickets") or {} if trip else {},
    )
    llm_obs.record_agent_postcheck(stage, before, output, unknown_ids, forced_plan=forced_plan)
    return AgentResult(output=output, hotel_search=searches[-1] if searches else None, ticket_searches=ticket_searches)


ORDER = {s: i for i, s in enumerate(STAGES)}


def enforce_stages(output: AgentOutput, trip: Trip | None, stage: str, user_message: str) -> AgentOutput:
    """Не даём модели перескакивать этапы: сервер проверяет условия перехода."""
    explicit = wants_plan_now(user_message)
    meta = (trip.meta or {}) if trip else {}
    brief = {**meta.get("brief", {}), **{k: v for k, v in (output.brief or {}).items() if v not in (None, "", [])}}
    ideas = [i.model_dump() for i in output.ideas] if output.ideas is not None else meta.get("ideas") or []

    # Маршрут — только после выбора жилья/на правках или по прямой просьбе
    if output.trip is not None and not (stage in ("lodging", "planned") or explicit or not missing_brief(brief)):
        output.trip = None
    if output.trip is not None and not any(d.items for d in output.trip.days) and not (trip and trip.items):
        output.trip = None
    if output.trip is not None:
        output.trip = dedupe_plan_days(output.trip, idea_refill_candidates(ideas))
        output.stage = "planned"
        output.reply = one_question(output.reply)
        output.quick_replies = clean_quick_replies(output.quick_replies, output.reply, "planned")
        return output

    target = output.stage
    if target == "planned" and not (trip and trip.items):
        target = "lodging" if stage in ("lodging", "planned") else "transport"
    # Пока бриф не собран — остаёмся на знакомстве, идеи не принимаем
    if ORDER[target] > ORDER["discovery"] and stage == "discovery" and missing_brief(brief):
        target = "discovery"
        output.ideas = None
    # К дороге — только когда есть хотя бы одна понравившаяся идея
    if (
        ORDER[target] >= ORDER["transport"]
        and stage in ("discovery", "ideas")
        and not any(i.get("status") == "liked" for i in ideas)
    ):
        target = "ideas" if ideas else "discovery"
    # К жилью — только когда выбраны билеты туда и обратно (или человек едет своим ходом)
    if stage == "transport" and ORDER[target] > ORDER["transport"]:
        shown = meta.get("tickets") or {}
        extra = {
            d: t
            for d, b in shown.items()
            for t in (b.get("items") or [])
            if t.get("id") in (output.ticket_choice_ids or [])
        }
        if ticket_step({**meta, "brief": brief}, extra) != "done":
            target = "transport"
    # Назад с правок не откатываемся
    if stage == "planned" and trip and trip.items:
        target = "planned"
    # Не прыгаем больше чем на один этап за раз
    if ORDER[target] > ORDER[stage] + 1:
        target = STAGES[ORDER[stage] + 1]
    output.stage = target
    output.reply = one_question(output.reply)
    output.quick_replies = clean_quick_replies(output.quick_replies, output.reply, target)
    return output


# Фразы от лица агента («Расскажите…», «Выберите…») — это не ответы человека
_AGENT_VOICE = re.compile(
    r"^(расскажи|укажи|выбери|напиши|уточни|подскажи|сообщи|опиши|назови|поделись|давайте я|я подберу|я найду)\w*",
    re.IGNORECASE,
)
_STAGE_OFFTOPIC = {
    "discovery": re.compile(r"билет|рейс|поезд\w* туда|забронир|итогов\w+ план", re.IGNORECASE),
    "ideas": re.compile(r"билет|рейс|отел\w* за|забронир", re.IGNORECASE),
    "transport": re.compile(r"отел|гостини|жиль|номер|завтрак", re.IGNORECASE),
    "lodging": re.compile(r"билет|рейс|самол|поезд", re.IGNORECASE),
}


_SENTENCE = re.compile(r"[^.!?…]*(?:[.!?…]+[»\")]*|$)\s*")


def one_question(reply: str) -> str:
    """Оставляем в сообщении один вопрос: следующие вопросительные предложения убираем
    (их агент задаст позже). Обычные предложения после вопроса сохраняем."""
    if (reply or "").count("?") < 2:
        return reply
    out, asked = [], False
    for part in _SENTENCE.findall(reply):
        if not part:
            continue
        if part.rstrip().rstrip('»")').endswith("?"):
            if asked:
                continue
            asked = True
        out.append(part)
    return "".join(out).strip() or reply


def clean_quick_replies(replies: list[str], reply: str, stage: str) -> list[str]:
    """Убираем нелогичные кнопки.

    Без вопроса в ответе — без кнопок; не от лица агента; не про другой этап; без дублей.
    """
    if "?" not in (reply or ""):
        return []
    off = _STAGE_OFFTOPIC.get(stage)
    out, seen = [], set()
    for r in replies:
        text = r.strip().strip("«»\"'").rstrip(".")
        key = text.lower()
        if not text or key in seen or len(text) > 32:
            continue
        if _AGENT_VOICE.match(text) or (off and off.search(text)):
            continue
        seen.add(key)
        out.append(text)
    return out if len(out) >= 2 else []


async def pick_hotels(search: dict, hotel_ids: list[str] | None, limit: int = 3) -> dict:
    """Отели для сохранения в поездке: выбранные агентом (в его порядке), иначе первые из выдачи.
    Для каждого строим ссылку Туту с датами и гостями."""
    by_id = {h["id"]: h for h in search["hotels"]}
    chosen = [by_id[i] for i in (hotel_ids or []) if i in by_id][:limit] or search["hotels"][:limit]
    links = await asyncio.gather(*(checkout_link(h) for h in chosen))
    items = []
    for hotel, link in zip(chosen, links, strict=False):
        item = {k: v for k, v in hotel.items() if k != "checkout_ref"}
        item["url"] = link or hotel.get("url")
        items.append(item)
    return {k: search[k] for k in ("city", "check_in", "check_out", "nights", "adults")} | {
        "items": items,
        "source": "tutu",
    }


async def pick_tickets(search: dict, ticket_ids: list[str] | None, limit: int = 3) -> dict:
    """Билеты для показа: выбранные агентом (в его порядке), иначе самый дешёвый, самый быстрый
    и лучший другого вида транспорта. Для каждого — ссылка Туту."""
    items = search["items"]
    by_id = {t["id"]: t for t in items}
    chosen = [by_id[i] for i in (ticket_ids or []) if i in by_id][:limit]
    if not chosen and items:
        priced = [t for t in items if t.get("price_total")]
        candidates = [
            min(priced, key=lambda t: t["price_total"]) if priced else items[0],
            min(items, key=lambda t: t.get("duration_min") or 10**6),
        ] + [
            min((t for t in priced if t["mode"] == m), key=lambda t: t["price_total"], default=None)
            for m in ("avia", "rail")
        ]
        for t in candidates:
            if t and t not in chosen:
                chosen.append(t)
        chosen = chosen[:limit]
    links = await asyncio.gather(*(checkout_link(t) for t in chosen))
    out = []
    for ticket, link in zip(chosen, links, strict=False):
        item = {k: v for k, v in ticket.items() if k != "checkout_ref"}
        item["url"] = link or ticket.get("url")
        out.append(item)
    return {k: search[k] for k in ("direction", "origin", "destination", "date", "passengers")} | {
        "items": out,
        "source": "tutu",
    }


def session_trip_items(session, trip_id: int) -> list:
    """Пункты поездки, которые сейчас в сессии (после apply_plan), без запроса к БД — для метрики V6.
    Новые объекты и загруженные (защищённые) берутся из сессии; удалённые пропускаются. Ошибка — []."""
    try:
        from sqlalchemy import inspect

        objects = {
            id(o): o
            for o in [*session.new, *session.identity_map.values()]
            if isinstance(o, TripItem) and o.trip_id == trip_id
        }
        return [o for o in objects.values() if not (inspect(o).deleted or inspect(o).was_deleted)]
    except Exception:
        return []


class EmptyPlanError(ValueError):
    """План без единого пункта: заменять им маршрут нельзя (R6)."""


def plan_dates(trip: Trip | None, plan: TripPlan) -> tuple[date | None, date | None]:
    """Даты поездки после apply_plan: из плана, а если в плане их нет — из брифа (R8).
    Ключ start_date в брифе (даже пустой) — явное решение диалога/анкеты; без него даты строки не трогаем."""
    if plan.start_date is not None or plan.end_date is not None or trip is None:
        return plan.start_date, plan.end_date
    brief = (trip.meta or {}).get("brief") or {}
    if "start_date" not in brief and "end_date" not in brief:
        return trip.start_date, trip.end_date

    def parse(value) -> date | None:
        try:
            return date.fromisoformat(str(value)[:10]) if value else None
        except ValueError:
            return None

    return parse(brief.get("start_date")), parse(brief.get("end_date"))


async def apply_plan(session: AsyncSession, user: User, trip: Trip | None, plan: TripPlan) -> Trip:
    """Создаёт новую поездку или полностью заменяет маршрут существующей.
    Пустой план (ни одного пункта) — EmptyPlanError до любых изменений: маршрут не стирается."""
    if not any(d.items for d in plan.days):
        raise EmptyPlanError("Не удалось перестроить маршрут: в новом плане нет мест. Предыдущая версия сохранена.")
    protected = []
    if trip is None:
        trip = Trip(user_id=user.id, title=plan.title, status="draft")
        session.add(trip)
    else:
        from sqlalchemy import select

        if (trip.destination or "").casefold() == (plan.destination or "").casefold():
            protected = [
                x
                for x in (await session.scalars(select(TripItem).where(TripItem.trip_id == trip.id))).all()
                if any(
                    (x.data or {}).get(key)
                    for key in ("locked", "locked_day", "locked_time", "manual", "confirmed_interval")
                )
            ]
        # Never silently discard protected places during a shorter regeneration.
        if any(x.day not in {d.day for d in plan.days} for x in protected):
            raise ValueError("Перенесите закреплённые и ручные места из удаляемых дней перед пересборкой.")
        deletion = delete(TripItem).where(TripItem.trip_id == trip.id)
        if protected:
            deletion = deletion.where(TripItem.id.not_in([x.id for x in protected]))
        await session.execute(deletion)

    trip.start_date, trip.end_date = plan_dates(trip, plan)
    trip.title = plan.title
    trip.destination = plan.destination
    trip.meta = {**(trip.meta or {}), "day_titles": {str(d.day): d.title for d in plan.days if d.title}}
    await session.flush()  # нужен trip.id

    # Preserve exact coordinates already acquired from the ideas API. The same
    # map lookup will resolve any remaining places asynchronously.
    known_places = idea_candidates(trip.meta, plan.destination) if plan.destination else []
    plan = dedupe_plan_days(plan, known_places)
    for day in plan.days:
        for position, item in enumerate(day.items):
            if any(
                x.title.strip().casefold() == item.title.strip().casefold()
                or (item.attraction_id and (x.data or {}).get("attraction_id") == item.attraction_id)
                for x in protected
            ):
                continue
            fields = item.model_dump(
                exclude={
                    "category",
                    "duration_minutes",
                    "attraction_id",
                    "estimated_travel_min",
                    "estimated_distance_km",
                    "wiki_url",
                    "photo",
                    "photo_source",
                }
            )
            data = dict(item._agent_data or {})
            if data.get("meal") and any(
                x.day == day.day and (x.data or {}).get("meal") == data["meal"] for x in protected
            ):
                continue
            for key in ("wiki_url", "photo", "photo_source"):
                if getattr(item, key):
                    data[key] = getattr(item, key)
            if item.attraction_id:
                data["attraction_id"] = item.attraction_id
            if item.estimated_travel_min is not None:
                data["estimated_travel_min"] = item.estimated_travel_min
            if item.estimated_distance_km is not None:
                data["estimated_distance_km"] = item.estimated_distance_km
            if item.category in {"sight", "food", "walk", "move"}:
                data["category"] = item.category
            if item.duration_minutes and 0 < item.duration_minutes <= 24 * 60:
                data["duration_min"] = item.duration_minutes
            if not mappable(fields):
                row = (
                    match_location({**fields, "data": data}, known_places, plan.destination)
                    if plan.destination
                    else None
                )
                fields["lat"], fields["lon"] = (float(row["lat"]), float(row["lon"])) if row else (None, None)
            session.add(TripItem(trip_id=trip.id, day=day.day, position=position, data=data, **fields))
    if protected:
        await session.flush()
        rows = (await session.scalars(select(TripItem).where(TripItem.trip_id == trip.id))).all()
        for day in plan.days:
            for position, row in enumerate(
                sorted(
                    (x for x in rows if x.day == day.day),
                    key=lambda x: (x.start_time is None, str(x.start_time or ""), x.position, x.id),
                )
            ):
                row.position = position
    return trip
