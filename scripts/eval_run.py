#!/usr/bin/env python
"""Прогон golden-набора (§6.3 дизайна): G1 pass rate, G2 балл судьи с 95% бутстреп-CI, G3 стоимость.

    python scripts/eval_run.py --suite all|<operation>|regressions [--repeats 1] [--baseline eval/baselines/<slug>.json]
                               [--format all|md|json|html] [--model <id>] [--out-dir eval/runs] [--write-baseline]

Подробно — docs/eval.md. Коротко:

- --suite regressions — все golden-сценарии с непустым `regression` (id инцидента R1…R10,
  app/eval/regressions.py); в отчёте — раздел «Регрессии из инцидентов» (report["regressions"]).
- Каждый прогон пишет события в eval/runs/<run_id>/ (PERF_LOG_DIR задаёт `configure_run` до импорта app),
  всё под perf.scope(run_id=…); в каталог прогона кладутся report.json, report.md и report.html
  (рендереры app/eval/renderers; --format выбирает, что печатать в stdout, all — markdown).
- Метрики — реестр app/eval/metrics.py (METRICS), проверки golden — app/eval/checks.py. report.json:
  schema eval_run/2 — старые ключи metrics (как в eval_run/1) + metric_values и metric_docs из реестра;
  контракт — app/eval/report.schema.json, проверяется перед записью (app/eval/contract.py).
- agent_turn/agent_force_plan — app.agent.run_agent с транзиентными User/Trip (без БД) и поиском из фикстур
  (`Fixtures.search` передаётся в run_agent(search=)); chat_intent — chat_intent; chat_answer —
  answer_question (веб-поиск выключен, геокодинг — `Fixtures.place_lookup`); route_description — describe_plan.
  Реальные Туту/геокодинг не вызываются: зависимости передаются явно, URL Туту в прогоне — заглушка.
- Фаза 4 (живой golden): кроме пяти старых операций app.llm есть операции с реальной моделью
  dialogue_actions (app.turn.interpret), route_intent (LLM-ветка resolve_brief), route_edit_intent
  (try_route_edit), semantic_edit (propose), chat_web_search/map_web_search (настоящий polza/web) и
  course_plan — гибридный планировщик chat_plan.build (V1–V11, судья j2 kind=plan, артефакты/replay).
  Handlers — app/eval/live_stages.py; стоимость гибрида (concept/days_N/repair/enrich/review/web)
  пишется событиями llm_call_completed через обёртку provider.Client.request и входит в cost_rub,
  бюджет и G3. Живым DB-операциям (course_plan/route_intent/route_edit_intent/semantic_edit) нужна
  тестовая Postgres: --db-url или POSTGRES_*/DATABASE_URL (alembic + каталог из интеграционной
  фикстуры, после прогона очищается). --replay БД, сеть и модель не требует: 0 ₽ по артефактам и
  кэшу судьи. Бюджет живого golden Фазы 4 — ≤ 30 ₽ (--max-cost-rub 30), см. docs/eval.md.
- Без --baseline (или с --write-baseline) итог сохраняется как eval/baselines/<slug модели>.json
  (--no-baseline — не сохранять: так прогоняет модели scripts/eval_compare.py --run);
  с --baseline — сравнение по 95% CI (а не по точке), Δ pass rate, Δ стоимости, Δ ошибок.
- Бюджет прогона: ≤ 320 вызовов модели и ≤ 60 ₽ (по cost_rub событий llm_call_completed, судья включён;
  для живого golden Фазы 4 — --max-cost-rub 30). Фаза 4 добавила 20 сценариев и реальные ретраи
  repair/enrich (до 12 попыток), поэтому лимит вызовов поднят 80→320; денежный порог и старые лимиты
  сценариев не ослаблены.
  Перед каждым сценарием проверяется, что его лимиты (expect.max_calls, max_cost_rub, +1 вызов судьи)
  влезают в остаток; иначе прогон останавливается с причиной, baseline не пишется.
- Температура кандидата по умолчанию 0 (--temperature). Ответы каждого прогона пишутся в
  eval/runs/<run_id>/artifacts.jsonl; `--replay <каталог>` пересчитывает expect, V5 и судью по ним без
  вызова кандидата — с тёплым кэшем судьи это 0 вызовов модели и 0 ₽. Сценарии набора, которых нет в
  артефактах (прогон старше набора), пропускаются: предупреждение, в метрики не входят;
  `--require-all-scenarios` — вместо этого ошибка (код 2).
- POLZA_API_KEY нужен только для реальных вызовов: обычный прогон требует его сразу, `--replay` — только
  если часть вердиктов судьи не в кэше (иначе replay работает офлайн без ключа).
- Сбой судьи (HTTP, невалидный вердикт) не глотается: причина печатается, попадает в предупреждения
  отчёта, baseline при этом не пишется (код 4).

Коды выхода: 0 — прогон завершён; 2 — ошибка конфигурации/аргументов (в т.ч. нет ключа, когда он нужен);
3 — остановлен по бюджету; 4 — судья не оценил часть сценариев; 5 — report.json нарушает контракт
(файлы всё равно записаны, baseline — нет).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:   # только для аннотаций: app импортируется после configure_run (см. main)
    from app.eval.fixtures import Fixtures
    from app.eval.judge import JudgeKind, Verdict

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "eval"
# Фаза 4: в all входят 12 операций (старые ~45 вызовов кандидата + живые LLM-этапы и судья) → 80 мало.
# course_plan.repair/enrich делают до 12 реальных попыток условной стадии (каждая — concept+days+…),
# поэтому лимит вызовов 320. Денежный предел (60 ₽; живой прогон Фазы 4 — ≤30 ₽ через --max-cost-rub)
# не изменился.
MAX_CALLS = 320
MAX_COST_RUB = 60.0
SUITES = ("all", "agent_turn", "agent_force_plan", "chat_intent", "chat_answer", "route_description",
          "dialogue_actions", "route_intent", "route_edit_intent", "semantic_edit",
          "chat_web_search", "map_web_search", "course_plan", "regressions")
# Живые golden-операции Фазы 4 (app/eval/live_stages.py): реальная модель; канонических ответов нет.
LIVE_OPERATIONS = ("dialogue_actions", "route_intent", "route_edit_intent", "semantic_edit",
                   "chat_web_search", "map_web_search", "course_plan")
# Им нужна тестовая БД (каталог public.attractions и/или сохранённая поездка). --replay её не требует.
DB_OPERATIONS = frozenset({"route_intent", "route_edit_intent", "semantic_edit", "course_plan"})
REPORT_SCHEMA = "eval_run/2"
BASELINE_SCHEMAS = ("eval_run/1", "eval_run/2")   # eval_run/1 — без metric_values, сравнивается по старым ключам
REPLAY_JUDGE_CACHE = "judge-cache.sqlite3"   # кэш вердиктов в каталоге прогона (берётся в --replay по умолчанию)
EXIT_OK, EXIT_CONFIG, EXIT_BUDGET, EXIT_JUDGE, EXIT_CONTRACT = 0, 2, 3, 4, 5
# Туту в прогоне не нужен (поиск — фикстуры): URL-заглушка, чтобы случайный вызов мимо фикстур упал сразу
FORBIDDEN_TUTU_URL = "http://127.0.0.1:9/eval-run-has-no-tutu"


class ConfigError(Exception):
    """Ошибка аргументов/окружения прогона: печатается в stderr, код выхода 2."""


def slug(model: str) -> str:
    """Имя файла baseline по id модели: "qwen/qwen3.8-flash" → "qwen-qwen3.8-flash"."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", model).strip("-")


def formats() -> tuple[str, ...]:
    """Значения --format: зарегистрированные рендереры (app/eval/renderers) + "all"."""
    from app.eval.renderers import RENDERERS
    return (*RENDERERS, "all")


# ---------- события и артефакты прогона ----------

def read_events(run_dir: Path) -> list[dict]:
    """События perf (agent_*.jsonl) каталога прогона; битые строки пропускаются."""
    out = []
    for path in sorted(run_dir.glob("agent_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def load_artifacts(run_dir: Path) -> dict[str, dict]:
    """artifacts.jsonl прошлого прогона: request_id → запись `Runner.execute()`."""
    out = {}
    for line in (Path(run_dir) / "artifacts.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        out[record["request_id"]] = record
    return out


def replay_plan_days(observed: Mapping[str, Any], judged: Any) -> list | None:
    """План из артефакта: observed["plan"] (полный), иначе дни из judged-текста «…Маршрут:\\n[json]»."""
    if observed.get("plan"):
        return observed["plan"]
    if not judged or judged[0] != "plan" or not judged[1]:
        return None
    _, sep, tail = str(judged[1]).rpartition("\n\nМаршрут:\n")
    try:
        days = json.loads(tail) if sep else None
    except ValueError:
        return None
    return days if isinstance(days, list) else None


def recheck_v5(observed: dict, judged: Any) -> dict:
    """Replay: V5 пересчитывается текущим валидатором по сохранённому плану, остальные флаги — как были.

    В старых артефактах (без observed.plan) у пунктов нет location_name/attraction_id: повторы, пережившие
    нормализацию, — это как раз пункты без них, поэтому для V5 этого достаточно. Исходный словарь не меняется.
    """
    from app.eval.validators import as_flags, check_plan
    if "V5" not in (observed.get("checks") or {}):
        return observed
    days = replay_plan_days(observed, judged)
    if days is None:
        return observed
    v5 = as_flags(check_plan({"days": days}, expected_days=None))["V5"]
    return {**observed, "checks": {**observed["checks"], "V5": v5}}


def pending_judge_verdicts(scenarios: list[dict], artifacts: Mapping[str, dict], repeats: int, *, model: str,
                           cache_path: Path | None) -> int:
    """Сколько вердиктов судьи replay не найдёт в кэше (столько реальных вызовов ему понадобится)."""
    from app.eval import judge
    pending = 0
    for s in scenarios:
        if not s.get("judge"):
            continue
        for rep in range(repeats):
            record = artifacts.get(f"{s['id']}#{rep}") or {}
            judged = record.get("judged")
            if judged and judged[1] and not judge.is_cached(judged[0], judged[1], record.get("context"),
                                                            model=model, cache_path=cache_path):
                pending += 1
    return pending


# ---------- зависимости раннера ----------

@dataclass(frozen=True, slots=True)
class Budget:
    """Лимиты прогона: вызовы модели (кандидат + судья) и рубли. `stop_reason` — до запуска сценария."""
    max_calls: int = MAX_CALLS
    max_cost_rub: float = MAX_COST_RUB

    def stop_reason(self, *, calls_done: int, spent_rub: float, need_calls: int, need_rub: float,
                    scenario_id: str) -> str | None:
        """Причина остановки, если сценарий (с его лимитами) не влезает в остаток; иначе None."""
        if calls_done + need_calls > self.max_calls:
            return (f"бюджет вызовов: сделано {calls_done}, сценарию {scenario_id} нужно до "
                    f"{need_calls}, лимит {self.max_calls}")
        if spent_rub + need_rub > self.max_cost_rub:
            return (f"бюджет денег: потрачено {spent_rub:.2f} ₽, сценарию {scenario_id} нужно до "
                    f"{need_rub} ₽, лимит {self.max_cost_rub:g} ₽")
        return None


@dataclass(frozen=True, slots=True)
class Judge:
    """LLM-судья прогона (app.eval.judge, strict): модель и sqlite-кэш вердиктов."""
    model: str
    cache_path: Path | None = None

    async def __call__(self, kind: JudgeKind, artifact: str, context: dict | None) -> Verdict:
        """Вердикт по артефакту ("chat_reply" | "plan"); сбой — app.eval.judge.JudgeError."""
        from app.eval import judge
        return await judge.judge(kind, artifact, context or {}, model=self.model, cache_path=self.cache_path,
                                 strict=True)


# ---------- исполнение сценариев ----------

async def describe_plan(plan):
    """route_description: краткое LLM-описание готового маршрута (golden-операция).

    В main функция удалена из app.route_templates как неиспользуемая в проде; eval-харнесс
    держит свою копию, чтобы golden-операция route_description продолжала работать.
    """
    from app import perf
    from app.llm import complete_json

    # Never send coordinates, user history or full descriptions; only the fixed plan.
    days = [{"day": d.day, "places": [i.title for i in d.items]} for d in plan.days[:7]]
    fallback = "\n".join(f"День {d.day}: {', '.join(i.title for i in d.items)}." for d in plan.days[:7])
    try:
        raw = await asyncio.wait_for(complete_json([
            {"role": "system", "content": (
                "Ты дружелюбный туристический помощник. Маршрут уже построен. Напиши "
                "естественное краткое описание каждого переданного дня (одно короткое "
                "предложение на день). Не меняй и не добавляй места, не придумывай факты, часы, "
                "бронь или билеты. Верни только JSON {reply: строка}, с отдельной строкой на "
                "каждый день. Без приветствия и дополнительных вопросов."
            )},
            {"role": "user", "content": json.dumps({"city": plan.destination, "days": days},
                                                   ensure_ascii=False)}],
            retries=0, reasoning_effort="none", max_tokens=min(500, 80 + len(days) * 55),
            label="route_description"), timeout=8)
        reply = raw.get("reply")
        if isinstance(reply, str) and 0 < len(reply.strip()) <= 3000:
            perf.event("route_description_ready", method="llm")
            return reply.strip()
    except Exception as exc:
        perf.event("route_description_fallback", error_type=type(exc).__name__)
    return fallback


class Runner:
    """Исполняет сценарии golden-набора: кандидат (или артефакт replay) → expect → судья → результат.

    Зависимости приходят через конструктор: `fixtures` — поиск и геокодинг для прод-кода, `judge` —
    вызываемый судья `(kind, artifact, context) -> Verdict`, `budget` — лимиты. `replay` — артефакты
    прошлого прогона (тогда кандидат не вызывается).
    """

    def __init__(self, *, fixtures: Fixtures, judge: Callable[..., Any], budget: Budget, run_id: str,
                 run_dir: Path, repeats: int = 1, replay: Mapping[str, dict] | None = None,
                 db_url: str | None = None) -> None:
        self.fixtures = fixtures
        self.judge = judge
        self.budget = budget
        self.run_id = run_id
        self.run_dir = run_dir
        self.repeats = repeats
        self.replay = replay
        self.db_url = db_url

    # Модели данных — только транзиентные объекты, сессии БД нет
    def build_trip(self, spec: Mapping[str, Any] | None) -> Any:
        """Транзиентный app.models.Trip (с пунктами) из input.trip сценария; None — поездки нет."""
        from app.models import Trip, TripItem
        if spec is None:
            return None
        brief = dict(spec.get("brief") or {})
        meta = {**(spec.get("meta") or {}), "stage": spec["stage"], "brief": brief}
        trip = Trip(user_id=1, title=spec.get("title") or brief.get("destination") or "Поездка",
                    destination=spec.get("destination") or brief.get("destination"), status="draft", meta=meta)
        for n, item in enumerate(spec.get("items") or []):
            trip.items.append(TripItem(day=item.get("day", 1), position=n, title=item["title"],
                                       kind=item.get("kind", "place")))
        return trip

    async def run_agent_op(self, s: Mapping, inp: Mapping) -> tuple[dict, Any, dict | None]:
        """agent_turn / agent_force_plan: ход агента с поиском из фикстур."""
        from app.agent import run_agent
        from app.eval.validators import as_flags, check_plan
        from app.models import User
        trip = self.build_trip(inp.get("trip"))
        stage_in = (inp.get("trip") or {}).get("stage")
        user = User(id=1, preferences=inp.get("user_preferences") or {})
        result = await run_agent(user, trip, list(inp.get("history") or []), inp["message"],
                                 search=self.fixtures.search)
        out = result.output
        brief = {**((inp.get("trip") or {}).get("brief") or {}),
                 **{k: v for k, v in (out.brief or {}).items() if v not in (None, "", [])}}
        days_raw = brief.get("days")
        try:
            expected = int(days_raw) if days_raw not in (None, "") else None
        except (TypeError, ValueError):
            expected = None
        plan = out.trip if out.trip and out.trip.days else None
        checks = as_flags(check_plan(plan, expected_days=expected)) if plan else {}
        observed: dict[str, Any] = {"stage_out": out.stage, "plan_days": len(plan.days) if plan else None,
                                    "checks": checks, "reply": out.reply}
        if plan:   # для --replay: пересчёт V5 по полному плану (judged-текст без location_name/attraction_id)
            observed["plan"] = [{"day": d.day, "items": [{"kind": i.kind, "title": i.title,
                                                          "location_name": i.location_name,
                                                          "attraction_id": i.attraction_id} for i in d.items]}
                                for d in plan.days]
            days = [{"day": d.day, "title": d.title,
                     "items": [{"time": i.start_time.strftime("%H:%M") if i.start_time else None,
                                "kind": i.kind, "title": i.title} for i in d.items]} for d in plan.days]
            judged = ("plan", out.reply + "\n\nМаршрут:\n" + json.dumps(days, ensure_ascii=False))
        else:
            judged = ("chat_reply", out.reply)
        context = {"operation": s["operation"], "stage": stage_in, "message": inp["message"],
                   "history": (inp.get("history") or [])[-4:], "brief": (inp.get("trip") or {}).get("brief") or {},
                   "ideas": ((inp.get("trip") or {}).get("meta") or {}).get("ideas"),
                   "search_results": self.fixtures.served or None}
        if plan:   # контекст судьи плана: brief + required (uid/названия) + windows (окна), без секретов
            from app.eval import route_judge
            plan_days = route_judge.plan_artifact_from_trip(plan)
            titles = route_judge.titles_from_artifact(plan_days)
            known_places = []
            for entry in self.fixtures.served or []:
                if not isinstance(entry, Mapping):
                    continue
                for row in entry.get("results") or []:
                    if isinstance(row, Mapping) and (name := row.get("name") or row.get("title")):
                        known_places.append(str(name))
            context.update(route_judge.plan_context(
                brief, route_judge.required_for_judge(brief.get("place_ids"), titles),
                route_judge.window_context_for(brief, days=len(plan.days) or None),
                known_places=known_places))
        return observed, judged, context

    async def run_intent_op(self, s: Mapping, inp: Mapping) -> tuple[dict, Any, dict | None]:
        """chat_intent: классификация plan/answer (судья не нужен)."""
        from app.chat_consultation import chat_intent
        history = [SimpleNamespace(**m) for m in inp.get("history") or []]
        is_plan = await chat_intent(inp["message"], history, self.build_trip(inp.get("trip")))
        return {"intent": "plan" if is_plan else "answer"}, None, None

    async def run_answer_op(self, s: Mapping, inp: Mapping) -> tuple[dict, Any, dict | None]:
        """chat_answer: ответ консультанта; геокодинг карточек — заглушка фикстур."""
        from app.chat_consultation import answer_question
        history = [SimpleNamespace(**m) for m in inp.get("history") or []]
        result, _cards = await answer_question(self.build_trip(inp.get("trip")), history, inp["message"],
                                               place_lookup=self.fixtures.place_lookup)
        out = result.output
        context = {"operation": s["operation"], "stage": inp["trip"]["stage"], "message": inp["message"],
                   "history": (inp.get("history") or [])[-4:], "brief": inp["trip"].get("brief") or {}}
        return {"stage_out": out.stage, "reply": out.reply}, ("chat_reply", out.reply), context

    async def run_description_op(self, s: Mapping, inp: Mapping) -> tuple[dict, Any, dict | None]:
        """route_description: описание дней готового маршрута."""
        from app.agent import TripPlan
        plan = TripPlan.model_validate(inp["trip"]["plan"])
        reply = await describe_plan(plan)
        context = {"operation": s["operation"], "task": "краткое описание каждого дня готового маршрута",
                   "plan": inp["trip"]["plan"]}
        return {"reply": reply}, ("chat_reply", reply), context

    async def execute(self, s: Mapping, rep: int, request_id: str) -> dict:
        """Вызов кандидата: наблюдения (до проверки expect), артефакт и контекст для судьи."""
        from app import perf
        from app.eval import golden
        from app.eval.metrics import cost_of, llm_calls
        op, inp = s["operation"], s["input"]
        self.fixtures.use(s.get("tool_fixtures"))
        started = time.monotonic()
        error_type = None
        with perf.scope(run_id=self.run_id, request_id=request_id, endpoint="eval", stage=None):
            try:
                if op in LIVE_OPERATIONS:   # живая модель: handler из app/eval/live_stages.py
                    from app.eval import live_stages
                    live_handler = getattr(live_stages, "run_" + op)
                    observed, judged, context = await live_handler(self, s, inp, request_id, self.run_id)
                else:
                    handler = {"agent_turn": self.run_agent_op, "agent_force_plan": self.run_agent_op,
                               "chat_intent": self.run_intent_op, "chat_answer": self.run_answer_op,
                               "route_description": self.run_description_op}[op]
                    observed, judged, context = await handler(s, inp)
                observed["outcome"] = observed.get("outcome") or "ok"   # fallback ставит сам handler
            except Exception as exc:   # ошибка кандидата — результат сценария, а не падение прогона
                error_type = type(exc).__name__
                observed, judged, context = {"outcome": "error"}, None, None
        latency_ms = round((time.monotonic() - started) * 1000)
        events = [e for e in read_events(self.run_dir) if e.get("request_id") == request_id]
        if op == "route_description" and observed["outcome"] == "ok" and not any(
                e.get("event") == "route_description_ready" for e in events):
            observed["outcome"] = "fallback"
        if op in golden.AGENT_OPERATIONS and observed["outcome"] == "ok":
            post = next((e for e in reversed(events) if e.get("event") == "agent_postcheck"), None)
            observed["checks"] = {**observed.get("checks", {}), **golden.checks_from_postcheck(post)}
        calls = llm_calls(events)
        observed["calls"] = len(calls)
        observed["cost_rub"], observed["cost_unknown_calls"] = cost_of(calls)
        # Операции, реально вызвавшие модель (включая hybrid_* из записи провайдера): ожидания
        # новых сценариев проверяют ими, что шёл именно живой LLM-путь, а не fast-path/fallback.
        observed["operations"] = sorted({str(e.get("operation") or "") for e in calls})
        observed["operation_costs"] = {
            op: round(sum(float(e["cost_rub"]) for e in calls
                          if e.get("operation") == op and isinstance(e.get("cost_rub"), int | float)), 6)
            for op in sorted({str(e.get("operation") or "") for e in calls})}
        return {"request_id": request_id, "observed": observed, "judged": judged, "context": context,
                "error_type": error_type, "latency_ms": latency_ms}

    async def _record(self, s: Mapping, rep: int, request_id: str) -> dict:
        """Артефакт запуска: из replay (V5 пересчитан) или свежий вызов кандидата (дописан в artifacts.jsonl)."""
        if self.replay is not None:
            record = self.replay.get(request_id)
            if record is None:
                raise KeyError(f"{request_id} нет в артефактах replay")
            return {**record, "observed": recheck_v5(record["observed"], record["judged"])}
        record = await self.execute(s, rep, request_id)
        # Артефакты прогона (синтетические диалоги) — для --replay: переоценка без вызова кандидата
        with open(self.run_dir / "artifacts.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        return record

    async def _judge(self, request_id: str, judged: Any, context: dict | None) -> tuple[Any, int, str | None]:
        """(вердикт | None, вызовов судьи по событиям, ошибка судьи | None)."""
        from app import perf
        from app.eval.judge import JudgeError
        from app.eval.metrics import llm_calls
        verdict, judge_error = None, None
        judge_rid = request_id + ":judge"
        with perf.scope(run_id=self.run_id, request_id=judge_rid, endpoint="eval_judge"):
            try:
                verdict = await self.judge(judged[0], judged[1], context)
            except JudgeError as exc:
                judge_error = str(exc)
                print(f"СУДЬЯ НЕ ОЦЕНИЛ {request_id}: {judge_error}", file=sys.stderr)
        return verdict, len(llm_calls(read_events(self.run_dir), judge_rid)), judge_error

    async def run_one(self, s: Mapping, rep: int) -> dict:
        """Один запуск сценария: результат для отчёта (pass, failed, судья, стоимость, …)."""
        from app.eval import golden
        request_id = f"{s['id']}#{rep}"
        record = await self._record(s, rep, request_id)
        observed, judged, context = record["observed"], record["judged"], record["context"]
        failed = golden.check_expect(s["expect"], observed)
        requested = bool(s.get("judge") and judged and judged[1])
        verdict, judge_calls, judge_error = (await self._judge(request_id, judged, context) if requested
                                             else (None, 0, None))
        return {"id": s["id"], "operation": s["operation"], "repeat": rep, "pass": not failed, "failed": failed,
                "outcome": observed["outcome"], "error_type": record["error_type"],
                "stage_out": observed.get("stage_out"), "intent": observed.get("intent"),
                "plan_days": observed.get("plan_days"), "checks": observed.get("checks"),
                "calls": observed["calls"], "cost_rub": observed["cost_rub"],
                "cost_unknown_calls": observed.get("cost_unknown_calls", 0), "latency_ms": record["latency_ms"],
                "judge": None if verdict is None else {"total": verdict.total, "scores": verdict.scores,
                                                       "cached": verdict.cached},
                "judge_requested": requested, "judge_calls": judge_calls, "judge_error": judge_error,
                "regression": s.get("regression")}

    def _stop_reason(self, s: Mapping) -> str | None:
        """Влезет ли сценарий в остаток бюджета (по событиям прогона)."""
        from app.eval.metrics import cost_of, llm_calls
        calls_now = llm_calls(read_events(self.run_dir))
        spent, _ = cost_of(calls_now)
        # В replay кандидат не вызывается: в бюджет идёт только судья
        own_calls, own_cost = (0, 0.0) if self.replay is not None else (
            s["expect"]["max_calls"], s["expect"]["max_cost_rub"])
        return self.budget.stop_reason(calls_done=len(calls_now), spent_rub=spent,
                                       need_calls=own_calls + (1 if s.get("judge") else 0), need_rub=own_cost,
                                       scenario_id=s["id"])

    async def run(self, scenarios: list[dict]) -> tuple[list[dict], str | None]:
        """Все сценарии × повторы; (результаты, причина остановки по бюджету | None)."""
        results: list[dict] = []
        for s in scenarios:
            for rep in range(self.repeats):
                stop = self._stop_reason(s)
                if stop:
                    return results, stop
                result = await self.run_one(s, rep)
                results.append(result)
                print(f"[{len(results)}] {result['id']}#{rep}: {'PASS' if result['pass'] else 'FAIL'} "
                      f"calls={result['calls']} cost={result['cost_rub']:.4f} "
                      f"judge={(result['judge'] or {}).get('total')}"
                      f"{' (cache)' if (result['judge'] or {}).get('cached') else ''}"
                      f"{' ' + ','.join(result['failed']) if result['failed'] else ''}", file=sys.stderr)
        return results, None


# ---------- метрики и сравнение ----------

def _warnings(ctx: Any, *, model: str, judge_model: str, stop: str | None) -> list[str]:
    """Предупреждения отчёта (самооценка, неизвестная стоимость, нестабильность, сбой судьи, остановка, replay,
    регрессии, которые не запускались)."""
    from app.eval import regressions
    warnings = regressions.warnings(ctx.extra.get("regressions"))
    if judge_model == model:
        warnings.append(f"судья = модель-кандидат ({model}): самооценка, G2 может быть завышен")
    if ctx.unknown_cost_calls:
        warnings.append(f"{ctx.unknown_cost_calls} вызовов без стоимости (cost_rub=null): суммы — нижняя оценка")
    flaky = [sid for sid, rs in ctx.by_id.items() if len({r["pass"] for r in rs}) > 1]
    if flaky:
        warnings.append(f"нестабильные сценарии (разный результат в повторах): {', '.join(flaky)}")
    judge_errors = [r for r in ctx.requested if r.get("judge_error")]
    if judge_errors:
        warnings.append(f"судья не оценил {len(judge_errors)} сценариев: {judge_errors[0]['judge_error']}")
    if stop:
        warnings.append("прогон остановлен: " + stop)
    if ctx.replay and not ctx.judge_cost:
        warnings.append(
            f"replay: кандидат не вызывался, стоимость сценариев перенесена из исходного прогона "
            f"({round(ctx.candidate_cost, 4)} ₽), вердикты судьи — из кэша (0 ₽)")
    return warnings


def regressions_block(results: list[dict], scenarios: Sequence[Mapping[str, Any]] | None) -> dict | None:
    """report["regressions"]: golden-регрессии выбранного набора (scenarios; None — по results) и покрытие реестра
    инцидентов по всему корпусу. Регрессия, которую прогон не запустил (бюджет), — not_run и предупреждение."""
    from app.eval import regressions
    expected = [{"id": s.get("id"), "regression": s.get("regression"), "suite": s.get("operation")}
                for s in (scenarios if scenarios is not None else results)]
    return regressions.block(results, expected, kind="golden", entries=regressions.corpus())


def summarize(results: list[dict], events: list[dict], *, model: str, judge_model: str, run_id: str, args: Any,
              stop: str | None, scenarios: Sequence[Mapping[str, Any]] | None = None) -> dict:
    """Отчёт прогона (eval_run/2): метрики считает реестр app.eval.metrics; здесь — паспорт и предупреждения.

    args — namespace с suite, repeats, temperature (и необязательными replay, max_cost_rub); scenarios — сценарии
    набора (для регрессий, которые не запускались).
    """
    import dataclasses

    from app.eval import metrics
    ctx = metrics.build_context(results, events, replay=bool(getattr(args, "replay", None)))
    reg = regressions_block(results, scenarios)
    ctx = dataclasses.replace(ctx, extra={**ctx.extra, "regressions": reg})
    values = metrics.metric_values(ctx)
    return {
        "schema": REPORT_SCHEMA, "run_id": run_id,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "suite": args.suite, "repeats": args.repeats, "model": model, "judge_model": judge_model,
        "rubric": _rubric(), "temperature": args.temperature, "git_sha": _git_sha(),
        "completed": stop is None, "stopped_reason": stop,
        "metrics": metrics.legacy_metrics(values),     # старые ключи eval_run/1: baseline, llm_alerts
        "metric_values": values,
        "by_operation": metrics.by_operation(ctx),
        "scenarios": ctx.scenarios,
        "budget": {"max_calls": MAX_CALLS, "max_cost_rub": getattr(args, "max_cost_rub", MAX_COST_RUB)},
        "metric_docs": metrics.metric_docs(),
        "warnings": _warnings(ctx, model=model, judge_model=judge_model, stop=stop),
        **({"regressions": reg} if reg else {}),
    }


def compare(report: Mapping[str, Any], base: Mapping[str, Any], base_path: Path | str) -> dict:
    """report["comparison"]: сравнение с baseline (eval_run/1 или /2).

    Метрики с compare_as — из реестра (по CI, если есть); G3 — средняя стоимость по общим сценариям;
    newly_failing/newly_passing — сценарии, сменившие статус.
    """
    from app.eval import metrics
    cur_sc, base_sc = report["scenarios"], base.get("scenarios") or {}
    common = sorted(set(cur_sc) & set(base_sc))
    cur_cost = metrics.mean(cur_sc[s]["cost_rub"] for s in common)
    base_cost = metrics.mean(base_sc[s]["cost_rub"] for s in common)
    newly_failing = [s for s in common if base_sc[s]["pass_rate"] == 1 and cur_sc[s]["pass_rate"] < 1]
    newly_passing = [s for s in common if base_sc[s]["pass_rate"] < 1 and cur_sc[s]["pass_rate"] == 1]
    delta_pct = round((cur_cost - base_cost) / base_cost * 100, 1) if cur_cost is not None and base_cost else None
    out = {
        "baseline": str(base_path), "baseline_run_id": base.get("run_id"), "baseline_model": base.get("model"),
        "baseline_schema": base.get("schema"), "common_scenarios": len(common),
        **metrics.compare_values(metrics.values_of(report), metrics.values_of(base)),
        "G3_cost": {"current_per_scenario": cur_cost, "baseline_per_scenario": base_cost,
                    "delta_rub": metrics.delta(cur_cost, base_cost), "delta_pct": delta_pct},
        "newly_failing": newly_failing, "newly_passing": newly_passing,
    }
    if base.get("judge_model") != report["judge_model"] or base.get("rubric") != report["rubric"]:
        out["warning"] = "судья или рубрика отличаются от baseline: G2 несравним"
    return out


def _rubric() -> str:
    from app.eval.judge import RUBRIC_VERSION
    return RUBRIC_VERSION


def _git_sha() -> str | None:
    try:
        head = (ROOT / ".git" / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            return (ROOT / ".git" / head[5:]).read_text().strip()[:12]
        return head[:12]
    except OSError:
        return None


# ---------- вывод ----------

def render_md(report: Mapping[str, Any]) -> str:
    """Markdown-отчёт (app/eval/renderers/md.py); остальные форматы — app.eval.renderers.render(fmt, report)."""
    from app.eval.renderers import render
    return render("md", dict(report))


def write_reports(report: Mapping[str, Any], run_dir: Path) -> list[Path]:
    """report.<формат> для каждого рендерера (json, md, html, …) в каталог прогона."""
    from app.eval.renderers import RENDERERS
    paths = []
    for fmt, render in RENDERERS.items():
        path = run_dir / f"report.{fmt}"
        path.write_text(render(dict(report)), encoding="utf-8")
        paths.append(path)
    return paths


# ---------- CLI: parse → configure → prepare → build_runner → run → persist → report ----------

@dataclass
class RunPlan:
    """Всё, что нужно прогону после разбора аргументов и окружения (заполняют configure_run и prepare)."""
    run_id: str
    run_dir: Path
    model: str = ""
    judge_model: str = ""
    replay_of: str | None = None
    replay_missing: list[str] = field(default_factory=list)   # replay: сценарии без артефактов (не в метриках)
    scenarios: list[dict] = field(default_factory=list)
    artifacts: dict[str, dict] | None = None   # replay: request_id → артефакт
    base: dict | None = None                   # baseline для сравнения
    db_url: str | None = None                  # тестовая БД для живых DB-операций (--db-url/POSTGRES_*)


def _parser() -> argparse.ArgumentParser:
    fmts = formats()
    p = argparse.ArgumentParser(description="Прогон golden-набора: G1/G2/G3 и сравнение с baseline")
    p.add_argument("--suite", choices=SUITES, help="набор (по умолчанию all; в --replay — набор исходного прогона)")
    p.add_argument("--only", help="фильтр сценариев набора по подстроке id (для живой отладки одного сценария; "
                                  "в отчёте остаётся выбранный набор)")
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--baseline", type=Path, help="eval/baselines/<slug>.json — сравнить с ним")
    p.add_argument("--write-baseline", action="store_true", help="сохранить итог как baseline модели")
    p.add_argument("--no-baseline", action="store_true",
                   help="не писать baseline даже без --baseline (прогоны scripts/eval_compare.py --run)")
    p.add_argument("--format", default="all", choices=fmts,
                   help=f"что печатать в stdout; файлы report.{{{','.join(fmts[:-1])}}} пишутся всегда "
                        f"(all — печатает md)")
    p.add_argument("--model", help="модель-кандидат (иначе LLM_MODEL / settings.llm_model)")
    p.add_argument("--judge-model", help="модель судьи (иначе settings.judge_model)")
    p.add_argument("--temperature", type=float, default=0.0, help="температура кандидата (по умолчанию 0)")
    p.add_argument("--max-cost-rub", type=float, default=MAX_COST_RUB,
                   help=f"лимит денег на прогон, ₽ (по умолчанию {MAX_COST_RUB:g})")
    p.add_argument("--out-dir", type=Path, default=EVAL_DIR / "runs")
    p.add_argument("--judge-cache", type=Path, default=None,
                   help="sqlite-кэш судьи (по умолчанию eval/.cache; в --replay — <каталог>/judge-cache.sqlite3, "
                        "если он есть)")
    p.add_argument("--db-url", help="тестовая Postgres для живых golden-операций course_plan/route_intent/"
                                    "route_edit_intent/semantic_edit (иначе DATABASE_URL или POSTGRES_*); "
                                    "alembic + каталог из eval/integration/fixtures/attractions.json; "
                                    "--replay БД не требует")
    p.add_argument("--replay", type=Path, help="каталог прошлого прогона (eval/runs/<run_id>): пересчитать "
                                                "expect и судью по его artifacts.jsonl без вызова кандидата; "
                                                "сценарии без артефактов пропускаются с предупреждением")
    p.add_argument("--require-all-scenarios", action="store_true",
                   help="--replay: сценарий набора без артефактов — ошибка (код 2), а не предупреждение (для CI)")
    return p


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Аргументы CLI (см. docstring модуля) с проверкой диапазонов; пути нормализует configure_run."""
    p = _parser()
    args = p.parse_args(argv)
    if not 1 <= args.repeats <= 5:
        p.error("--repeats: 1..5")
    if not 0 < args.max_cost_rub <= MAX_COST_RUB:
        p.error(f"--max-cost-rub: (0; {MAX_COST_RUB:g}]")
    return args


def _load_dotenv() -> None:
    """Переменные из <корень>/.env, которых ещё нет в окружении (как их прочитал бы Settings из корня).

    Прогон не делает chdir, а Settings ищет .env в текущем каталоге. Окружение важнее файла.
    python-dotenv — зависимость pydantic-settings, новой runtime-зависимости нет.
    """
    path = ROOT / ".env"
    if not path.is_file():
        return
    from dotenv import dotenv_values
    for key, value in dotenv_values(path).items():
        if value is not None:
            os.environ.setdefault(key, value)


def _resolve_paths(args: argparse.Namespace) -> None:
    """Абсолютные пути аргументов; проверки --replay; кэш судьи из каталога replay, если свой не задан."""
    args.baseline = args.baseline.resolve() if args.baseline else None
    args.judge_cache = args.judge_cache.resolve() if args.judge_cache else None
    if not args.replay:
        return
    args.replay = args.replay.resolve()
    if not (args.replay / "artifacts.jsonl").is_file():
        raise ConfigError(f"нет artifacts.jsonl в {args.replay}")
    if args.write_baseline:
        raise ConfigError("--replay не пишет baseline")
    own_cache = args.replay / REPLAY_JUDGE_CACHE   # прогон со своим кэшем вердиктов (фикстура для CI)
    if args.judge_cache is None and own_cache.is_file():
        args.judge_cache = own_cache


def configure_run(args: argparse.Namespace) -> RunPlan:
    """Окружение прогона — до первого импорта app.perf/app.config.

    perf читает PERF_LOG_DIR при импорте, настройки кэшируются при первом get_settings(), поэтому всё
    выставляется здесь: каталог прогона (PERF_LOG_DIR), флаги (инструменты агента включены, Туту — заглушка,
    платный веб-поиск выключен), температура и модели из аргументов, затем .env корня. Нормализует пути
    аргументов; ошибки аргументов replay — ConfigError. Возвращает RunPlan с run_id и run_dir.
    """
    _resolve_paths(args)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    plan = RunPlan(run_id=run_id, run_dir=args.out_dir.resolve() / run_id)
    os.environ["PERF_LOG_DIR"] = str(plan.run_dir)
    os.environ["TUTU_ENABLED"] = "true"                 # инструменты агента включены; поиск отвечает фикстурами
    os.environ["TUTU_MCP_URL"] = FORBIDDEN_TUTU_URL     # вызов Туту мимо фикстур — сразу ошибка, не сеть
    os.environ["PLACES_WEB_SEARCH_ENABLED"] = "false"   # chat_answer без платного веб-поиска
    os.environ["LLM_TEMPERATURE"] = str(args.temperature)
    if args.model:
        os.environ["LLM_MODEL"] = args.model
    if args.judge_model:
        os.environ["JUDGE_MODEL"] = args.judge_model
    _load_dotenv()
    return plan


def _prepare_database(plan: RunPlan, args: argparse.Namespace) -> None:
    """Живые DB-операции: тестовая Postgres (alembic + пересев каталога из фикстуры) до прогона.

    --replay БД не требует: кандидат не вызывается, артефакты самодостаточны.
    """
    if args.replay or not any(s["operation"] in DB_OPERATIONS for s in plan.scenarios):
        return
    from app.eval import integration, live_stages
    try:
        url = live_stages.database_url(getattr(args, "db_url", None))
        if not url:
            raise integration.ConfigError(
                "живым course_plan/route_intent/route_edit_intent/semantic_edit нужна тестовая Postgres: "
                "--db-url postgresql://user:pass@host:port/db (или POSTGRES_*/DATABASE_URL)")
        plan.db_url = live_stages.prepare_database(url, EVAL_DIR)
    except integration.ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(f"тестовая БД для golden не подготовлена: {type(exc).__name__}: {exc}") from exc


def _load_baseline(path: Path | None) -> dict | None:
    if path is None:
        return None
    try:
        base = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"baseline не прочитан: {path}: {exc}") from exc
    if not isinstance(base, dict) or base.get("schema") not in BASELINE_SCHEMAS:
        raise ConfigError(f"не baseline {'/'.join(BASELINE_SCHEMAS)}: {path}")
    return base


def _load_scenarios(suite: str) -> list[dict]:
    from app.eval import golden
    scenarios = golden.load_scenarios(suite=suite)
    bad = {s.get("id"): e for s in scenarios if (e := golden.validate_scenario(s, path=Path(s["_path"])))}
    if not scenarios or bad:
        raise ConfigError(f"нет сценариев или они невалидны: {bad}")
    return scenarios


def _original_report(replay_dir: Path) -> dict:
    """report.json исходного прогона ({} — нет или не читается)."""
    try:
        original = json.loads((replay_dir / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return original if isinstance(original, dict) else {}


def _short_list(items: list[str], limit: int = 5) -> str:
    return ", ".join(items[:limit]) + (", …" if len(items) > limit else "")


def replay_missing_warning(missing: list[str]) -> str:
    """Предупреждение отчёта: сценарии текущего набора, которых нет в артефактах replay (до 5 id + «…»)."""
    return (f"replay: нет артефактов для {len(missing)} сценариев — не входят в метрики "
            f"(строгий режим: --require-all-scenarios): {_short_list(missing)}")


def _prepare_replay(args: argparse.Namespace, plan: RunPlan, has_key: bool) -> None:
    """Replay: модель/температура исходного прогона, все артефакты на месте, ключ — только для промахов кэша."""
    original = _original_report(args.replay)
    if "model" in original and "temperature" in original:
        plan.model, args.temperature = original["model"], original["temperature"]
    plan.replay_of = args.replay.name
    plan.artifacts = load_artifacts(args.replay)
    missing = [s["id"] for s in plan.scenarios
               if any(f"{s['id']}#{r}" not in plan.artifacts for r in range(args.repeats))]
    if missing:
        if args.require_all_scenarios:
            raise ConfigError(f"в артефактах replay нет {len(missing)} сценариев (--require-all-scenarios): "
                              f"{_short_list(missing)}")
        # прогон старше текущего golden-набора: воспроизводим то, что есть; остальное — не в метриках
        plan.scenarios = [s for s in plan.scenarios if s["id"] not in set(missing)]
        plan.replay_missing = missing
        print("ПРЕДУПРЕЖДЕНИЕ: " + replay_missing_warning(missing), file=sys.stderr)
        if not plan.scenarios:
            raise ConfigError(f"в артефактах replay нет ни одного сценария набора {args.suite}")
    pending = pending_judge_verdicts(plan.scenarios, plan.artifacts, args.repeats, model=plan.judge_model,
                                     cache_path=args.judge_cache)
    if pending and not has_key:
        raise ConfigError(f"нужен POLZA_API_KEY: {pending} вердиктов не в кэше судьи ({plan.judge_model})")


def prepare(args: argparse.Namespace, plan: RunPlan) -> RunPlan:
    """Настройки, модели, сценарии, baseline и проверки replay; ошибки — ConfigError (код 2)."""
    from app.config import get_settings
    settings = get_settings()
    if not args.replay and not settings.polza_api_key:
        raise ConfigError("POLZA_API_KEY не задан — прогон кандидата невозможен")
    plan.model, plan.judge_model = settings.llm_model, settings.judge_model
    args.judge_model = plan.judge_model
    plan.base = _load_baseline(args.baseline)
    if args.suite is None:   # replay по умолчанию повторяет набор исходного прогона
        args.suite = (_original_report(args.replay).get("suite") if args.replay else None) or "all"
    plan.scenarios = _load_scenarios(args.suite)
    only = (getattr(args, "only", None) or "").strip().casefold()
    if only:
        plan.scenarios = [s for s in plan.scenarios if only in str(s["id"]).casefold()]
        if not plan.scenarios:
            raise ConfigError(f"--only {args.only!r}: в наборе {args.suite} нет сценариев с такой подстрокой id")
    if args.replay:
        _prepare_replay(args, plan, bool(settings.polza_api_key))
    else:
        _prepare_database(plan, args)
    return plan


def build_runner(args: argparse.Namespace, plan: RunPlan) -> Runner:
    """Runner с явными зависимостями: фикстуры поиска/геокодинга, судья, бюджет; создаёт каталог прогона."""
    from app.eval.fixtures import Fixtures
    plan.run_dir.mkdir(parents=True, exist_ok=True)
    return Runner(fixtures=Fixtures(EVAL_DIR), judge=Judge(plan.judge_model, args.judge_cache),
                  budget=Budget(MAX_CALLS, args.max_cost_rub), run_id=plan.run_id, run_dir=plan.run_dir,
                  repeats=args.repeats, replay=plan.artifacts, db_url=plan.db_url)


def run(runner: Runner, plan: RunPlan, args: argparse.Namespace) -> tuple[dict, list[dict], str | None]:
    """Прогон сценариев и сборка отчёта: (report, результаты, причина остановки | None)."""
    results, stop = asyncio.run(runner.run(plan.scenarios))
    report = summarize(results, read_events(plan.run_dir), model=plan.model, judge_model=plan.judge_model,
                       run_id=plan.run_id, args=args, stop=stop, scenarios=plan.scenarios)
    report["replay_of"] = plan.replay_of
    if plan.replay_missing:
        report["warnings"].append(replay_missing_warning(plan.replay_missing))
    if plan.base is not None:
        report["comparison"] = compare(report, plan.base, args.baseline)
    return report, results, stop


def persist(report: dict, plan: RunPlan, *, write_baseline: bool) -> list[Path]:
    """baseline модели (если разрешено; без comparison) и report.<формат> в каталог прогона; пути отчётов."""
    if write_baseline:
        path = EVAL_DIR / "baselines" / f"{slug(plan.model)}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({k: v for k, v in report.items() if k != "comparison"}, ensure_ascii=False,
                                   indent=2) + "\n", encoding="utf-8")
        report["baseline_written"] = str(path.relative_to(ROOT))
    return write_reports(report, plan.run_dir)


def report_outcome(report: dict, paths: list[Path], args: argparse.Namespace, *, stop: str | None,
                   judge_failed: int, contract_errors: list[str]) -> int:
    """Печать отчёта (stdout) и итогов (stderr); код выхода по приоритету 5 → 3 → 4 → 0."""
    from app.eval.renderers import render
    print(render("md" if args.format == "all" else args.format, report), end="")
    print("отчёты: " + ", ".join(str(p) for p in paths), file=sys.stderr)
    if contract_errors:
        print("КОНТРАКТ report.json нарушен (app/eval/report.schema.json):\n  " + "\n  ".join(contract_errors),
              file=sys.stderr)
        return EXIT_CONTRACT
    if stop:
        print("ОСТАНОВЛЕНО: " + stop, file=sys.stderr)
        return EXIT_BUDGET
    if judge_failed:
        print(f"СУДЬЯ: {judge_failed} сценариев без оценки — baseline не записан", file=sys.stderr)
        return EXIT_JUDGE
    return EXIT_OK


def _ensure_repo_on_path() -> None:
    """Корень репозитория в sys.path — один раз, для запуска как `python scripts/eval_run.py`.

    Python кладёт в sys.path каталог скрипта (scripts/), а не корень, поэтому пакет `app` иначе не найти.
    Под pytest и `python -m` корень уже есть — тогда ничего не делаем. Поэтому же app импортируется
    внутри функций, а не в начале модуля.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    """CLI: parse → configure → prepare → build_runner → run → persist → report. Возвращает код выхода."""
    _ensure_repo_on_path()
    args = parse_args(argv)
    try:
        plan = prepare(args, configure_run(args))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    try:
        report, results, stop = run(build_runner(args, plan), plan, args)
    finally:
        if plan.db_url:   # тестовая БД после живого прогона: таблицы чисты, каталог удалён
            try:
                from app.eval import live_stages
                live_stages.cleanup_database(plan.db_url)
            except Exception as exc:   # уборка не должна прятать отчёт/код выхода
                print(f"ПРЕДУПРЕЖДЕНИЕ: уборка тестовой БД не удалась: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
    from app.eval.contract import validate_report
    contract_errors = validate_report(report)
    judge_failed = sum(1 for r in results if r.get("judge_error"))
    write_baseline = (stop is None and plan.replay_of is None and (args.baseline is None or args.write_baseline)
                      and not args.no_baseline and not judge_failed and not contract_errors)
    paths = persist(report, plan, write_baseline=write_baseline)
    return report_outcome(report, paths, args, stop=stop, judge_failed=judge_failed,
                          contract_errors=contract_errors)


if __name__ == "__main__":
    sys.exit(main())
