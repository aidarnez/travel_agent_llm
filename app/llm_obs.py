"""Учёт вызовов LLM: usage, стоимость, операции, отпечаток конфигурации. Не бросает исключений наружу.

Стоимость (docs/design/llm-metrics-design.md §5, §12):
- основной источник — `usage.cost_rub` (или `usage.cost`) от polza, уже в рублях и уже с веб-поиском;
- запасной — таблица цен `llm_prices.json` (scripts/llm_prices.py) или `LLM_PRICE_OVERRIDES`;
- `cached_tokens` входят в `prompt_tokens`, `reasoning_tokens` — в `completion_tokens`, повторно не считаем.
Тексты промптов и ответов сюда не попадают — только числа, метки и хэши.
"""
import asyncio
import contextvars
import hashlib
import json
import logging
import math
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from app.eval.checks import check_docs as _check_docs  # только stdlib внутри

_log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
OPERATIONS: frozenset[str] = frozenset({
    "agent_turn", "agent_force_plan", "chat_intent", "chat_answer", "chat_web_search",
    "map_web_search", "route_intent", "route_description", "route_edit_intent", "regional_hubs",
    "destinations", "planning_chat", "place_photo", "judge", "city_cover_svg",
})
# Метки v1: этап воронки вместо операции (agent.py до Ф1)
_V1_STAGE_LABELS = frozenset({"discovery", "ideas", "transport", "lodging"})
AMBIGUOUS_V1_OPERATION = "agent_turn_or_force"

# Расшифровка детерминированных валидаторов — из реестра app/eval/checks.py, одна на оба отчёта:
# scripts/llm_report.py (V1–V6 в «Структуре плана») и scripts/eval_run.py (V1–V8 в легенде).
VALIDATOR_DOCS: dict[str, str] = _check_docs()

_PRICE_FIELDS = ("input_per_m", "output_per_m", "cached_per_m", "web_search", "request")


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None       # ⊂ output_tokens
    cached_tokens: int | None = None          # ⊂ input_tokens
    cache_write_tokens: int | None = None     # ⊂ input_tokens, цена — как у входа
    web_search_requests: int | None = None
    provider_cost: float | None = None        # usage.cost_rub / usage.cost, ₽, уже с веб-поиском


@dataclass(frozen=True, slots=True)
class Price:                                  # всё в ₽; токены — за 1 млн
    input_per_m: float
    output_per_m: float
    cached_per_m: float | None = None
    web_search: float | None = None           # за один web_search_request
    request: float | None = None              # фиксированная плата за запрос, если есть


# ---------- разбор usage ----------

def _int(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _money(value) -> float | None:
    """Деньги от провайдера: только int|float (не bool), конечное, ≥ 0."""
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def _get(obj, key):
    """Поле из dict, атрибута или model_extra (поля polza, которых нет в типах openai)."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    value = getattr(obj, key, None)
    if value is None:
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            value = extra.get(key)
    return value


def _usage(u) -> Usage:
    if u is None:
        return Usage()
    prompt = _get(u, "prompt_tokens_details")
    completion = _get(u, "completion_tokens_details")
    tools = _get(u, "server_tool_use")
    cost = _money(_get(u, "cost_rub"))
    if cost is None:
        cost = _money(_get(u, "cost"))
    return Usage(
        input_tokens=_int(_get(u, "prompt_tokens")),
        output_tokens=_int(_get(u, "completion_tokens")),
        reasoning_tokens=_int(_get(completion, "reasoning_tokens")),
        cached_tokens=_int(_get(prompt, "cached_tokens")),
        cache_write_tokens=_int(_get(prompt, "cache_write_tokens")),
        web_search_requests=_int(_get(tools, "web_search_requests")),
        provider_cost=cost,
    )


def usage_from_openai(usage: object | None) -> Usage:
    """Объект openai CompletionUsage (+ model_extra с полями polza)."""
    try:
        return _usage(usage)
    except Exception:
        return Usage()


def usage_from_payload(payload: dict) -> Usage:
    """Сырой JSON ответа polza (httpx-пути)."""
    try:
        return _usage(payload.get("usage") if isinstance(payload, dict) else None)
    except Exception:
        return Usage()


# ---------- таблица цен ----------

def _settings():
    try:
        from app.config import get_settings
        return get_settings()
    except Exception:
        return None


def _price_number(value) -> float | None:
    """Цена из файла или каталога: число или строка ("17.98200000"); иначе None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def parse_price(raw) -> Price | None:
    """Price из словаря формата llm_prices.json; без входной или выходной цены — None."""
    if not isinstance(raw, dict):
        return None
    values = {k: _price_number(raw.get(k)) for k in _PRICE_FIELDS}
    if values["input_per_m"] is None or values["output_per_m"] is None:
        return None
    return Price(input_per_m=values["input_per_m"], output_per_m=values["output_per_m"],
                 cached_per_m=values["cached_per_m"], web_search=values["web_search"], request=values["request"])


def _prices_path() -> Path:
    settings = _settings()
    configured = getattr(settings, "llm_prices_path", "") or ""
    if configured:
        return Path(configured)
    return Path(os.getenv("PERF_LOG_DIR", "/app/logs")) / "llm_prices.json"


_prices_cache: dict[str, tuple[float, dict[str, Price]]] = {}


def load_prices(path: Path | None = None) -> dict[str, Price]:
    """Цены из llm_prices.json (кэш по mtime). Неизвестные ключи и модели без цены пропускаются."""
    try:
        path = Path(path) if path else _prices_path()
        mtime = path.stat().st_mtime
    except Exception:
        return {}
    cached = _prices_cache.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    prices: dict[str, Price] = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        models = data.get("models") if isinstance(data, dict) else None
        for model, raw in (models or {}).items():
            price = parse_price(raw)
            if isinstance(model, str) and price:
                prices[model] = price
    except Exception:
        _log.warning("llm prices file unreadable: %s", path)
        prices = {}
    _prices_cache[str(path)] = (mtime, prices)
    return prices


def price_for(model: str) -> tuple[Price | None, str]:
    """(цена, "override"|"table"|"unknown"). Переопределение из настроек важнее файла."""
    try:
        overrides = getattr(_settings(), "llm_price_overrides", None) or {}
        price = parse_price(overrides.get(model)) if isinstance(overrides, dict) else None
        if price:
            return price, "override"
        price = load_prices().get(model)
        if price:
            return price, "table"
    except Exception:
        pass
    return None, "unknown"


def estimate_cost(usage: Usage, price: Price) -> float:
    """Оценка по таблице, ₽. Чистая функция, формула §5.

    cache_write_tokens отдельно не прибавляются: они внутри input_tokens и идут по цене входа.
    """
    inp = usage.input_tokens or 0
    cached = min(usage.cached_tokens or 0, inp)
    cost = (max(inp - cached, 0) * price.input_per_m
            + cached * (price.cached_per_m if price.cached_per_m is not None else price.input_per_m)
            + (usage.output_tokens or 0) * price.output_per_m) / 1e6
    cost += (usage.web_search_requests or 0) * (price.web_search or 0)
    cost += price.request or 0
    return cost


def call_cost(model: str, usage: Usage) -> tuple[float | None, str, float | None]:
    """(cost_rub, cost_source, cost_est_rub). Цена провайдера первична; оценка пишется всегда, когда есть цена."""
    price, source = price_for(model)
    estimate = round(estimate_cost(usage, price), 8) if price else None
    if usage.provider_cost is not None:
        # Веб-поиск уже включён в cost_rub провайдера — ничего не добавляем
        return round(usage.provider_cost, 8), "provider", estimate
    if price is None:
        return None, "unknown", None
    return estimate, source, estimate


def _search_unpriced(model: str, usage: Usage) -> bool:
    if not usage.web_search_requests:
        return False
    price, _ = price_for(model)
    return price is not None and price.web_search is None


# ---------- операции и отпечаток ----------

def operation_for(label: str) -> str:
    """Операция по метке вызова. Метки v1 (этапы) приводятся к agent_turn; `planned` неразделим."""
    if not label:
        return "unknown"
    if label in OPERATIONS:
        return label
    if label in _V1_STAGE_LABELS:
        return "agent_turn"
    if label == "planned":
        return AMBIGUOUS_V1_OPERATION
    return label


_prompt_hashes: dict[str, str] = {}


def register_prompt(operation: str, *parts: str) -> str:
    """Хэш статического шаблона промпта операции (sha256[:12]); вызывается на уровне модуля."""
    digest = hashlib.sha256("\x00".join(str(p) for p in parts).encode()).hexdigest()[:12]
    _prompt_hashes[operation] = digest
    return digest


# Настройки, от которых зависят ответы и цена; секреты сюда не входят
_FINGERPRINT_KEYS = (
    "llm_model", "llm_temperature", "llm_reasoning_chat", "llm_reasoning_plan", "llm_reasoning_search",
    "llm_max_tokens_chat", "llm_provider_sort", "llm_provider_ignore", "chat_history_limit",
    "chat_history_limit_dialog", "places_web_search_model", "chat_web_search_model",
)


@lru_cache(maxsize=1)
def runtime_fingerprint() -> dict[str, str]:
    """{"git_sha", "config_hash"} — один раз на процесс."""
    settings = _settings()
    git_sha = str(getattr(settings, "git_sha", "") or os.getenv("GIT_SHA") or "unknown")
    config = {k: getattr(settings, k, None) for k in _FINGERPRINT_KEYS}
    digest = hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()[:12]
    return {"git_sha": git_sha, "config_hash": digest}


def call_fields(model: str, usage: Usage, *, label: str, transport: str) -> dict:
    """Поля для trace.update() внутри perf.span("llm_call"). При любой ошибке — {}."""
    try:
        operation = operation_for(label)
        cost, source, estimate = call_cost(model, usage)
        fields = {
            "operation": operation,
            "transport": transport,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cached_tokens": usage.cached_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "web_search_requests": usage.web_search_requests,
            "cost_rub": cost,
            "cost_source": source,
            "cost_est_rub": estimate,
            "prompt_hash": _prompt_hashes.get(operation),
            **runtime_fingerprint(),
        }
        if source in ("table", "override") and _search_unpriced(model, usage):
            fields["cost_partial"] = True
        return fields
    except Exception:
        return {}


def failed_call_fields(label: str, transport: str) -> dict:
    """Поля для вызова без usage (ошибка, отмена): стоимость неизвестна."""
    try:
        return {"operation": operation_for(label), "transport": transport,
                "cost_rub": None, "cost_source": "unknown", **runtime_fingerprint()}
    except Exception:
        return {}


class OperationTrace:
    """Счётчики одной операции (complete_json или post_chat)."""
    __slots__ = ("label", "operation", "fields", "calls", "tool_rounds", "json_retries", "retries",
                 "cost_rub", "cost_unknown_calls", "outcome", "started")

    def __init__(self, label: str, **fields):
        self.label = label
        self.operation = operation_for(label)
        self.fields = fields
        self.calls = 0
        self.tool_rounds = 0
        self.json_retries = 0
        self.retries = 0
        self.cost_rub = 0.0
        self.cost_unknown_calls = 0
        self.outcome: str | None = None
        self.started = time.monotonic()

    def add_call(self, fields: dict) -> None:
        try:
            self.calls += 1
            cost = fields.get("cost_rub")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                self.cost_rub += cost
            else:
                self.cost_unknown_calls += 1
        except Exception:
            pass

    def record(self) -> dict:
        return {"operation": self.operation, "label": self.label, "calls": self.calls,
                "tool_rounds": self.tool_rounds, "json_retries": self.json_retries,
                "retries": self.retries, "outcome": self.outcome or "ok",
                "cost_rub": round(self.cost_rub, 8) if self.calls > self.cost_unknown_calls else None,
                "cost_unknown_calls": self.cost_unknown_calls,
                "duration_ms": round((time.monotonic() - self.started) * 1000, 2), **self.fields}


_current: contextvars.ContextVar[OperationTrace | None] = contextvars.ContextVar("llm_operation", default=None)


def current_operation() -> OperationTrace | None:
    return _current.get()


def add_call(fields: dict) -> None:
    """Учесть попытку вызова в текущей операции (вызывается из finally транспорта)."""
    op = _current.get()
    if op is not None:
        op.add_call(fields)


def note_retry() -> None:
    """Повтор из-за отклонённого параметра (BadRequest) внутри текущей операции."""
    op = _current.get()
    if op is not None:
        op.retries += 1


def _outcome_for(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if type(exc).__name__ == "LLMError":
        return "llm_error"
    return "error"


def _emit(name: str, **fields) -> None:
    try:
        from app import perf
        perf.event(name, **fields)
    except Exception:
        pass


@contextmanager
def operation(label: str, **fields) -> Iterator[OperationTrace]:
    """Ставит текущую операцию; на выходе пишет llm_operation_completed. Исключения не глотает."""
    op = OperationTrace(label, **fields)
    token = _current.set(op)
    try:
        yield op
    except BaseException as exc:
        if op.outcome is None:
            op.outcome = _outcome_for(exc)
        raise
    finally:
        try:
            _current.reset(token)
        except Exception:
            pass
        try:
            _emit("llm_operation_completed", **op.record())
        except Exception:
            pass


# ---------- качество (события Ф2; здесь только запись чисел) ----------

def record_agent_postcheck(stage: str, before, after, unknown_ids: int, *, forced_plan: bool) -> None:
    try:
        _emit("agent_postcheck", stage=stage,
              stage_model=getattr(before, "stage", None), stage_out=getattr(after, "stage", None),
              reply_trimmed=getattr(before, "reply", None) != getattr(after, "reply", None),
              quick_replies_in=len(getattr(before, "quick_replies", None) or []),
              quick_replies_out=len(getattr(after, "quick_replies", None) or []),
              unknown_ids=unknown_ids, forced_plan=forced_plan)
    except Exception:
        pass


def record_trip_planned(trip_id: int, plan, items: Sequence, *, route_source: str | None,
                        expected_days: int | None, first: bool) -> None:
    """trip_planned: размер плана, флаги V1–V6 и геопокрытие. Названия мест в событие не попадают."""
    try:
        from app.eval.validators import as_flags, check_geo, check_plan
        expected = expected_days if type(expected_days) is int and expected_days > 0 else None
        items = list(items or [])
        checks = check_plan(plan, expected_days=expected)
        geo_check, geo_coverage = check_geo(items)
        if geo_coverage is not None:      # мест на карте нет — V6 не оцениваем
            checks.append(geo_check)
        days = getattr(plan, "days", None) or []
        _emit("trip_planned", trip_id=trip_id, route_source=route_source, first=bool(first),
              expected_days=expected, days=len(days), items=len(items),
              checks=as_flags(checks), geo_coverage=geo_coverage)
    except Exception:
        pass


FIRST_PLAN_KEY = "_first_plan_at"


def claim_first_plan(trip) -> bool:
    """Первый ли это сгенерированный маршрут поездки (C4/P1).

    Признак — метка `trip.meta["_first_plan_at"]`, а не `status`: ручная правка тоже переводит поездку
    в `planned`, но маршрутом не считается и `first` не занимает. Если метки нет — ставит её (ISO, UTC)
    и возвращает True. Вызывать до `session.commit()`, само событие — после успешного commit."""
    meta = trip.meta or {}
    if meta.get(FIRST_PLAN_KEY):
        return False
    trip.meta = {**meta, FIRST_PLAN_KEY: datetime.now(UTC).isoformat(timespec="seconds")}
    return True


TRIP_ENTRIES = frozenset({"chat", "prepare"})


def record_trip_created(trip_id: int, *, entry: str) -> None:
    """trip_created: начало воронки (P1). entry: chat | prepare."""
    try:
        _emit("trip_created", trip_id=trip_id, entry=entry if entry in TRIP_ENTRIES else "unknown")
    except Exception:
        pass


WEB_RESULT_STATUSES = frozenset({"ok", "no_reply", "error"})


def record_web_search_result(*, cards_proposed: int, cards_verified: int, status: str) -> None:
    """chat_web_search_result: сколько мест предложила модель и сколько подтвердилось на карте (Q8)."""
    try:
        _emit("chat_web_search_result", cards_proposed=max(int(cards_proposed), 0),
              cards_verified=max(int(cards_verified), 0),
              status=status if status in WEB_RESULT_STATUSES else "error")
    except Exception:
        pass
