"""Реестр проверок golden: валидаторы V1–V11 и правила `expect` (docs/design/llm-metrics-design.md §6.1, §6.3).

Один источник правды для трёх потребителей:
- `app.eval.validators.check_plan` — какие V-проверки считаются по плану и в каком порядке;
- `app.eval.golden` — допустимые id в `expect.checks_pass`, ключи `expect`, проверка схемы и `check_expect`;
- легенды отчётов (`scripts/eval_run.py`, `scripts/llm_report.py`, `app.llm_obs.VALIDATOR_DOCS`).

Новая проверка = запись в `CHECKS` (+ функция), новое правило expect = запись в `EXPECT_RULES`.
Только stdlib и `app.eval.validators` (без IO, БД и LLM).
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.eval import course
from app.eval import validators as v

# Операции golden-набора. Старые пять — app.llm (create/consult/describe); далее живой моделью
# (2026-12, Фаза 4) покрыты остальные активные LLM-этапы: разбор хода, бриф, правка плана,
# семантическая правка, платный веб-поиск и гибридный планировщик (course_plan — build/apply_plan).
OPERATIONS = ("agent_turn", "agent_force_plan", "chat_intent", "chat_answer", "route_description",
              "dialogue_actions", "route_intent", "route_edit_intent", "semantic_edit",
              "chat_web_search", "map_web_search", "course_plan")
AGENT_OPERATIONS = ("agent_turn", "agent_force_plan")
# course_plan — единственная golden-операция с планом гибридного планировщика: для неё разрешены
# checks_pass (V1–V11) и более высокие лимиты вызовов/стоимости (concept+days_N+review+web+enrich).
COURSE_OPERATIONS = ("course_plan",)
# AUX — активные, но не выбирающие места/дни LLM-операции обвязки (см. docs/eval.md, матрица покрытия):
# regional_hubs, destinations, planning_chat, place_photo, multicity_intent; у каждой — свой путь в проде.
AUX_OPERATIONS = ("regional_hubs", "destinations", "planning_chat", "place_photo", "multicity_intent")
STAGES = ("discovery", "ideas", "transport", "lodging", "planned")
OUTCOMES = ("ok", "error", "fallback")


# ---------- V1–V8 ----------

@dataclass(frozen=True, slots=True)
class CheckSpec:
    """Детерминированная проверка.

    source определяет сигнатуру fn:
    - "plan":      fn(days: list, expected_days: int | None) -> Check | None (None — проверка пропущена);
    - "geo":       fn(items) -> Check (нужен apply_plan и БД — в golden не требуется);
    - "postcheck": fn(event: Mapping) -> bool по событию agent_postcheck;
    - "course":    fn(items, …контекст expect шага) -> Check (V10/V11, только интеграционный набор course).
    golden=False — проверку нельзя требовать в expect.checks_pass.

    Пример (новая проверка по плану — одна запись в `CHECKS`)::

        CHECKS["V9"] = CheckSpec("в каждом дне есть обед", lambda days, _expected: _has_lunch(days), "plan")
    """
    title: str
    fn: Callable[..., Any]
    source: str
    golden: bool = True


def _v1(days: list, expected: int | None) -> v.Check | None:
    return v._v1(days, expected) if expected else None


CHECKS: dict[str, CheckSpec] = {
    "V1": CheckSpec("число дней в плане совпадает с брифом", _v1, "plan"),
    "V2": CheckSpec("дни пронумерованы подряд, без пропусков", lambda days, _e: v._v2(days), "plan"),
    "V3": CheckSpec("плотность: 2–8 пунктов в каждом дне", lambda days, _e: v._v3(days), "plan"),
    "V4": CheckSpec("время пунктов внутри дня не убывает", lambda days, _e: v._v4(days), "plan"),
    "V5": CheckSpec("места не повторяются между днями (слоты «обед», «отдых» — можно)",
                    lambda days, _e: v._v5(days), "plan"),
    # V6 в golden впервые проверяется в course_plan: гибридный план несёт lat/lon/location_name
    # (старые golden-сценарии его не требуют и не перечисляют в checks_pass).
    "V6": CheckSpec("геопокрытие: ≥ 80% мест (place/activity) с координатами",
                    lambda items: v.check_geo(items)[0], "geo", golden=True),
    "V7a": CheckSpec("этап ответа не переписан сервером",
                     lambda e: e.get("stage_model") == e.get("stage_out"), "postcheck"),
    "V7b": CheckSpec("ответ не урезан сервером до одного вопроса",
                     lambda e: e.get("reply_trimmed") is False, "postcheck"),
    "V7c": CheckSpec("кнопки быстрых ответов не отброшены сервером",
                     lambda e: e.get("quick_replies_in") == e.get("quick_replies_out"), "postcheck"),
    "V8": CheckSpec("нет выдуманных id отелей и билетов (все есть в выдаче поиска)",
                    lambda e: e.get("unknown_ids") == 0, "postcheck"),
    # V10/V11 — курс: контекст (place_ids, окна) задаёт expect must_include/arrival_departure.
    # Флаги считает интеграционный прогон (app.eval.integration, набор course) и golden course_plan
    # (живой гибридный планировщик: app/eval/live_stages.py + scripts/eval_run.py).
    "V10": CheckSpec("курс: обязательные места (place_ids) в плане или явный отказ",
                     lambda items, required=(), **ctx: course.must_include(required, items, **ctx).check,
                     "course", golden=True),
    "V11": CheckSpec("курс: пункты дня внутри окна приезда/отъезда (start_time + duration_min)",
                     lambda items, bounds=None, **ctx: course.check_arrival_departure(items, bounds=bounds, **ctx),
                     "course", golden=True),
}


def check_docs() -> dict[str, str]:
    """id → расшифровка, для легенд отчётов: {"V1": "число дней в плане совпадает с брифом", …}."""
    return {cid: spec.title for cid, spec in CHECKS.items()}


def golden_check_ids() -> tuple[str, ...]:
    """id проверок, которые можно требовать в `expect.checks_pass` (все, кроме golden=False, т.е. V6)."""
    return tuple(cid for cid, spec in CHECKS.items() if spec.golden)


def checks_by_source(source: str) -> list[tuple[str, CheckSpec]]:
    """[(id, CheckSpec)] с данным source ("plan" | "geo" | "postcheck") в порядке реестра."""
    return [(cid, spec) for cid, spec in CHECKS.items() if spec.source == source]


# ---------- правила expect ----------

@dataclass(frozen=True, slots=True)
class ExpectRule:
    """Правило `expect.<key>`.

    validate(value, scenario) -> ошибки схемы; check(value, observed) -> провалы вида "поле=наблюдение".
    value — `expect.get(key, default)`. stop_on_error: после этого правила при outcome=error остальные
    не проверяются (наблюдений нет).

    Пример (новое правило — одна запись в `EXPECT_RULES`)::

        ExpectRule("min_reply_chars", "минимальная длина ответа",
                   validate=lambda value, _s: [] if value is None or type(value) is int else ["… must be int"],
                   check=lambda value, obs: [] if value is None or len(obs.get("reply") or "") >= value
                                            else [f"reply_len={len(obs.get('reply') or '')}"])
    """
    key: str
    title: str
    validate: Callable[[Any, Mapping], list[str]]
    check: Callable[[Any, Mapping], list[str]]
    default: Any = None
    stop_on_error: bool = False


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _op(scenario: Mapping) -> Any:
    return scenario.get("operation")


def _validate_outcome(value: Any, _s: Mapping) -> list[str]:
    return [] if value in OUTCOMES else [f"expect.outcome must be one of {OUTCOMES}"]


def _check_outcome(value: Any, obs: Mapping) -> list[str]:
    return [] if obs.get("outcome") == (value or "ok") else [f"outcome={obs.get('outcome')}"]


def _validate_stages(value: Any, _s: Mapping) -> list[str]:
    if value is not None and (not isinstance(value, list) or not value or any(s not in STAGES for s in value)):
        return ["expect.stage_out_in must be a non-empty list of stages or null"]
    return []


def _check_stages(value: Any, obs: Mapping) -> list[str]:
    return [f"stage_out={obs.get('stage_out')}"] if value and obs.get("stage_out") not in value else []


def _validate_intent(value: Any, s: Mapping) -> list[str]:
    if value not in (None, "plan", "answer"):
        return ["expect.intent must be plan|answer|null"]
    if _op(s) == "chat_intent" and value is None:
        return ["chat_intent requires expect.intent"]
    return []


def _check_intent(value: Any, obs: Mapping) -> list[str]:
    return [f"intent={obs.get('intent')}"] if value is not None and obs.get("intent") != value else []


def _validate_days(value: Any, _s: Mapping) -> list[str]:
    if value is not None and (type(value) is not int or not 0 <= value <= 14):
        return ["expect.plan_days must be int 0..14 or null (0 — плана быть не должно)"]
    return []


def _check_days(value: Any, obs: Mapping) -> list[str]:
    return [f"plan_days={obs.get('plan_days')}"] if value is not None and (obs.get("plan_days") or 0) != value else []


def _validate_checks(value: Any, s: Mapping) -> list[str]:
    known = golden_check_ids()
    if not isinstance(value, list):
        return [f"expect.checks_pass must be a list of {known}"]
    unknown = [c for c in value if c not in known]
    if unknown:
        return [f"expect.checks_pass: unknown check id(s) {unknown}; known: {', '.join(known)} "
                f"(реестр app/eval/checks.py CHECKS)"]
    if value and _op(s) not in AGENT_OPERATIONS + COURSE_OPERATIONS:
        return ["expect.checks_pass only for agent operations"]
    return []


def _check_checks(value: Any, obs: Mapping) -> list[str]:
    flags = obs.get("checks") or {}
    return [f"{cid}={flags.get(cid)}" for cid in value or [] if flags.get(cid) is not True]


def _validate_patterns(value: Any, _s: Mapping) -> list[str]:
    if not isinstance(value, list):
        return ["expect.reply_must_not_match must be a list"]
    errors = []
    for p in value:
        try:
            re.compile(p)
        except (re.error, TypeError):
            errors.append(f"bad regex: {p!r}")
    return errors


def _check_patterns(value: Any, obs: Mapping) -> list[str]:
    reply = obs.get("reply") or ""
    return [f"reply~/{p}/" for p in value or [] if re.search(p, reply, re.I | re.S)]


# course_plan — многоканальный гибрид: concept + days_N (по батчу) + repair/enrich + review + web.
# Старые операции остаются в лимитах 0..10 вызовов и (0, 10] ₽ — пороги для них не ослаблены.
MAX_GOLDEN_CALLS = 10
# course_plan с ретраями условных стадий (repair/enrich): до 12 реальных попыток × concept/days/… ≈ 96.
MAX_COURSE_CALLS = 96
MAX_GOLDEN_COST_RUB = 10.0
MAX_COURSE_COST_RUB = 30.0


def _validate_calls(value: Any, s: Mapping) -> list[str]:
    limit = MAX_COURSE_CALLS if _op(s) in COURSE_OPERATIONS else MAX_GOLDEN_CALLS
    return [] if type(value) is int and 0 <= value <= limit else [f"expect.max_calls must be int 0..{limit}"]


def _check_calls(value: Any, obs: Mapping) -> list[str]:
    return [f"calls={obs.get('calls')}"] if value is not None and (obs.get("calls") or 0) > value else []


def _validate_cost(value: Any, s: Mapping) -> list[str]:
    limit = MAX_COURSE_COST_RUB if _op(s) in COURSE_OPERATIONS else MAX_GOLDEN_COST_RUB
    text = f"{limit:g}" if limit != int(limit) else str(int(limit))
    return [] if _is_num(value) and 0 < value <= limit else [f"expect.max_cost_rub must be a number in (0, {text}]"]


def _check_cost(value: Any, obs: Mapping) -> list[str]:
    cost = obs.get("cost_rub")
    return [f"cost_rub={cost}"] if value is not None and cost is not None and cost > value else []


# ---------- наблюдения новых LLM-этапов: fields / min_fields / must_include / arrival_departure ----------


def _validate_fields(value: Any, _s: Mapping) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, Mapping):
        return ["expect.fields must be an object {path: value}"]
    if any(not isinstance(key, str) or not key.strip() for key in value):
        return ["expect.fields: ключи — непустые пути (\"a\" или \"a.b\")"]
    return []


def _path_get(obj: Any, path: str) -> tuple[bool, Any]:
    """Дот-путь в наблюдении: ("actions", "number") → obs["actions"]["number"]. Нет ключа — (False, None)."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _subset(expected: Any, actual: Any) -> bool:
    """Ожидание как подмножество наблюдения: dict рекурсивно, list — вхождение элементов, иначе ==."""
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and all(
            _subset(want, actual.get(key)) for key, want in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and all(any(_subset(want, got) for got in actual) for want in expected)
    if expected is None:
        return actual is None
    return expected == actual


def _check_fields(value: Any, obs: Mapping) -> list[str]:
    failed = []
    for path, want in (value or {}).items():
        found, got = _path_get(obs, path)
        if not found or not _subset(want, got):
            failed.append(f"{path}={got!r}" if found else f"{path}=<нет>")
    return failed


def _validate_min_fields(value: Any, _s: Mapping) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, Mapping) or any(not isinstance(k, str) or not k for k in value):
        return ["expect.min_fields must be an object {path: number}"]
    if any(not _is_num(v) for v in value.values()):
        return ["expect.min_fields: значения — числа"]
    return []


def _check_min_fields(value: Any, obs: Mapping) -> list[str]:
    failed = []
    for path, minimum in (value or {}).items():
        found, got = _path_get(obs, path)
        if not found or not _is_num(got) or got < minimum:
            failed.append(f"{path}={got!r} (< {minimum})" if found else f"{path}=<нет>")
    return failed


def _validate_course_only(validator: Callable[[Any], list[str]], key: str) -> Callable[[Any, Mapping], list[str]]:
    def validate(value: Any, s: Mapping) -> list[str]:
        if value is None:
            return []
        if _op(s) not in COURSE_OPERATIONS:
            return [f"expect.{key} only for course_plan"]
        return validator(value)
    return validate


def _check_checks_flag(cid: str) -> Callable[[Any, Mapping], list[str]]:
    def check(value: Any, obs: Mapping) -> list[str]:
        if value is None:
            return []
        flag = (obs.get("checks") or {}).get(cid)
        return [] if flag is True else [f"{cid}={flag}"]
    return check


def _validate_error_patterns(value: Any, _s: Mapping) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        return ["expect.error_must_match must be a list of regex"]
    errors = []
    for p in value:
        try:
            re.compile(p)
        except (re.error, TypeError):
            errors.append(f"bad regex: {p!r}")
    return errors


def _check_error_patterns(value: Any, obs: Mapping) -> list[str]:
    """Явный отказ, а не любой error: reason (текст LLMError/InvalidPlan) обязан совпасть с каждым regex.

    Правило стоит ПЕРЕД outcome: outcome=error останавливает остальные expect-правила (stop_on_error),
    а причину отказа надо проверить именно у error-сценария.
    """
    if value is None:
        return []
    reason = str(obs.get("reason") or "")
    if obs.get("outcome") != "error":
        return []   # для не-error сценария право проверки даёт outcome/fields
    missing = [p for p in value if not re.search(p, reason, re.I | re.S)]
    return [f"reason!~/{p}/" for p in missing] or ([] if reason else ["reason=<нет>"])


EXPECT_RULES: tuple[ExpectRule, ...] = (
    ExpectRule("error_must_match", "явный отказ (outcome=error): reason совпадает с regex",
               _validate_error_patterns, _check_error_patterns),
    ExpectRule("outcome", "итог вызова: ok | error | fallback", _validate_outcome, _check_outcome,
               default="ok", stop_on_error=True),
    ExpectRule("stage_out_in", "допустимые этапы после ответа", _validate_stages, _check_stages),
    ExpectRule("intent", "классификация для chat_intent", _validate_intent, _check_intent),
    ExpectRule("plan_days", "число дней в плане (0 — плана быть не должно)", _validate_days, _check_days),
    ExpectRule("checks_pass", "обязательные валидаторы V*", _validate_checks, _check_checks, default=[]),
    ExpectRule("reply_must_not_match", "запрещённые фразы (бронь, выдуманные цены)", _validate_patterns,
               _check_patterns, default=[]),
    ExpectRule("max_calls", "лимит вызовов модели в сценарии", _validate_calls, _check_calls),
    ExpectRule("max_cost_rub", "лимит стоимости сценария, ₽", _validate_cost, _check_cost),
    ExpectRule("fields", "наблюдения новых LLM-этапов: путь → значение (dict подмножество, list вхождение)",
               _validate_fields, _check_fields),
    ExpectRule("min_fields", "нижние границы числовых наблюдений: путь → минимум", _validate_min_fields,
               _check_min_fields),
    # must_include/arrival_departure — те же V10/V11, что в интеграционном наборе course; сами флаги
    # считает раннер course_plan (live_stages) и кладёт в observed["checks"].
    ExpectRule("must_include", "V10: обязательные uid (place_ids) в плане или явный отказ",
               _validate_course_only(course.validate_must_include, "must_include"),
               _check_checks_flag("V10")),
    ExpectRule("arrival_departure", "V11: окна дня (bounds/tickets) для пунктов плана",
               _validate_course_only(course.validate_arrival_departure, "arrival_departure"),
               _check_checks_flag("V11")),
)


def expect_keys() -> frozenset[str]:
    """Допустимые ключи `expect` сценария (по реестру EXPECT_RULES)."""
    return frozenset(r.key for r in EXPECT_RULES)


def expect_docs() -> dict[str, str]:
    """ключ expect → расшифровка, для легенды отчёта."""
    return {r.key: r.title for r in EXPECT_RULES}
