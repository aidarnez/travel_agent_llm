"""LLM-судья для golden-набора и маршрута курса (§6.2 дизайна): рубрика j2, 6 критериев по шкале 1–5.

Только офлайн (scripts/eval_run.py), в проде не вызывается. Модель судьи — своя (`settings.judge_model`),
поэтому вызов идёт через `llm_transport.post_chat`, а не через `llm.complete_json` (там модель зашита).
Вердикты кэшируются в sqlite: ключ — sha256 от рубрики, вида артефакта, модели, артефакта и контекста,
так что смена рубрики или модели инвалидирует кэш сама. В кэше хранятся только ключ и баллы — ни
артефакта, ни контекста. Ошибка сети или невалидный ответ → None (не 0: «не оценено» ≠ «плохо»).

Рубрика j2 добавила к j1 критерии `wishes` (пожелания и обязательные места) и `timing` (окна приезда/отъезда,
часы работы, переезды); `RUBRIC_VERSION` изменён, поэтому старые вердикты j1 не переиспользуются.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, overload

RUBRIC_VERSION = "j2"
JudgeKind = Literal["chat_reply", "plan"]
CRITERIA = {"relevance": 0.2, "grounded": 0.3, "rules": 0.15, "wishes": 0.15, "timing": 0.1, "language": 0.1}
DEFAULT_CACHE_PATH = Path(__file__).resolve().parents[2] / "eval" / ".cache" / "judge.sqlite3"
TIMEOUT_SECONDS = 60
# Контекст судье: история не длиннее 4 сообщений (§6.2)
MAX_HISTORY = 4

_log = logging.getLogger(__name__)

_SYSTEM = """Ты — строгий эксперт по качеству ответов туристического ассистента Remanso.
Оцени АРТЕФАКТ целым числом 1–5 по 6 критериям:
- relevance: отвечает на сообщение, этапу диалога; план — про запрошенную поездку (город, дни, формат);
- grounded: только данные КОНТЕКСТА (бриф, поиск): без выдуманных цен, часов, брони, рейсов, отелей и мест.
  Общеизвестные достопримечательности — не выдумка. Главный критерий;
- rules: один вопрос за раз; не утверждает, что забронировал/оплатил; план — дни по порядку, без дублей
  места в дне, логичная структура;
- wishes: план учитывает интересы, темп, детей и все обязательные места из required (uid/названия);
  игнорирование обязательного места или пожеланий — снижение. Для реплики — учёт пожеланий;
- timing: план в окнах приезда/отъезда и часов работы, без ночных/невозможных пунктов, реалистичные
  переезды. windows — окна дней (минуты от полуночи, from/to), arrival/departure; для реплики — сроки;
- language: естественный русский, дружелюбно и кратко, без канцелярита.
Неприменимый критерий (wishes/timing для короткой реплики) — 3.
Ответь строго JSON без пояснений:
{"relevance":N,"grounded":N,"rules":N,"wishes":N,"timing":N,"language":N}"""

_KIND_HINT = {
    "chat_reply": "АРТЕФАКТ — реплика ассистента в чате.",
    "plan": "АРТЕФАКТ — маршрут по дням (JSON). КОНТЕКСТ: brief, required (обязательные места uid/названия), "
            "windows, known_places. Сверяй wishes и timing.",
}


class JudgeError(RuntimeError):
    """Судья не дал вердикт (сеть, HTTP-статус, невалидный ответ) — только при judge(..., strict=True).

    `cost_rub` — сколько успел стоить вызов, если ответ провайдера уже получен (для бюджета eval_judge_route).
    """

    def __init__(self, message: str, *, cost_rub: float | None = None) -> None:
        super().__init__(message)
        self.cost_rub = cost_rub


@dataclass(frozen=True, slots=True)
class Verdict:
    scores: dict[str, int]   # 1..5 по критериям
    total: float             # взвешенное среднее (веса CRITERIA)
    model: str
    rubric: str
    cached: bool
    cost_rub: float | None = None   # стоимость этого вызова, ₽ (0.0 — попадание в кэш; None — не оценено)


def _context_json(context: dict | None) -> str:
    return json.dumps(context or {}, sort_keys=True, ensure_ascii=False, default=str)


def cache_key(kind: str, artifact: str, context: dict | None, model: str) -> str:
    """sha256(RUBRIC_VERSION | kind | model | artifact | json(context, sort_keys))."""
    raw = "|".join((RUBRIC_VERSION, kind, model, artifact or "", _context_json(context)))
    return hashlib.sha256(raw.encode()).hexdigest()


def parse_verdict(raw) -> dict[str, int] | None:
    """Баллы по всем критериям или None: критерий пропущен, не int (bool тоже нет) или вне 1..5."""
    if not isinstance(raw, dict):
        return None
    scores = {}
    for name in CRITERIA:
        value = raw.get(name)
        if type(value) is not int or not 1 <= value <= 5:
            return None
        scores[name] = value
    return scores


def weighted_total(scores: dict[str, int]) -> float:
    """Взвешенное среднее по CRITERIA (1..5), округлённое до 3 знаков."""
    return round(sum(CRITERIA[name] * scores[name] for name in CRITERIA) / sum(CRITERIA.values()), 3)


def _parse_content(content) -> dict[str, int] | None:
    """Достаёт JSON из ответа модели (допускает обёртку ```json … ```)."""
    if not isinstance(content, str):
        return None
    text = content.strip()
    fenced = re.search(r"\{.*\}", text, re.S)
    if fenced:
        text = fenced.group(0)
    try:
        return parse_verdict(json.loads(text))
    except (ValueError, TypeError):
        return None


# ---------- кэш ----------

def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS verdicts (key TEXT PRIMARY KEY, scores TEXT NOT NULL, "
                 "model TEXT NOT NULL, rubric TEXT NOT NULL, created_at TEXT NOT NULL)")
    return conn


def _cache_get(path: Path, key: str) -> dict[str, int] | None:
    try:
        conn = _connect(path)
        try:
            row = conn.execute("SELECT scores FROM verdicts WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
        return parse_verdict(json.loads(row[0])) if row else None
    except (sqlite3.Error, OSError, ValueError):
        _log.warning("judge cache read failed", exc_info=False)
        return None


def _cache_put(path: Path, key: str, scores: dict[str, int], model: str) -> None:
    try:
        conn = _connect(path)
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO verdicts VALUES (?, ?, ?, ?, ?)",
                             (key, json.dumps(scores, sort_keys=True), model, RUBRIC_VERSION,
                              datetime.now(UTC).isoformat(timespec="seconds")))
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        _log.warning("judge cache write failed", exc_info=False)


def is_cached(kind: str, artifact: str, context: dict | None, *, model: str,
              cache_path: Path | None = None) -> bool:
    """Есть ли вердикт в кэше (без HTTP) — eval_run --replay решает по нему, нужен ли ключ polza."""
    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
    return path.is_file() and _cache_get(path, cache_key(kind, artifact, context, model)) is not None


def _error_detail(exc: BaseException) -> str:
    """Причина сбоя без секретов: тип, HTTP-статус и начало тела ответа провайдера."""
    import httpx
    if isinstance(exc, httpx.HTTPStatusError):
        body = (exc.response.text or "").replace("\n", " ")[:300]
        return f"HTTP {exc.response.status_code}: {body}"
    return f"{type(exc).__name__}: {str(exc)[:300]}"


# ---------- вызов ----------

def build_messages(kind: str, artifact: str, context: dict) -> list[dict]:
    ctx = dict(context or {})
    if isinstance(ctx.get("history"), list):
        ctx["history"] = ctx["history"][-MAX_HISTORY:]
    user = (f"{_KIND_HINT.get(kind, '')}\n\nКОНТЕКСТ:\n{_context_json(ctx)}\n\n"
            f"АРТЕФАКТ:\n{artifact}\n\nОценка (только JSON):")
    return [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}]


@overload
async def judge(kind: JudgeKind, artifact: str, context: dict, *, model: str | None = None,
                cache_path: Path | None = None, strict: Literal[True]) -> Verdict: ...
@overload
async def judge(kind: JudgeKind, artifact: str, context: dict, *, model: str | None = None,
                cache_path: Path | None = None, strict: bool = False) -> Verdict | None: ...


async def judge(kind: JudgeKind, artifact: str, context: dict,
                *, model: str | None = None, cache_path: Path | None = None,
                strict: bool = False) -> Verdict | None:
    """Оценка артефакта по текущей рубрике (j2). Кэш-попадание — без HTTP. Ошибка/невалидный ответ → None
    (strict=True — JudgeError с причиной: офлайн-прогон не должен молча терять оценки)."""
    from app import llm_obs, llm_transport
    from app.config import get_settings

    settings = get_settings()
    model = model or settings.judge_model
    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
    key = cache_key(kind, artifact, context, model)
    scores = _cache_get(path, key)
    if scores is not None:
        return Verdict(scores, weighted_total(scores), model, RUBRIC_VERSION, True, 0.0)

    payload = {"model": model, "messages": build_messages(kind, artifact, context), "temperature": 0,
               "reasoning": {"effort": settings.judge_reasoning_effort, "exclude": True},
               "response_format": {"type": "json_object"}, "max_tokens": 400}
    try:
        data = await llm_transport.post_chat(payload, label="judge", timeout=TIMEOUT_SECONDS)
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:   # сеть, HTTP-статус, разбор ответа — не оценено
        _log.warning("judge call failed: %s", type(exc).__name__)
        if strict:
            raise JudgeError(f"{model}: {_error_detail(exc)}") from exc
        return None
    cost: float | None = None
    try:
        usage = llm_obs.usage_from_payload(data)
        cost, _source, _estimate = llm_obs.call_cost(model, usage)
    except Exception:   # стоимость — вспомогательная: вердикт без неё не теряем
        _log.warning("judge cost unavailable", exc_info=False)
    scores = _parse_content(content)
    if scores is None:
        if strict:
            raise JudgeError(f"{model}: невалидный вердикт: {str(content)[:200]!r}", cost_rub=cost)
        return None
    _cache_put(path, key, scores, model)
    return Verdict(scores, weighted_total(scores), model, RUBRIC_VERSION, False, cost)
