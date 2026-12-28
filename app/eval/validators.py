"""Детерминированные проверки качества V1–V8 (docs/design/llm-metrics-design.md §4.3, §6.1).

Список проверок, их порядок и расшифровка — в реестре app/eval/checks.py (CHECKS); здесь — реализация.

Чистые функции: без IO, без БД, без LLM, исключений наружу не бросают. Работают по утиной типизации —
принимают и pydantic-объекты (`TripPlan`, `AgentOutput`), и ORM `TripItem`, и словари; модули приложения
не импортируются, поэтому файл можно использовать из офлайн-скриптов.
В `detail` — только числа и номера дней, никаких названий мест и текстов.
"""
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

# V3: промпт просит 3–6 пунктов в день (agent.py), допуск на день заезда/выезда
MIN_ITEMS_PER_DAY = 2
MAX_ITEMS_PER_DAY = 8
# V5: транспорт, жильё и заметки законно повторяются в разные дни
DUPLICATE_EXEMPT_KINDS = frozenset({"transport", "stay", "note"})
# V5: слот дня без заведения — «Обед», «Ужин в центре», «Свободное время», «Переезд».
# «Свободный перерыв» — собственный pause-слот гибридного планировщика (materialize: role breakfast/dinner,
# source="pause", без заведения/координат); он тоже слот, а не место, поэтому может повторяться в днях.
# repeatable_slot по-прежнему требует отсутствия location_name/attraction_id: заведение с таким названием — место.
SLOT_HEAD = re.compile(
    r"\s*(завтрак|обед|ужин|перекус|кофе-брейк|кофе|ланч|бранч|свободное время|свободный вечер|"
    r"свободный перерыв|отдых|переезд)(?=\W|$)", re.I)
# хвост слота «в/на/по …» без заведения; другой хвост («Обед: Тюбетей», «Ужин с видом») — уже место
SLOT_TAIL = re.compile(r"\s+(в|во|на|по|у)\s+\S", re.I)
# признаки заведения в хвосте: кавычки или тип заведения («Обед в ресторане X», «Ужин в „Пельменной“»)
VENUE_MARK = re.compile(
    r"[«»„“”\"']|(?<!\w)(ресторан|кафе|кофейн|трактир|пельменн|столов|бар|бистро|таверн|харчевн|чайхан|"
    r"пиццери|паб|пекарн|блинн|чебуречн|закусочн|корчм)\w*", re.I)
# V6: места, которые должны быть на карте
GEO_KINDS = frozenset({"place", "activity"})
GEO_PASS = 0.8


@dataclass(frozen=True, slots=True)
class Check:
    id: str            # "V1".."V8" (V7a–V7c)
    passed: bool
    detail: str = ""   # без пользовательского текста: числа, номера дней


def _field(obj, key, default=None):
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _list(value) -> list:
    if value is None or isinstance(value, (str, bytes, Mapping)):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _days(plan) -> list:
    return _list(_field(plan, "days"))


def _int(value) -> int | None:
    return value if type(value) is int else None


def _safe(fn, check_id: str):
    """Проверка, упавшая на неожиданных данных, считается непройденной, а не роняет запрос."""
    try:
        return fn()
    except Exception:
        return Check(check_id, False, "error")


# ---------- V1–V5: структура плана ----------

def _v1(days: list, expected_days: int) -> Check:
    return Check("V1", len(days) == expected_days, f"days={len(days)} expected={expected_days}")


def _v2(days: list) -> Check:
    numbers = [_field(d, "day") for d in days]
    ok = len(set(numbers)) == len(numbers) and set(numbers) == set(range(1, len(days) + 1))
    return Check("V2", ok, "" if ok else "days=" + ",".join(str(n) for n in numbers[:30]))


def _v3(days: list) -> Check:
    bad = [_field(d, "day") for d in days
           if not MIN_ITEMS_PER_DAY <= len(_list(_field(d, "items"))) <= MAX_ITEMS_PER_DAY]
    return Check("V3", not bad, "" if not bad else "bad_days=" + ",".join(str(n) for n in bad[:30]))


def _v4(days: list) -> Check:
    bad = []
    for d in days:
        times = [t for t in (_field(i, "start_time") for i in _list(_field(d, "items"))) if t is not None]
        try:
            ordered = all(a <= b for a, b in zip(times, times[1:], strict=False))
        except TypeError:   # несравнимые значения времени
            ordered = False
        if not ordered:
            bad.append(_field(d, "day"))
    return Check("V4", not bad, "" if not bad else "bad_days=" + ",".join(str(n) for n in bad[:30]))


def is_slot_title(title) -> bool:
    """Название — слот дня без заведения: «Обед», «Ужин в центре», «Обед в Суздале», «Свободное время».

    Сомнение трактуется в пользу места: хвост не с «в/на/по/у», кавычки или тип заведения — это место.
    """
    text = " ".join(str(title or "").split())
    head = SLOT_HEAD.match(text)
    if not head:
        return False
    tail = text[head.end():]
    return not tail or bool(SLOT_TAIL.match(tail)) and not VENUE_MARK.search(tail)


def repeatable_slot(item) -> bool:
    """Пункт может повторяться в разных днях (не место): одно правило для V5 и app.route_dedupe.

    Транспорт/жильё/заметка — всегда; иначе пункт без location_name и attraction_id с названием-слотом.
    """
    if str(_field(item, "kind") or "place").lower() in DUPLICATE_EXEMPT_KINDS:
        return True
    if _field(item, "attraction_id") or str(_field(item, "location_name") or "").strip():
        return False
    return is_slot_title(_field(item, "title"))


def _v5(days: list) -> Check:
    first_day: dict[str, object] = {}
    duplicates = 0
    for d in days:
        number = _field(d, "day")
        for item in _list(_field(d, "items")):
            if repeatable_slot(item):
                continue
            key = str(_field(item, "title") or "").strip().casefold()
            if not key:
                continue
            seen = first_day.setdefault(key, number)
            if seen != number:
                duplicates += 1
    return Check("V5", duplicates == 0, f"duplicates={duplicates}" if duplicates else "")


def check_plan(plan, *, expected_days: int | None) -> list[Check]:
    """Проверки плана из реестра app/eval/checks.py (source="plan", сейчас V1–V5) в порядке реестра.
    V1 пропускается, если ожидаемое число дней неизвестно (нет в брифе)."""
    from app.eval.checks import checks_by_source  # checks импортирует этот модуль — импорт здесь
    specs = checks_by_source("plan")
    try:
        days = _days(plan)
    except Exception:
        return [Check(cid, False, "error") for cid, _ in specs if cid != "V1"]
    expected = _int(expected_days)
    expected = expected if expected is not None and expected > 0 else None
    checks = []
    for cid, spec in specs:
        check = _safe(lambda spec=spec: spec.fn(days, expected), cid)
        if check is not None:
            checks.append(check)
    return checks


# ---------- V6: геопокрытие ----------

def _coord(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def check_geo(items: Iterable) -> tuple[Check, float | None]:
    """V6: доля мест (place/activity) с location_name и координатами. Мест нет — (pass, None)."""
    try:
        eligible = located = 0
        for item in _list(items):
            if str(_field(item, "kind") or "place").lower() not in GEO_KINDS:
                continue
            eligible += 1
            if (str(_field(item, "location_name") or "").strip()
                    and _coord(_field(item, "lat")) and _coord(_field(item, "lon"))):
                located += 1
        if not eligible:
            return Check("V6", True, "no_places"), None
        share = round(located / eligible, 4)
        return Check("V6", share >= GEO_PASS, f"located={located}/{eligible}"), share
    except Exception:
        return Check("V6", False, "error"), None


# ---------- V7: что поправил сервер после модели ----------

def check_agent_output(before, after, *, stage_in: str) -> list[Check]:
    """V7a этап, V7b один вопрос, V7c кнопки: сравнение AgentOutput до и после enforce_stages."""
    def v7a():
        b, a = _field(before, "stage"), _field(after, "stage")
        return Check("V7a", b == a, f"stage_in={stage_in} model={b} out={a}" if b != a else "")

    def v7b():
        return Check("V7b", _field(before, "reply") == _field(after, "reply"))

    def v7c():
        n_in, n_out = len(_list(_field(before, "quick_replies"))), len(_list(_field(after, "quick_replies")))
        return Check("V7c", n_in == n_out, f"in={n_in} out={n_out}" if n_in != n_out else "")

    return [_safe(v7a, "V7a"), _safe(v7b, "V7b"), _safe(v7c, "V7c")]


# ---------- V8: выдуманные id ----------

def _ids(rows) -> set[str]:
    out = set()
    for row in _list(rows):
        value = _field(row, "id")
        if value is not None:
            out.add(str(value))
    return out


def _unknown(chosen, known: set[str]) -> int:
    return len({str(i) for i in _list(chosen) if i is not None} - known)


def count_unknown_ids(output, hotel_search: dict | None, ticket_searches: dict, shown_tickets: dict) -> int:
    """V8: сколько id из hotel_ids/ticket_ids/ticket_choice_ids нет в выдаче поиска.

    hotel_ids — против отелей этого ответа (без поиска их некуда применить, все считаются чужими);
    ticket_ids — против билетов, найденных в этом ответе; ticket_choice_ids — против найденных сейчас
    и уже показанных раньше (meta["tickets"]). Повторы одного id считаются один раз.
    """
    try:
        hotels = _ids(_field(hotel_search, "hotels"))
        searched: set[str] = set()
        for found in (ticket_searches or {}).values() if isinstance(ticket_searches, Mapping) else ():
            searched |= _ids(_field(found, "items"))
        shown: set[str] = set()
        for block in (shown_tickets or {}).values() if isinstance(shown_tickets, Mapping) else ():
            shown |= _ids(_field(block, "items"))
        return (_unknown(_field(output, "hotel_ids"), hotels)
                + _unknown(_field(output, "ticket_ids"), searched)
                + _unknown(_field(output, "ticket_choice_ids"), searched | shown))
    except Exception:
        return 0


def as_flags(checks: Iterable[Check]) -> dict[str, bool]:
    """{"V1": True, ...} — для событий: только флаги, без detail."""
    try:
        return {c.id: bool(c.passed) for c in checks}
    except Exception:
        return {}
