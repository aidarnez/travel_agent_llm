"""Судья итогового маршрута (курс): контекст brief+required+windows, артефакт плана и цикл вердиктов.

Переиспользует `app.eval.judge` (kind="plan", рубрика j2) и его sqlite-кэш. Здесь — только чистые
сборщики контекста/артефакта и общий цикл оценки с бюджетом; сеть живёт внутри `judge.judge`.

- `brief_for_judge` — белый список полей брифа (destination, days, interests, pace, children и
  необязательные даты/транспорт), без служебных полей и секретов;
- `required_for_judge` — uid/названия обязательных мест из `expect.must_include`;
- `known_places` — названия мест из выдачи города (каталог + Photon-фикстура), чтобы судья `grounded`
  сверял план с реальными кандидатами, а не считал фикстурные заведения выдумкой;
- `window_context` / `window_context_for` — окна дней V11 (минуты от полуночи) + читаемые приезд/отъезд;
- `plan_artifact_from_trip` — нормализованный план по дням (время, длительность, kind, title, uid);
- `judge_targets` — последовательная оценка целей: кэш проверяется до вызова, фактическая стоимость
  берётся из `Verdict.cost_rub`; выход за бюджет останавливает цикл и не оценивает оставшиеся цели.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from app.eval.course import fmt_minutes

KIND = "plan"
SCHEMA = "eval_judge_route/1"
DEFAULT_MAX_COST_RUB = 3.0
BRIEF_FIELDS = ("destination", "days", "interests", "pace", "children")
BRIEF_OPTIONAL_FIELDS = ("origin", "transport", "travelers", "start_date", "end_date")
UID_KEYS = ("attraction_id", "hybrid_uid")
_EPS = 1e-9


@dataclass(frozen=True, slots=True)
class Target:
    """Одна цель судьи: сценарий, текст артефакта (план) и канонический контекст."""

    scenario: str
    artifact: str
    context: dict[str, Any]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _seq(value: Any) -> list[Any]:
    if value is None or isinstance(value, str | bytes | Mapping):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _positive_int(value: Any) -> int | None:
    number = _int(value, 0) if not isinstance(value, bool) else 0
    return number if number > 0 else None


def _interests(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in _seq(value) if str(item).strip()]


def known_places_for_judge(names: Any) -> list[str]:
    """Названия мест-кандидатов: строки/списки/словари → уникальный список без пустых, по алфавиту."""
    if names is None:
        return []
    if isinstance(names, str):
        raw = [names]
    else:
        raw = _seq(names)
    out = sorted({str(name).strip() for name in raw if name is not None and str(name).strip()},
                 key=str.casefold)
    return out


def brief_for_judge(brief: Any) -> dict[str, Any]:
    """Белый список полей брифа для судьи; пять основных ключей присутствуют всегда."""
    src = _mapping(brief)
    out: dict[str, Any] = {
        "destination": src.get("destination"),
        "days": src.get("days"),
        "interests": _interests(src.get("interests")),
        "pace": src.get("pace"),
        "children": src.get("children") or 0,
    }
    for key in BRIEF_OPTIONAL_FIELDS:
        if src.get(key) not in (None, "", []):
            out[key] = src[key]
    return out


def _item_data(item: Any) -> Mapping[str, Any]:
    """`data` пункта (TripItemOut) / `_agent_data` (PlanItem) или сам словарь."""
    if isinstance(item, Mapping):
        data = item.get("data")
        return data if isinstance(data, Mapping) else item
    data = getattr(item, "data", None)
    if isinstance(data, Mapping):
        return data
    agent = getattr(item, "_agent_data", None)
    return agent if isinstance(agent, Mapping) else {}


def _item_uid(item: Any) -> str | None:
    data = _item_data(item)
    for key in UID_KEYS:
        value = data.get(key)
        if value is not None and str(value):
            return str(value)
    for key in ("uid", "attraction_id", "hybrid_uid"):
        value = _field(item, key)
        if value is not None and str(value):
            return str(value)
    return None


def _clock(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return str(value.strftime("%H:%M"))
    text = str(value).strip()
    return text[:5] if len(text) >= 5 and text[2] == ":" else (text or None)


def _item_for_judge(item: Any) -> dict[str, Any]:
    data = _item_data(item)
    duration = data.get("duration_min")
    if duration is None:
        duration = _field(item, "duration_minutes")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        duration = None
    out: dict[str, Any] = {
        "time": _clock(_field(item, "start_time")),
        "duration_min": int(duration) if duration is not None else None,
        "kind": str(_field(item, "kind") or "place"),
        "title": str(_field(item, "title") or ""),
    }
    uid = _item_uid(item)
    if uid:
        out["uid"] = uid
    return out


def plan_artifact_from_trip(trip: Any) -> list[dict[str, Any]]:
    """Нормализованный план для судьи: дни → пункты (время, длительность, kind, title, uid).

    Понимает и ответ API (`TripDetail`: плоский `items` с `day`/`position`), и `TripPlan` агента
    (`days[].items`), и словари из JSON. Дни сортируются по номеру, пункты — по position (если есть).
    """
    by_day: dict[int, list[tuple[int, int, Any]]] = {}
    day_titles: dict[int, str] = {}
    raw_days = _seq(_field(trip, "days"))
    if raw_days:
        for day_index, day in enumerate(raw_days, 1):
            number = _positive_int(_field(day, "day")) or day_index
            title = _field(day, "title")
            if title:
                day_titles[number] = str(title)
            for item_index, item in enumerate(_seq(_field(day, "items"))):
                position = _field(item, "position")
                order = position if isinstance(position, int) and not isinstance(position, bool) else item_index
                by_day.setdefault(number, []).append((order, item_index, item))
    else:
        for item_index, item in enumerate(_seq(_field(trip, "items"))):
            number = _positive_int(_field(item, "day")) or 1
            position = _field(item, "position")
            order = position if isinstance(position, int) and not isinstance(position, bool) else item_index
            by_day.setdefault(number, []).append((order, item_index, item))
    out: list[dict[str, Any]] = []
    for number in sorted(by_day):
        entries = sorted(by_day[number], key=lambda entry: (entry[0], entry[1]))
        day_obj: dict[str, Any] = {"day": number}
        if day_titles.get(number):
            day_obj["title"] = day_titles[number]
        day_obj["items"] = [_item_for_judge(entry[2]) for entry in entries]
        out.append(day_obj)
    return out


def artifact_text(artifact: Any) -> str:
    """Текст артефакта для судьи: строка как есть, структура — компактный JSON (стабильно для кэша)."""
    if isinstance(artifact, str):
        return artifact
    return json.dumps(artifact, ensure_ascii=False, separators=(",", ":"))


def titles_from_artifact(artifact: Any) -> dict[str, str]:
    """uid → название по нормализованному плану (или принятому судьёй списку дней)."""
    out: dict[str, str] = {}
    for day in _seq(artifact):
        for item in _seq(_field(day, "items")):
            uid = _field(item, "uid") or _item_uid(item)
            title = _field(item, "title")
            if uid and title:
                out.setdefault(str(uid), str(title))
    return out


def compact_artifact(artifact: Any) -> list[dict[str, Any]]:
    """Компактный вид плана для судьи (экономия токенов): day/items с time, duration_min, title.

    uid, location_name и kind="place" опускаются: uid/названия обязательных мест остаются в `required`,
    а вид пункта по умолчанию place. Нестандартный kind (еда, прогулка) сохраняется.
    """
    out: list[dict[str, Any]] = []
    for index, day in enumerate(_seq(artifact), 1):
        entry: dict[str, Any] = {"day": _positive_int(_field(day, "day")) or index}
        if _field(day, "title"):
            entry["title"] = _field(day, "title")
        items: list[dict[str, Any]] = []
        for item in _seq(_field(day, "items")):
            row: dict[str, Any] = {"time": _field(item, "time"), "duration_min": _field(item, "duration_min"),
                                   "title": _field(item, "title")}
            kind = _field(item, "kind")
            if kind and kind != "place":
                row["kind"] = kind
            items.append(row)
        entry["items"] = items
        out.append(entry)
    return out


def required_for_judge(place_ids: Any, titles: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """`[{uid, title}]` в порядке place_ids, без дублей; title — из titles или None."""
    raw = [place_ids] if isinstance(place_ids, str) else _seq(place_ids)
    named = {str(key): str(value) for key, value in (titles or {}).items() if value is not None and str(value)}
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for value in raw:
        uid = str(value).strip() if value is not None else ""
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append({"uid": uid, "title": named.get(uid)})
    return out


def _normalize_required(required: Any) -> list[dict[str, Any]]:
    raw = [required] if isinstance(required, str | Mapping) else _seq(required)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, Mapping):
            value = entry.get("uid") or entry.get("id") or entry.get("attraction_id")
            title = entry.get("title") or entry.get("name")
        else:
            value, title = entry, None
        uid = str(value).strip() if value is not None else ""
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append({"uid": uid, "title": str(title) if title else None})
    return out


def _pairs(bounds: Any) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for pair in _seq(bounds):
        values = _seq(pair)
        if len(values) != 2:
            continue
        lo, hi = values
        if isinstance(lo, bool) or isinstance(hi, bool) or not isinstance(lo, int | float) \
                or not isinstance(hi, int | float):
            continue
        if 0 <= lo <= hi <= 1440:
            out.append((int(lo), int(hi)))
    return out


def window_context(bounds: Any = None, source: str = "нет") -> dict[str, Any]:
    """Окна судье: минуты от полуночи, читаемые границы и приезд/отъезд (начало/конец окон)."""
    pairs = _pairs(bounds)
    return {"source": source or "нет", "bounds": [[lo, hi] for lo, hi in pairs],
            "arrival": fmt_minutes(pairs[0][0]) if pairs else None,
            "departure": fmt_minutes(pairs[-1][1]) if pairs else None}


def window_context_for(brief: Any = None, *, plan_meta: Any = None, spec: Any = None,
                       days: int | None = None) -> dict[str, Any]:
    """Окна из expect.arrival_departure/meta плана (та же логика, что V11 в `course.resolve_windows`)."""
    from app.eval.course import resolve_windows
    meta = dict(_mapping(plan_meta))
    meta.setdefault("brief", dict(_mapping(brief)))
    day_count = _positive_int(days) or _positive_int(_mapping(brief).get("days"))
    try:
        bounds, source = resolve_windows(spec, meta, days=day_count)
    except (TypeError, ValueError):
        bounds, source = None, "нет"
    return window_context(bounds, source)


def plan_context(brief: Any = None, required: Any = None, windows: Any = None, *,
                 known_places: Any = None, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Канонический контекст судьи плана: brief + required + windows + known_places (+ дополнительные поля).

    `known_places` — названия мест, которые реально были в выдаче города (каталог, Photon): судья сверяет
    с ними `grounded` и не считает фикстурные заведения выдумкой.
    """
    ctx: dict[str, Any] = {
        "brief": brief_for_judge(brief),
        "required": _normalize_required(required),
        "windows": dict(windows) if isinstance(windows, Mapping) else window_context(windows),
        "known_places": known_places_for_judge(known_places),
    }
    if extra:
        ctx.update(extra)
    return ctx


def artifact_record(scenario_id: str, trip: Any, *, brief: Any = None, required_ids: Any = (),
                    titles: Mapping[str, str] | None = None, windows: Any = None,
                    known_places: Any = None) -> dict[str, Any]:
    """Запись artifacts.jsonl для сценария: id, компактный план и канонический контекст судьи."""
    full = plan_artifact_from_trip(trip)
    all_titles = titles_from_artifact(full)
    if titles:
        all_titles.update({str(key): str(value) for key, value in titles.items() if value})
    return {"id": str(scenario_id), "artifact": compact_artifact(full),
            "context": plan_context(brief, required_for_judge(required_ids, all_titles), windows,
                                    known_places=known_places)}


def target_from_record(record: Mapping[str, Any]) -> Target | None:
    """Target из записи artifacts.jsonl; None — у сценария нет финального плана/контекста."""
    artifact = record.get("artifact")
    context = record.get("context")
    if not artifact or not isinstance(context, Mapping):
        return None
    scenario = record.get("id") or record.get("scenario")
    if not scenario:
        return None
    return Target(str(scenario), artifact_text(artifact), dict(context))


def load_artifacts(path: Path) -> dict[str, dict[str, Any]]:
    """artifacts.jsonl → id → запись (битые строки и записи без id пропускаются; нет файла — {})."""
    out: dict[str, dict[str, Any]] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("id"):
            out[str(record["id"])] = record
    return out


# ---------- цикл оценки с бюджетом ----------

JudgeFn = Callable[..., Awaitable[Any]]
CachedFn = Callable[..., bool]


def _total_of(verdict: Any) -> Any:
    total = verdict.get("total") if isinstance(verdict, Mapping) else getattr(verdict, "total", None)
    return total if isinstance(total, int | float) and not isinstance(total, bool) else None


def _cost_of(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if value >= 0 else None


async def judge_targets(targets: Sequence[Target], *, model: str, cache_path: Path | None,
                        max_cost_rub: float = DEFAULT_MAX_COST_RUB,
                        judge_fn: JudgeFn | None = None,
                        is_cached_fn: CachedFn | None = None) -> dict[str, Any]:
    """Оценить цели по порядку с кэшем и бюджетом; вернуть eval_judge_route/1-сводку.

    Кэш проверяется до вызова: попадание не тратит бюджет. Стоимость нового вызова — `Verdict.cost_rub`
    (её пишет `judge`, провайдер отдаёт usage.cost_rub); неизвестная стоимость считается 0 и попадает в
    `unknown_cost_calls`. Если до вызова бюджет уже исчерпан — цель пропускается; если вызов вывел сумму
    за лимит — цикл останавливается и оставшиеся цели пропускаются (`budget_exceeded`, код 2 у CLI).
    Ошибка судьи по одной цели не останавливает остальные (ошибки — в `verdicts` и `errors`).
    """
    from app.eval import judge as J

    call: JudgeFn = judge_fn if judge_fn is not None else cast(JudgeFn, J.judge)
    check_cached: CachedFn = (is_cached_fn if is_cached_fn is not None
                              else cast(CachedFn, J.is_cached))
    entries: list[dict[str, Any]] = []
    spent = 0.0
    judge_calls = 0
    cache_hits = 0
    errors = 0
    unknown_cost_calls = 0
    budget_exceeded = False
    stop_reason: str | None = None

    def skipped(target: Target, reason: str) -> dict[str, Any]:
        return {"scenario": target.scenario, "status": "skipped", "reason": reason, "total": None,
                "scores": None, "cached": False, "cost_rub": 0.0, "error": None}

    for target in targets:
        if budget_exceeded:
            entries.append(skipped(target, stop_reason or "бюджет исчерпан"))
            continue
        cached_hit = False
        try:
            cached_hit = bool(check_cached(KIND, target.artifact, target.context, model=model,
                                           cache_path=cache_path))
        except Exception:   # кэш — оптимизация; его сбой не должен ломать оценку
            cached_hit = False
        if not cached_hit and spent + _EPS >= max_cost_rub:
            budget_exceeded = True
            stop_reason = (f"бюджет судьи исчерпан: потрачено {spent:.4f} ₽ из {max_cost_rub:g} ₽ "
                           f"до сценария {target.scenario}")
            entries.append(skipped(target, stop_reason))
            continue
        try:
            verdict = await call(KIND, target.artifact, target.context, model=model,
                                 cache_path=cache_path, strict=True)
        except Exception as exc:   # JudgeError и прочие сбои судьи — ошибка этого сценария
            errors += 1
            cost = _cost_of(getattr(exc, "cost_rub", None))
            if cost:
                spent = round(spent + cost, 8)
            entries.append({"scenario": target.scenario, "status": "error", "reason": None, "total": None,
                            "scores": None, "cached": False, "cost_rub": cost,
                            "error": f"{type(exc).__name__}: {str(exc)[:500]}"})
            if spent > max_cost_rub + _EPS:
                budget_exceeded = True
                stop_reason = (f"бюджет судьи превышен: потрачено {spent:.4f} ₽ > {max_cost_rub:g} ₽ "
                               f"(сценарий {target.scenario})")
            continue
        if verdict is None:
            errors += 1
            entries.append({"scenario": target.scenario, "status": "error", "reason": None, "total": None,
                            "scores": None, "cached": False, "cost_rub": None,
                            "error": "судья не дал вердикт"})
            continue
        cached = bool(getattr(verdict, "cached", False))
        cost = 0.0 if cached else _cost_of(getattr(verdict, "cost_rub", None))
        if cached:
            cache_hits += 1
        else:
            judge_calls += 1
            if cost is None:
                unknown_cost_calls += 1
            else:
                spent = round(spent + cost, 8)
        entries.append({"scenario": target.scenario, "status": "cached" if cached else "judged",
                        "reason": None, "total": _total_of(verdict),
                        "scores": dict(getattr(verdict, "scores", None) or {}), "cached": cached,
                        "cost_rub": cost, "error": None,
                        "model": getattr(verdict, "model", model),
                        "rubric": getattr(verdict, "rubric", J.RUBRIC_VERSION)})
        if spent > max_cost_rub + _EPS:
            budget_exceeded = True
            stop_reason = (f"бюджет судьи превышен: потрачено {spent:.4f} ₽ > {max_cost_rub:g} ₽ "
                           f"(сценарий {target.scenario})")

    totals = [float(entry["total"]) for entry in entries if _total_of(entry) is not None]
    mean = round(sum(totals) / len(totals), 4) if totals else None
    return {"schema": SCHEMA, "rubric": J.RUBRIC_VERSION, "judge_model": model,
            "route_judge_mean": mean, "scenarios": len(entries), "judged": len(totals),
            "verdicts": entries, "judge_calls": judge_calls, "cache_hits": cache_hits,
            "cost_rub": round(spent, 8), "unknown_cost_calls": unknown_cost_calls, "errors": errors,
            "budget_exceeded": budget_exceeded, "stop_reason": stop_reason,
            "max_cost_rub": max_cost_rub}
