# Дизайн: метрики LLM в Remanso (реализуемая версия)

Статус: проект к реализации по фазам. Дата: 2026-12-05.
Основа: ревью `docs/llm-metrics-spec.md` и чтение кода (`app/llm.py`, `app/perf.py`, `app/agent.py`,
`app/orchestrator.py`, `app/chat_consultation.py`, `app/web_place_geocoding.py`, `app/routers/*`).
Этот документ не меняет код; все правки ниже — план.

---

## 1. Критика спецификации

1. **Формула стоимости считает токены дважды.** В OpenAI-совместимом `usage` `cached_tokens` — подмножество
   `prompt_tokens`, а `reasoning_tokens` — подмножество `completion_tokens` (`llm.py:101-104` берёт их из
   `prompt_tokens_details`/`completion_tokens_details`). Формула спеки §3.2
   `in×p_in + out×p_out + reasoning×p_out + cached×p_cached` завышает цену на весь кэш и на все рассуждения.
   Правильно: `(in − cached)×p_in + cached×p_cached + out×p_out` (см. §5).

2. **Цена от провайдера уже есть, таблица цен — не основной источник.** `web_place_geocoding.py:667-674`
   уже читает `usage.cost/total_cost/cost_rub` и `usage.server_tool_use.web_search_requests` из ответа polza.
   Спека делает `pricing.json` главным, а фактическую цену провайдера игнорирует. Решение: цена провайдера —
   первична, таблица — запасной вариант и сверка (метрика расхождения C6).

3. **Контекст `perf` почти нигде не существует.** Состояние запроса создаёт только `ChatPerfMiddleware`
   и только для `POST /chat` (`perf.py:104`). Вызовы LLM из `/chat/destinations` (`chat.py:127`),
   `/chat/planning` (`chat.py:171`), `/trips/{id}/recognize-place` (`trips.py:510`) и `map-locations`
   (`trips.py:103`) пишутся без `request_id`, `perf.account()`/`call_index()` для них no-op. Спека
   перечисляет `/chat/prepare` как L3-запрос с LLM — но `prepare_trip` (`chat.py:184-205`) LLM не вызывает.

4. **`route_source` нельзя «дописать в contextvar» и получить его на вызовах.** `perf.event` копирует из
   состояния только 4 ключа: `request_id, user_id, trip_id, stage` (`perf.py:30`). Кроме того, путь
   становится известен *после* части вызовов: `route_intent` (`route_templates.py:76`) и `route_edit_intent`
   (`route_edit.py:104`) выполняются до `perf.bind(route_source=…)` (`route_templates.py:136`,
   `route_edit.py:117`, `orchestrator.py:33`). Решение: `route_source` атрибутируется на этапе отчёта
   join-ом по `request_id` с `request_completed` (туда `**state` уже попадает целиком, `perf.py:133`).

5. **`status=planned` ≠ «LLM собрала маршрут».** Статус ставится в трёх местах: ответ агента
   (`chat.py:364`), применение готового шаблона (`trips.py:493`) и ручное добавление места в черновик
   (`trips.py:660`). Отметки времени `planned_at` нет. Значит, P1/C5/C6 спеки «до `status=planned`» считаются
   неверно. Нужно отдельное событие `trip_planned` в `chat.py` с `first=true/false`.

6. **Смешение этапа и операции глубже, чем описано.** Кроме `label=stage` (`agent.py:616`) есть второй вызов
   с `label="planned"` (`agent.py:627`, принудительная сборка маршрута). Строка `planned` означает и
   «ход агента на этапе planned», и «досборка плана» — разделить невозможно. При этом `stage` уже пишется в
   каждое событие (`perf.bind(stage=…)` в `agent.py:593`, `chat.py:239`), поэтому новое измерение
   `funnel_stage` не нужно — нужно переименовать две метки в операции.

7. **LLM-судья на 3–5% прода противоречит правилу «тексты не храним».** Судье нужен текст ответа; в JSONL
   и PG спека тексты запрещает (§1, §7), а судья запускается «сутки, фоном» (§5). Решение: судья только на
   golden-наборе (тексты есть в фикстурах); прод-судья — опционально, синхронно в памяти, в фазе 4+.

8. **Метрики без решения и без данных.** T2 TTFT и T4 ток/с: стриминга нет (`llm.py:92`
   `streaming_enabled=False`), а `duration_ms` включает очередь провайдера — ток/с бессмысленен. C9/C13:
   Туту MCP не тарифицируется за вызов. C10 «₽/минута диалога»: сущности «сессия» нет. X9 «₽ за балл»:
   несопоставимые шкалы. Q10 HEAD по URL: в `TRIP_FORMAT` `url: null` (`agent.py:362`), а карточки веб-поиска
   уже проверяются `verified_cards`. X7/X8 — одна метрика (X8 = 1 − X7).

9. **Хранилище переусложнено.** Пять таблиц PG, батч JSONL→PG каждые 5 минут и `daily_metrics` с JSONB-ключом
   для приложения, где весь трафик — одна JSONL-ленточка в день. Отчёт за 7 дней по 29 дням JSONL
   (`perf.py:35`) считается за секунды. PG нужен только для истории > 29 дней и для связи с поездками.

10. **Покрытие путей неполное и в спеке.** Помимо `chat_consultation.py:149` и `web_place_geocoding.py:643`
    в polza ходит `city_cover_svg.py:129-134` (сейчас выключено `illustrations_enabled=False`). И «ноль правок
    в бизнес-логике» неверно: Q2–Q4 требуют снимка `AgentOutput` до `enforce_stages`, который мутирует объект
    на месте (`agent.py:653-684`). Правка маленькая (одна строка в `run_agent`), но она есть.

Отдельно: `perf.account` и `call_index` считают каждую попытку `_create`, включая отклонённые
`BadRequestError` (`llm.py:115`), поэтому `llm_calls` в `request_completed` = вызовы + повторы. Не ошибка,
но знаменатель X1 надо описывать честно.

---

## 2. Итоговый набор метрик

Обозначения источника: **есть** — поле существующего события; **новое** — поле/событие из §3.
Измерения по умолчанию: `operation`, `stage` (этап воронки), `route_source` (через join), `model`.

| ID | Метрика | Определение / формула | Измерения | Источник |
|---|---|---|---|---|
| T1 | Латентность вызова | p50/p95 `llm_call_completed.duration_ms` | operation, model | есть |
| T2 | Ошибки вызова | `count(status=error)/count(*)` | operation, error_type | есть |
| T3 | Отменённые вызовы | `count(status=cancelled)/count(*)` (таймауты `wait_for` 5/6/8 с) | operation | есть |
| T4 | Обрезка | `count(finish_reason="length")/count(*)` | operation, model | есть (только SDK-путь); новое для httpx |
| T5 | Повторы | `count(llm_retry)/count(operations)` | operation, reason | есть |
| T6 | Провал операции | `llm_operation_completed.outcome ∈ {invalid_json, schema_error, llm_error}` / операции | operation | новое |
| T7 | Доля кэша | `Σcached_tokens / Σinput_tokens` | operation, model | есть |
| T8 | E2E латентность | p50/p95 `request_completed.duration_ms` | endpoint | есть для `/chat`, новое для 4 путей |
| T9 | Накладные оркестрации | `duration_ms − llm_total_ms − tool_total_ms` (p50 доли) | endpoint | есть (производная) |
| T10 | Инструменты | p95 и доля ошибок `tool_call_completed` | tool_name, source | есть |
| C1 | Стоимость вызова | §5; `cost_rub`, `cost_source` | все | новое |
| C2 | Расход и доля | `Σcost_rub` и `Σcost_rub/Σвсего` | operation, model | новое (производная) |
| C3 | Стоимость хода `/chat` | p50/p95 `Σcost_rub` по `request_id` | stage, route_source | новое |
| C4 | Стоимость первого маршрута | `Σcost_rub(trip до первого trip_planned) / count(trip_planned first)` | route_source | новое |
| C5 | Доля веб-поиска | `Σcost(operation ∈ chat_web_search, map_web_search) / Σcost` | operation | новое |
| C6 | Качество учёта цены | `coverage = count(cost_source≠unknown)/count(*)`; `drift = |provider−table|/provider` | model | новое |
| C7 | Месячный темп | `Σcost за 7 дней × 30/7` | — | новое (производная) |
| X1 | Вызовов LLM на ход | `request_completed.llm_calls` (включая повторы) | stage | есть |
| X2 | Раунды инструментов на ход | `request_completed.tool_calls` | stage | есть |
| X3 | Токены на ход | p95 `request_completed.input_tokens + output_tokens` | stage | есть |
| X4 | Рост контекста | медиана `input_tokens` по корзинам `prompt_build.history_messages` | stage | есть |
| X5 | Детерминированные маршруты | `count(trip_planned first, route_source≠llm)/count(trip_planned first)` | route_source | новое |
| X6 | Продвижение по воронке | `count(ORDER[stage_out] > ORDER[stage])/count(/chat ходов)` | stage | есть (`postprocess_completed.stage_out`) |
| Q1 | Перехват этапа | `agent_postcheck.stage_model ≠ stage_out` | stage | новое |
| Q2 | Лишние вопросы | `agent_postcheck.reply_trimmed` (сработал `one_question`) | stage | новое |
| Q3 | Отброшенные кнопки | `quick_replies_in > quick_replies_out` | stage | новое |
| Q4 | Выдуманные id | id в `hotel_ids/ticket_ids/ticket_choice_ids`, которых нет в выдаче | stage | новое |
| Q5 | Структура плана | валидаторы V1–V5 (§6) на `trip_planned` | route_source | новое |
| Q6 | Геопокрытие | доля мест с координатами при `trip_planned` (V6) | route_source | новое |
| Q7 | Fallback описания | `route_description_fallback / (ready + fallback)` | — | есть |
| Q8 | Подтверждённость веб-мест | `verified / proposed` (карточки чата и `map_web_place_result`) | operation | есть для карты, новое для чата |
| P1 | Доход до маршрута | `count(trip first planned)/count(trip_created)` за когорту | entry (chat/prepare) | новое |
| P2 | Ходов до маршрута | медиана числа `/chat` по `trip_id` до первого `trip_planned` | route_source | новое (из событий) |
| P3 | Пересборки | `count(trip_planned first=false)/count(trip_planned first)` | route_source | новое |
| G1 | Golden pass rate | доля сценариев, все `expect` которых выполнены | operation | новое (офлайн) |
| G2 | Judge-балл | средний взвешенный балл и Δ к baseline, 95% бутстреп-CI | operation | новое (офлайн) |
| G3 | Δ стоимости golden | `Σcost_run / Σcost_baseline − 1` | operation | новое (офлайн) |

Что изменено относительно спеки:
- **Удалены**: T2 TTFT, T4 ток/с (нет стриминга), T10/T13 как метрики (оставлены диагностикой в
  `--group-by`-детализации), C7 экономия кэша (сливается с T7), C9/C13 (Туту бесплатен), C10, C11
  (вынесен в открытые вопросы), X3 спеки (слился с T5/T6), X8 (=1−X5), X9, Q10, Q12 (только golden), Q21/Q22
  (pairwise и разброс — флаги `eval_run.py`, не прод-метрики), P5 (гигиена БД, не LLM), P6/P7 (это алерты,
  а не метрики).
- **Слиты**: T8+T9+Q1 спеки → T5/T6 (повторы и итог операции); C5+C6 → C4; Q6–Q8 → Q5; Q9+Q13 → Q6/Q8.
- **Добавлены**: T3 отменённые вызовы (таймауты `wait_for` теряют usage, но вероятно оплачиваются),
  C6 покрытие/дрейф цены, Q4 выдуманные id (`pick_hotels`/`pick_tickets` молча отбрасывают чужие id,
  `agent.py:740,755` — дефект модели сейчас невидим), X4 через уже существующий `history_messages`.
- **Изменён Q11** (описание = множество мест): промпт `describe_plan` просит «одно предложение на день»,
  равенство множеств неверный критерий. Заменён на Q7 (fallback) + проверку «≥1 название из дня упомянуто»
  только в golden.

Пороги не входят в этот документ: первые 2 недели метрики собираются без алертов, пороги ставятся по
наблюдённому baseline (p95 + запас) в `app/eval/thresholds.py`.

---

## 3. Модель данных

### 3.1 Решение по хранилищу

- **Фазы 1–3: только JSONL** в существующих `agent_YYYY-MM-DD.jsonl` (`PERF_LOG_DIR`, 29 дней).
  Отдельный файл не заводим: один поток событий, `analyze_perf.py` продолжает работать.
- **Фаза 4: две таблицы PG** — суточный rollup для истории > 29 дней и итоги поездок для связи с `trips`.
  Посекундных `llm_calls` в PG нет: разбор инцидентов делается по JSONL.
- Альтернатива (PG сразу, как в спеке) отвергнута: требует миграции и фонового батча до того, как ясно,
  какие агрегаты нужны.

### 3.2 JSONL: события `schema_version = 2`

`perf.event` начинает добавлять `"schema_version": 2` в каждую запись. Записи без поля — v1; отчёт читает
обе версии (§7). Новые общие поля из контекста: `run_id`, `endpoint` (когда есть состояние).

Расширенное `llm_call_completed` (все пути: SDK и httpx):

| Поле | Тип | Источник |
|---|---|---|
| существующие | — | `duration_ms, status, error_type, model, attempt, label, input_tokens, output_tokens, reasoning_tokens, cached_tokens, finish_reason, response_model, tools_count, prompt_chars_by_role, tool_schema_chars` |
| `operation` | str | `llm_obs.operation_for(label)` |
| `transport` | `"sdk"`\|`"httpx"` | вызывающий код |
| `web_search_requests` | int\|null | `usage.server_tool_use.web_search_requests` |
| `cost_rub` | float\|null | §5 |
| `cost_source` | `provider`\|`override`\|`table`\|`unknown` | §5 |
| `cost_est_rub` | float\|null | расчёт по таблице, всегда при наличии цены (для C6 drift) |
| `prompt_hash` | str\|null | `sha256[:12]` статического шаблона, если операция зарегистрирована |
| `git_sha`, `config_hash` | str | `llm_obs.runtime_fingerprint()`, один раз на процесс |

Новые события:

```jsonc
// по одному на complete_json / post_chat-операцию
{"event":"llm_operation_completed","schema_version":2,"operation":"agent_turn","stage":"transport",
 "calls":2,"tool_rounds":1,"json_retries":0,"outcome":"ok",   // ok|invalid_json|schema_error|llm_error|cancelled
 "cost_rub":0.84,"cost_unknown_calls":0,"duration_ms":5120.3}
// run_agent, после enforce_stages
{"event":"agent_postcheck","stage":"ideas","stage_model":"transport","stage_out":"ideas",
 "reply_trimmed":true,"quick_replies_in":4,"quick_replies_out":2,"unknown_ids":0,"forced_plan":false}
// chat.py после apply_plan (и trips.py:493 с route_source=template_manual)
{"event":"trip_planned","trip_id":42,"route_source":"llm","first":true,"days_expected":3,"days":3,
 "items":14,"checks":{"V1":true,"V2":true,"V3":false,"V4":true,"V5":true},"geo_coverage":0.86}
// chat.py:236 (новая поездка из чата) и chat.py:197 (prepare)
{"event":"trip_created","trip_id":42,"entry":"chat"}   // entry: chat|prepare
```

Тексты, промпты, ответы модели в события не пишутся. Исключение, которое уже есть: `map_web_place_result`
пишет публичные названия POI (`web_place_geocoding.py:626`) — оставляем.

### 3.3 Распространение контекста (`app/perf.py`)

| Поле | Где задаётся | Как попадает в события |
|---|---|---|
| `request_id` | middleware (как сейчас) | копируется `event()` |
| `endpoint` | middleware: нормализованный путь (`/trips/{id}/map-locations`) | копируется `event()` |
| `user_id`, `trip_id`, `stage` | `perf.bind` (как сейчас) | копируется `event()` |
| `route_source` | `perf.bind` (как сейчас) | только в `request_completed`; на вызовы — join в отчёте |
| `run_id` | `perf.scope(run_id=…)` в `eval_run.py` | копируется `event()` |
| `operation` | аргумент `label` → `llm_obs.operation_for` | поле самого события, не contextvar |

Правки `perf.py` (фаза 1):
1. `event()` копирует ключи через `state.get(k)` из кортежа
   `("request_id", "user_id", "trip_id", "stage", "endpoint", "run_id")` и добавляет `schema_version`.
2. `ChatPerfMiddleware` трассирует пути по регулярке `_TRACED`:
   `^/chat(/destinations|/planning)?$` и `^/trips/\d+/(map-locations|recognize-place)$` (POST). Класс не
   переименовываем — `app/main.py:17` и `tests/test_perf.py` остаются как есть.
3. Новый `perf.scope(**fields)` — контекстный менеджер, создающий то же состояние вне HTTP (eval-прогоны,
   фоновые задачи). Middleware использует его внутри себя.

Переименование меток (фаза 1, единственная правка `agent.py` в этой фазе): `agent.py:616`
`label=stage` → `label="agent_turn"`; `agent.py:627` `label="planned"` → `label="agent_force_plan"`.
Для v1-логов `operation_for` отображает `discovery|ideas|transport|lodging` → `agent_turn`, а `planned` →
`agent_turn_or_force` (неразделимо; отчёт помечает это предупреждением).

Справочник операций: `agent_turn, agent_force_plan, chat_intent, chat_answer, chat_web_search,
map_web_search, route_intent, route_description, route_edit_intent, regional_hubs, destinations,
planning_chat, place_photo, judge, city_cover_svg`.

### 3.4 Postgres (фаза 4)

```python
# app/models.py — добавить
class LlmUsageDaily(Base):
    """Суточный агрегат вызовов LLM (история дольше 29 дней JSONL). Без текстов и user_id."""
    __tablename__ = "llm_usage_daily"
    __table_args__ = (UniqueConstraint("day", "operation", "stage", "route_source", "model",
                                       name="uq_llm_usage_daily_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    operation: Mapped[str] = mapped_column(String(40))
    stage: Mapped[str] = mapped_column(String(16), default="", server_default="")        # '' вместо NULL — для уникальности
    route_source: Mapped[str] = mapped_column(String(20), default="", server_default="")
    model: Mapped[str] = mapped_column(String(100))
    calls: Mapped[int] = mapped_column(Integer)
    errors: Mapped[int] = mapped_column(Integer)
    cancelled: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cached_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    web_search_requests: Mapped[int] = mapped_column(Integer)
    cost_rub: Mapped[float] = mapped_column(Numeric(12, 4))
    cost_unknown_calls: Mapped[int] = mapped_column(Integer)
    latency_p50_ms: Mapped[float | None] = mapped_column(Float)   # не агрегируется дальше — только для показа
    latency_p95_ms: Mapped[float | None] = mapped_column(Float)
    git_shas: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")


class TripOutcome(Base):
    """Итог поездки для воронки и стоимости маршрута; удаляется вместе с поездкой."""
    __tablename__ = "trip_outcomes"
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    entry: Mapped[str | None] = mapped_column(String(16))              # chat | prepare
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_planned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    route_source: Mapped[str | None] = mapped_column(String(20))
    turns_to_plan: Mapped[int | None] = mapped_column(Integer)
    llm_calls_to_plan: Mapped[int | None] = mapped_column(Integer)
    cost_to_plan_rub: Mapped[float | None] = mapped_column(Numeric(12, 4))
    rebuilds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    checks: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
```

Миграция `migrations/versions/0017_llm_metrics.py` (`down_revision = "0016"` — после `0016_email_delivery.py`):
`create_table` ×2, индекс `ix_llm_usage_daily_day`, уникальный ключ,
`ix_trip_outcomes_first_planned_at`; `downgrade` — `drop_table` ×2. В импорт `models.py` добавить `Numeric`.

Запись: `scripts/llm_rollup.py --day YYYY-MM-DD` (cron 03:10 UTC за вчера) читает JSONL, делает
`INSERT … ON CONFLICT (uq_llm_usage_daily_key) DO UPDATE` и `ON CONFLICT (trip_id) DO UPDATE` — идемпотентно,
можно перезапускать за любой день из 29.
Срок хранения: `llm_usage_daily` — 400 дней (`llm_rollup.py --prune` удаляет `day < today − 400`);
`trip_outcomes` живёт столько же, сколько поездка (`ON DELETE CASCADE` — удаление пользователя удаляет и
метрики). JSONL — 29 дней, как сейчас (`perf.py:35`).

---

## 4. Интерфейсы модулей

### 4.1 `app/llm_obs.py` (новый, без внешних зависимостей)

```python
"""Учёт вызовов LLM: usage, стоимость, операции, отпечаток конфигурации. Не бросает исключений наружу."""
SCHEMA_VERSION = 2
OPERATIONS: frozenset[str]

@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None
    web_search_requests: int | None = None
    provider_cost: float | None = None   # usage.cost (валюта — см. открытый вопрос 1)

@dataclass(frozen=True, slots=True)
class Price:                              # всё в ₽; токены — за 1 млн
    input_per_m: float
    output_per_m: float
    cached_per_m: float | None = None
    web_search: float | None = None       # за один web_search_request
    request: float | None = None          # фиксированная плата за запрос, если есть

def usage_from_openai(usage: object | None) -> Usage: ...        # объект openai CompletionUsage (+ model_extra)
def usage_from_payload(payload: dict) -> Usage: ...              # сырой JSON polza (httpx-пути)
def load_prices(path: Path | None = None) -> dict[str, Price]: ...  # кэш по mtime файла
def price_for(model: str) -> tuple[Price | None, str]: ...       # (цена, "override"|"table"|"unknown")
def estimate_cost(usage: Usage, price: Price) -> float: ...      # формула §5, чистая функция
def call_cost(model: str, usage: Usage) -> tuple[float | None, str, float | None]: ...
    # (cost_rub, cost_source, cost_est_rub)
def operation_for(label: str) -> str: ...
def register_prompt(operation: str, *parts: str) -> str: ...     # вызывается на уровне модуля, возвращает hash
def runtime_fingerprint() -> dict[str, str]: ...                  # {"git_sha", "config_hash"}, lru_cache
def call_fields(model: str, usage: Usage, *, label: str, transport: str) -> dict: ...
    # поля для trace.update() внутри perf.span("llm_call"); при любой ошибке возвращает {}

class OperationTrace:                     # счётчики одной операции
    calls: int; tool_rounds: int; json_retries: int; cost_rub: float; cost_unknown_calls: int; outcome: str
    def add_call(self, fields: dict) -> None: ...

@contextmanager
def operation(label: str, **fields) -> Iterator[OperationTrace]: ...
    # ставит contextvar текущей операции; на выходе пишет llm_operation_completed;
    # CancelledError → outcome="cancelled", LLMError → "llm_error" (если не задан точнее)

def record_agent_postcheck(stage: str, before: "AgentOutput", after: "AgentOutput", unknown_ids: int,
                           *, forced_plan: bool) -> None: ...
def record_trip_planned(trip_id: int, plan: "TripPlan", items: Sequence, *, route_source: str | None,
                        expected_days: int | None, first: bool) -> None: ...
```

Встраивание (фаза 1): в `llm._create` после разбора `usage` — `trace.update(llm_obs.call_fields(...))`;
в `complete_json` тело оборачивается в `with llm_obs.operation(label) as op:`, счётчики `rounds`/`bad_json`
пишутся в `op`. Сигнатуры `_create`/`complete_json` не меняются.

Конфиг (`app/config.py`, фаза 1):
```python
llm_prices_path: str = ""                          # пусто → $PERF_LOG_DIR/llm_prices.json
llm_price_overrides: dict[str, dict[str, float]] = {}   # {"qwen/qwen3.8-flash": {"input_per_m": 10, ...}}
git_sha: str = "unknown"                           # GIT_SHA из docker-compose
judge_model: str = "qwen/qwen3.8-flash"            # фаза 3
```

### 4.2 `app/llm_transport.py` (новый)

```python
"""Единый httpx-вызов chat/completions polza для путей мимо openai SDK (веб-поиск, судья, SVG)."""
async def post_chat(payload: dict, *, label: str, timeout: float,
                    client: httpx.AsyncClient | None = None) -> dict:
    """POST {llm_base_url}/chat/completions. Возвращает JSON ответа.
    Внутри: perf.span("llm_call", transport="httpx", model=payload["model"], label=label) + call_fields,
    perf.account("llm", …). Исключения httpx пробрасываются без изменений — вызывающий код
    (chat_consultation.py:162-173, web_place_geocoding.py:714-720) их уже обрабатывает."""
```
- `client` передаётся, когда у вызывающего свои настройки (`web_place_geocoding.py:803`: User-Agent,
  `follow_redirects=False`); семафор `_slots` и `asyncio.timeout` остаются снаружи.
- `llm.py` на httpx **не переводим** (спека предлагала): там логика отключения параметров на
  `BadRequestError` и SDK-таймауты; единая точка учёта — `llm_obs.call_fields`, общая для обоих транспортов.
- Внешний span `map_web_search` в `web_place_geocoding.py` остаётся (его диагностика нужна), внутри него
  появляется `llm_call` с `label="map_web_search"`; ручной разбор `usage_*` (строки 667-674) удаляется.

### 4.3 `app/eval/validators.py` (новый; пакет `app/eval/` — единственный подпакет, так как в нём и
прод-валидаторы, и офлайн-код судьи; всё остальное плоско в `app/`)

```python
@dataclass(frozen=True, slots=True)
class Check:
    id: str            # "V1".."V8"
    passed: bool
    detail: str = ""   # без пользовательского текста: числа, номера дней

def check_plan(plan: TripPlan, *, expected_days: int | None) -> list[Check]: ...          # V1–V5
def check_geo(items: Iterable[Mapping | TripItem]) -> tuple[Check, float | None]: ...     # V6, доля
def check_agent_output(before: AgentOutput, after: AgentOutput, *, stage_in: str) -> list[Check]: ...  # V7a–c
def count_unknown_ids(output: AgentOutput, hotel_search: dict | None, ticket_searches: dict,
                      shown_tickets: dict) -> int: ...                                      # V8
def as_flags(checks: Iterable[Check]) -> dict[str, bool]: ...
```
Чистые функции, без IO и без LLM. Снимок: в `run_agent` перед `agent.py:637`
`before = output.model_copy(deep=True)`.

### 4.4 `app/eval/judge.py` (новый, фаза 3)

```python
RUBRIC_VERSION = "j1"
CRITERIA = {"relevance": 0.3, "grounded": 0.4, "rules": 0.2, "language": 0.1}

@dataclass(frozen=True, slots=True)
class Verdict:
    scores: dict[str, int]   # 1..5 по критериям
    total: float             # взвешенное среднее
    model: str
    rubric: str
    cached: bool

def cache_key(kind: str, artifact: str, context: dict, model: str) -> str: ...
def parse_verdict(raw: dict) -> dict[str, int] | None: ...        # None, если критерий вне 1..5 или пропущен
async def judge(kind: Literal["chat_reply", "plan"], artifact: str, context: dict,
                *, model: str | None = None, cache_path: Path | None = None) -> Verdict | None: ...
```
Вызов модели — через `llm_transport.post_chat` (у `complete_json` модель зашита в `settings.llm_model`,
`llm.py:70`, а судье нужна своя). Кэш — stdlib `sqlite3` в `eval/.cache/judge.sqlite3` (как
`verified_web_places` в `web_place_geocoding.py:119-129`).

---

## 5. Модель стоимости

**Источник 1 (основной): цена провайдера.** `usage.cost` из ответа polza. В SDK-пути поле не описано в типах
openai, но доступно через `usage.model_extra["cost"]` (pydantic, `extra="allow"`). Принимается только
`int|float`, конечное, `≥ 0` (как уже сделано в `web_place_geocoding.py:670`). `cost_source="provider"`.
Валидация в фазе 1: на одном реальном вызове убедиться, что поле есть и что это ₽ (открытый вопрос 1).

**Источник 2: таблица цен.** `scripts/llm_prices.py` → `GET {llm_base_url}/models?type=chat&include_providers=true`
(тот же эндпоинт, что в `scripts/check_models.py:24`; сам `check_models.py` цены не разбирает — формат
`pricing` неизвестен, парсер обязан быть защитным: неизвестные ключи игнорировать, модель без цены
пропускать). Результат — файл `$PERF_LOG_DIR/llm_prices.json`:
```json
{"fetched_at": "2026-12-05T03:00:00Z", "currency": "RUB",
 "models": {"qwen/qwen3.8-flash": {"input_per_m": 0, "output_per_m": 0, "cached_per_m": null,
                                    "web_search": null, "request": null}}}
```
Файл, а не таблица: читается без БД (фаза 1 и офлайн-отчёт), обновляется cron-ом раз в сутки, переживает
рестарт. Если у модели несколько провайдеров — берётся максимум (консервативно; фактический провайдер
неизвестен из-за `allow_fallbacks`, `llm.py:82`). Переопределения — `LLM_PRICE_OVERRIDES` (JSON в env),
`cost_source="override"`, приоритет над файлом.

**Формула** (`estimate_cost`, все токены — `None → 0`):
```
uncached = max(input_tokens − cached_tokens, 0)
cost = uncached        × input_per_m / 1e6
     + cached_tokens   × (cached_per_m ?? input_per_m) / 1e6
     + output_tokens   × output_per_m / 1e6          # reasoning_tokens уже внутри output_tokens
     + (web_search_requests ?? 0) × (web_search ?? 0)
     + (request ?? 0)
```
Итог: `cost_rub = provider_cost if есть else estimate(override|table)`. `cost_est_rub` пишется всегда, когда
есть цена — для C6 drift.

**Цена неизвестна**: `cost_rub=null`, `cost_source="unknown"`, вызов считается в `cost_unknown_calls`;
в отчёте суммы помечаются «≥» и показывается покрытие C6. Если `web_search_requests>0`, а цены поиска нет —
`cost_source="table"`, но добавляется флаг `cost_partial=true`.
**Отменённые вызовы** (`wait_for`, status `cancelled`): usage отсутствует → `unknown`; отчёт выводит их
отдельно (T3), не оценивая.
**Бэкфилл**: для v1-записей с токенами отчёт считает `estimate_cost` по текущей таблице и помечает
`cost_source="table_backfill"`.

---

## 6. Качество

### 6.1 Детерминированные валидаторы (0 дополнительных вызовов LLM)

| ID | Проверка | Критерий прохождения | Артефакт / момент |
|---|---|---|---|
| V1 | Число дней | `len(days) == expected_days` (если известно из брифа) | `TripPlan`, `trip_planned` |
| V2 | Нумерация дней | `{d.day} == {1..N}` | `TripPlan` |
| V3 | Плотность | каждый день: `2 ≤ len(items) ≤ 8` (промпт просит 3–6, `agent.py:336`; допуск на заезд/выезд) | `TripPlan` |
| V4 | Время | `start_time` неубывающее внутри дня; `None` пропускаются | `TripPlan` |
| V5 | Дубли | нет совпадающих `title.casefold()` в разных днях (кроме `kind ∈ {transport, stay}`) | `TripPlan` |
| V6 | Геопокрытие | доля `kind ∈ {place, activity}` с `location_name` и `lat/lon`; pass при ≥ 0.8 | `TripItem` после `apply_plan` |
| V7a | Этап | `before.stage == after.stage` | `AgentOutput` до/после `enforce_stages` |
| V7b | Один вопрос | `before.reply == after.reply` | там же |
| V7c | Кнопки | `len(after.quick_replies) == len(before.quick_replies)` | там же |
| V8 | Выдуманные id | 0 id вне выдачи поиска | `AgentOutput` + `hotel_search`/`ticket_searches`/`meta.tickets` |

Существующие события, тоже без LLM: Q7 (`route_description_*`), Q8 (`map_web_place_result.status`;
для чата — новое событие `chat_web_search_result` с полями `cards_proposed`, `cards_verified`).
**Все Q1–Q8 и V1–V8 не требуют ни одного дополнительного вызова LLM**; LLM нужен только для G2 (судья).

### 6.2 LLM-судья (только golden, фаза 3)

- Рубрика `j1`, 4 критерия (веса в `CRITERIA`): релевантность запросу и этапу; опора на данные (нет
  выдуманных цен/часов/брони/мест — главный, 0.4); соблюдение правил (один вопрос, не обещает бронь);
  язык и тон. Ответ судьи: JSON `{"relevance":1-5,"grounded":1-5,"rules":1-5,"language":1-5}` без пояснений
  (дешевле и устойчивее к парсингу); невалидный ответ → `None`, не 0.
- Контекст судье: сообщение пользователя, этап, бриф, фикстуры поиска (для `grounded`). Без истории
  длиннее 4 сообщений.
- Модель: `settings.judge_model` (по умолчанию `qwen/qwen3.8-flash`, `temperature=0`,
  `reasoning: {"effort": "none"}`). Если судья = модель-кандидат, отчёт печатает предупреждение
  о самооценке.
- Сэмплинг: 100% golden-сценариев с `"judge": true`; в проде — 0% (см. критику п. 7).
- Ключ кэша: `sha256(RUBRIC_VERSION | kind | model | artifact | json(context, sort_keys))`. Смена рубрики
  или модели судьи инвалидирует кэш автоматически.

### 6.3 Golden-набор

```
eval/
  golden/<operation>/<scenario_id>.json   # в git; только синтетические диалоги, без данных пользователей
  baselines/<model-slug>.json             # в git; итог eval_run, принятый как эталон
  runs/                                   # .gitignore; все прогоны
  .cache/                                 # .gitignore; кэш судьи
scripts/eval_run.py                       # --suite all|<operation> --repeats 1 --baseline <file> --format all|md|json|html
```
Схема сценария (`version: 1`):
```jsonc
{
  "version": 1,
  "id": "agent_turn.transport.outbound_basic",
  "operation": "agent_turn",                      // agent_turn | agent_force_plan | chat_intent | chat_answer |
                                                  // route_intent | route_description | destinations
  "input": {
    "message": "Давай поездом",
    "history": [{"role": "assistant", "content": "…"}],
    "trip": {"stage": "transport", "brief": {"destination": "Казань", "origin": "Москва", "days": 3},
             "meta": {}, "items": []},
    "user_preferences": {}
  },
  "tool_fixtures": {"search_tickets": "fixtures/tickets_msk_kzn.json"},   // подменяют prefetch.search
  "expect": {
    "outcome": "ok",
    "stage_out_in": ["transport"],
    "intent": null,                               // для chat_intent: "plan" | "answer"
    "plan_days": null,
    "checks_pass": ["V7a", "V8"],
    "reply_must_not_match": ["забронировал", "\\d+\\s*₽(?!.*Туту)"],
    "max_calls": 2,
    "max_cost_rub": 1.5
  },
  "judge": true
}
```
Исполнение: `run_agent` вызывается напрямую с транзиентными `User`/`Trip` (он не обращается к БД);
`app.prefetch.search` подменяется фикстурами; всё под `perf.scope(run_id=…)`, события пишутся в
`eval/runs/<run_id>/` (`PERF_LOG_DIR` переопределяется). Шаблонные пути (`orchestrator.plan`) требуют БД и
в golden v1 не входят. Старт: 30 сценариев (agent_turn по 4 этапам ×4, force_plan 3, chat_intent 6,
chat_answer 3, route_description 2).

### 6.4 Как добавить метрику / проверку / формат отчёта

Eval собран из трёх реестров. Раннер (`scripts/eval_run.py`) и рендереры при расширении не правятся.
`report.json` (`schema: eval_run/2`) хранит старые ключи `metrics` (как в `eval_run/1`, их читают
baseline и `llm_alerts`), а также `metric_values` и `metric_docs`, которые строятся из реестра.
Baseline в формате `eval_run/1` сравнивается по старым ключам (`metrics.values_of`).

**Метрика** — одна запись в `METRICS` (`app/eval/metrics.py`). Значение попадает в `metrics`,
`metric_values` и `metric_docs`, в таблицу раздела `section` в md/html, а при заданном `compare_as` —
в сравнение с baseline:
```python
Metric(id="latency_p50", title="латентность сценария, p50", section="cost", unit="ms",
       direction="lower", short="медиана времени сценария",
       compute=lambda c: percentile([r["latency_ms"] for r in c.results], .5)),
# с CI и сравнением: samples — значения по сценариям, value = их среднее, CI — бутстреп
Metric(id="G4", title="G4 ...", section="summary", ci=True, samples=lambda c: [...],
       compare_as="G4_...", short="...", definition="длинный текст → строка в легенде"),
```
Если метрике нужны данные, которых нет в `Context`, добавьте поле в `build_context()`.

**Проверка** V* — запись в `CHECKS` (`app/eval/checks.py`) и функция. Проверка сразу доступна
в `expect.checks_pass`, считается и попадает в легенды обоих отчётов (`llm_obs.VALIDATOR_DOCS`):
```python
"V9": CheckSpec("ответ короче 2000 символов",
                lambda e: (e.get("reply_len") or 0) < 2000, "postcheck"),  # по agent_postcheck
"V10": CheckSpec("не больше 5 дней",
                 lambda days, expected: Check("V10", len(days) <= 5), "plan"),  # в check_plan
```
**Правило expect** — запись в `EXPECT_RULES`: `ExpectRule(key, title, validate, check)`.
`validate(value, scenario)` возвращает ошибки схемы, `check(value, observed)` — провалы вида `"поле=значение"`.

**Формат отчёта** — один файл `app/eval/renderers/<fmt>.py` с функцией `render(report) -> str`. Модуль
находится сам: появляется `--format <fmt>`, и файл `report.<fmt>` пишется в каталог прогона. Текстовые
форматы берут содержимое из `document.build(report)`, поэтому числа и разделы в них совпадают:
```python
from app.eval.renderers import document as D
from app.eval.renderers.tables import markdown_table

def render(report: dict) -> str:   # app/eval/renderers/txt.py
    return "\n".join(b.text if not isinstance(b, D.Table) else "\n".join(markdown_table(b.header, b.rows))
                     for b in D.build(report)) + "\n"
```
Markdown-таблицы `scripts/llm_report.py` строит тем же хелпером `tables.markdown_table`.

---

## 7. Контракт отчёта `scripts/llm_report.py`

```
python scripts/llm_report.py [--log-dir DIR] [--since 7d|24h|2026-12-01] [--until 2026-12-05]
                             [--group-by operation|stage|route_source|model|endpoint] [--format md|json]
                             [--prices PATH] [--strict]
```
- `--log-dir` по умолчанию `$PERF_LOG_DIR` или `/app/logs`; `--since` по умолчанию `7d`;
  `--group-by` по умолчанию `operation`; `stage` — этап воронки.
- Только stdlib; переиспользует `llm_obs.operation_for/estimate_cost/load_prices` и процентиль как в
  `analyze_perf.py:19-21` (одинаковые числа в обоих скриптах).

Разделы Markdown (в этом порядке): заголовок (период, файлы, записей, доля v1, git_sha и модели в окне);
Технические (T1–T6 по группе); Стоимость (C2 по группе, итого, C3, C5, C7, покрытие C6, drift);
Сложность (X1–X4, X6 по этапам); Пути маршрута (X5, C4 по `route_source`); Качество (Q1–Q8);
Воронка (P1–P3); Предупреждения.

JSON (`report_schema_version: 1`):
```jsonc
{"report_schema_version": 1,
 "period": {"from": "2026-11-28T00:00:00Z", "to": "2026-12-05T00:00:00Z"},
 "input": {"files": 7, "records": 48211, "bad_lines": 2, "v1_records": 30110, "git_shas": ["c686cbd"]},
 "group_by": "operation",
 "groups": [{"key": "agent_turn", "calls": 812, "errors": 4, "cancelled": 0, "truncated": 0, "retries": 3,
             "latency_ms": {"p50": 3100.0, "p95": 9800.0}, "outcomes": {"ok": 798, "invalid_json": 2},
             "tokens": {"input": 0, "cached": 0, "output": 0}, "cache_ratio": 0.41,
             "cost_rub": 412.7, "cost_share": 0.38, "cost_unknown_calls": 0}],
 "totals": {"cost_rub": 1083.2, "cost_lower_bound": false, "cost_coverage": 0.997,
            "cost_drift_p50": 0.03, "monthly_run_rate_rub": 4642.3},
 "turns": {"ideas": {"turns": 210, "cost_p50": 0.31, "cost_p95": 1.2, "llm_calls_p50": 1, "advance_rate": 0.42}},
 "routes": {"llm": {"first_plans": 40, "cost_per_plan_rub": 9.8}, "template": {"first_plans": 61}},
 "quality": {"stage_override": 0.04, "reply_trimmed": 0.07, "unknown_ids": 0.01,
             "plan_checks": {"V1": 1.0, "V3": 0.95}, "geo_coverage_p50": 0.9, "web_verified": 0.71},
 "funnel": {"trips_created": 140, "reached_plan": 101, "turns_to_plan_p50": 3, "rebuild_rate": 0.4},
 "warnings": ["planned: v1 label ambiguous (agent_turn vs force_plan) for 1203 records"]}
```
Поля, для которых нет данных, — `null`, а не 0.

Коды выхода: `0` — отчёт построен; `1` — ошибка аргументов/нечитаемый каталог; `2` — в окне нет ни одной
записи (печатается пустой отчёт в выбранном формате с `warnings: ["no records"]` — чтобы cron отличал
«тишину» от сбоя); `3` — только с `--strict`: покрытие стоимости < 0.95 или встречен
`schema_version > 2`. Битые строки JSON пропускаются и считаются в `bad_lines` (как `analyze_perf.py:13`).

---

## 8. План тестов

Стиль — как в репо: `unittest.TestCase`/`IsolatedAsyncioTestCase`, запуск `pytest`, без сети и без
Postgres; `perf._dir` подменяется на `tempfile` (как в `tests/test_perf.py`). Условие каждой фазы: весь
существующий набор зелёный (в задаче указано 75 тестов; `grep "def test" tests/*.py` даёт 122 — перед
фазой 1 зафиксировать фактическое число прогоном `pytest -q` как baseline).

| Файл | Тесты |
|---|---|
| `tests/test_llm_obs.py` | `test_cost_provider_reported_wins_over_table`, `test_cost_cached_tokens_not_double_counted` (1000 in / 400 cached / 100 out, ожидание посчитано руками), `test_cost_reasoning_not_added_twice`, `test_cost_cached_price_missing_falls_back_to_input_price`, `test_cost_web_search_requests_priced`, `test_cost_partial_when_search_price_missing`, `test_cost_unknown_model_returns_none_and_unknown_source`, `test_override_beats_table`, `test_provider_cost_rejects_nan_negative_bool`, `test_usage_from_openai_missing_details`, `test_usage_from_openai_reads_model_extra_cost`, `test_usage_from_payload_polza_server_tool_use`, `test_operation_for_maps_v1_stage_labels`, `test_load_prices_ignores_unknown_pricing_shapes`, `test_call_fields_never_raises`, `test_runtime_fingerprint_stable_and_settings_sensitive` |
| `tests/test_perf_scope.py` | `test_event_has_schema_version`, `test_scope_outside_http_sets_run_id`, `test_middleware_traces_destinations_and_recognize_place`, `test_middleware_ignores_get_and_untraced_paths`, `test_event_tolerates_state_without_new_keys` |
| `tests/test_llm_instrumentation.py` (фейк через `patch("app.llm._get_client")`) | `test_create_emits_operation_cost_and_transport_sdk`, `test_complete_json_operation_counts_tool_rounds`, `test_invalid_json_twice_outcome_invalid_json`, `test_bad_request_retry_counted_once_in_operation`, `test_cancelled_call_outcome_cancelled`, `test_operation_record_has_no_message_text` |
| `tests/test_llm_transport.py` (`httpx.MockTransport`) | `test_post_chat_emits_llm_call_with_web_search_cost`, `test_post_chat_http_error_reraised_and_logged_error`, `test_post_chat_uses_passed_client` |
| `tests/test_validators.py` | `test_v1_days_match`, `test_v1_unknown_expected_days_skipped`, `test_v2_gap_in_day_numbers`, `test_v3_bounds_inclusive`, `test_v4_non_monotonic_time_fails`, `test_v4_none_times_ignored`, `test_v5_duplicate_titles_casefold_across_days`, `test_v5_transport_and_stay_exempt`, `test_v6_excludes_notes_and_null_location`, `test_v6_empty_plan_returns_none`, `test_v7_stage_override_detected`, `test_v7_one_question_trim_detected`, `test_v7_buttons_dropped`, `test_v8_unknown_hotel_and_ticket_ids`, `test_v8_none_lists_ok` |
| `tests/test_llm_report.py` (фикстуры `tests/fixtures/llm_logs/agent_2026-12-0{1,2}.jsonl`: v1+v2, битая строка, отменённый вызов, вызов без цены) | `test_empty_dir_exit_2_and_empty_json`, `test_bad_lines_counted_not_fatal`, `test_group_by_stage_and_operation`, `test_percentiles_match_analyze_perf`, `test_route_source_joined_from_request_completed`, `test_cost_per_first_plan_by_route_source`, `test_v1_backfill_cost_marked`, `test_strict_low_coverage_exit_3`, `test_since_relative_and_absolute`, `test_markdown_snapshot` (эталон `tests/fixtures/llm_report_expected.md`) |
| `tests/test_judge.py` | `test_cache_key_changes_with_model_and_rubric`, `test_parse_verdict_rejects_out_of_range`, `test_weighted_total`, `test_cached_verdict_no_http` |
| `tests/test_golden_schema.py` | `test_all_scenarios_valid`, `test_fixture_paths_exist`, `test_ids_unique` |

---

## 9. Фазы

**Ф1. Учёт и деньги — M. Без Postgres.**
Файлы: новые `app/llm_obs.py`, `app/llm_transport.py`, `scripts/llm_prices.py`, `scripts/llm_report.py`
(разделы техника/стоимость/сложность), тесты `test_llm_obs`, `test_perf_scope`, `test_llm_instrumentation`,
`test_llm_transport`, `test_llm_report` + фикстуры. Правки: `app/perf.py`, `app/llm.py`,
`app/chat_consultation.py:148-156`, `app/web_place_geocoding.py:643-674`, `app/agent.py:616,627` (метки),
`app/config.py`, `docker-compose.yml` + `scripts/deploy.sh` (`GIT_SHA`).
Приёмка: каждый `llm_call_completed` за сутки имеет `operation`, `cost_source`; покрытие C6 ≥ 95% или
известна причина; drift провайдер/таблица измерен; `llm_report.py --since 1d` работает на прод-логах;
`analyze_perf.py` выдаёт те же группы; тесты зелёные.
Почему без PG: всё нужное уже в JSONL; отчёт можно гонять на копии логов локально; тесты репо не
поднимают БД — не нужны новые фикстуры; нет миграции и координации деплоя.
Зависимости: нет.

**Ф2. Валидаторы и воронка — M.**
Файлы: новые `app/eval/__init__.py`, `app/eval/validators.py`, `tests/test_validators.py`.
Правки: `app/agent.py` (снимок перед `enforce_stages`, `record_agent_postcheck`), `app/routers/chat.py`
(`trip_created` на 236/197, `trip_planned` после 363-364), `app/routers/trips.py:493` (`trip_planned`
с `route_source="template_manual"`), `chat_consultation.py` (событие `chat_web_search_result`),
`scripts/llm_report.py` (разделы «Качество», «Пути», «Воронка»).
Приёмка: каждый `trip_planned` содержит `checks` и `geo_coverage`; отчёт показывает Q1–Q8, P1–P3, C4;
латентность `/chat` p50 не выросла больше чем на 5 мс (валидаторы — чистый Python).
Зависимости: Ф1 (`operation`, `cost_rub`).

**Ф3. Golden и судья — L.**
Файлы: новые `app/eval/judge.py`, `scripts/eval_run.py`, `eval/golden/**`, `eval/fixtures/**`,
`eval/baselines/<model>.json`, `tests/test_judge.py`, `tests/test_golden_schema.py`; `.gitignore`
(`eval/runs/`, `eval/.cache/`).
Приёмка: `eval_run.py --suite all` на текущей модели даёт G1/G2/G3 и сохраняет baseline; повторный прогон
с тёплым кэшем судьи не делает вызовов судьи; сравнение двух моделей (qwen3.8-flash vs кандидат) выдаёт
таблицу Δ pass/judge/cost.
Зависимости: Ф1 (`perf.scope`, `post_chat`); от Ф2 — только валидаторы V1–V8 для `checks_pass`
(можно начинать параллельно, интеграция после Ф2).

**Ф4. История и автоматизация — S/M.**
Файлы: `app/models.py` (+2 модели), `migrations/versions/0017_llm_metrics.py`, `scripts/llm_rollup.py`,
`app/eval/thresholds.py`, cron (хост или контейнер — открытый вопрос), алерт в Telegram через существующий
`app/telegram_bot.py` (если подтвердят).
Приёмка: rollup идемпотентен (два запуска за день → те же строки); `--prune` удаляет только старше 400 дней;
удаление поездки удаляет `trip_outcomes`; ежедневный отчёт и алерты по порогам, выставленным по 2 неделям
данных Ф1–Ф2.
Зависимости: Ф2.

---

## 10. Риски

1. **`usage.cost` у polza отсутствует, в другой валюте или не включает веб-поиск.** Вся денежная часть
   опирается на это. Митигация: в Ф1 пишем и `cost_rub`, и `cost_est_rub`; первым делом проверяем на реальных
   вызовах обоих транспортов; C6 drift показывает расхождение; таблица + overrides как запасной путь.
2. **Наблюдаемость ломает горячий путь `llm._create`.** Митигация: `call_fields`/`operation` ловят все
   исключения и возвращают пустое; тест `test_call_fields_never_raises`; никакого IO кроме существующего
   `perf.event`; не больше 3 новых событий на ход.
3. **Недосчёт стоимости из-за отменённых вызовов** (`wait_for` 5/6/8 с в `route_templates.py:76,103`,
   `route_edit.py:104`). Провайдер, вероятно, списывает, а usage мы не видим. Митигация: T3 отдельной строкой;
   если доля > 2% — поднимать таймаут или убирать вызов, а не оценивать стоимость вслепую.
4. **Golden нестабилен** (`llm_temperature=0.4`, внешние данные). Митигация: фикстуры вместо Туту/OSM,
   `--repeats 3` для решений о смене модели, сравнение по CI, а не по точке.
5. **Утечка персональных данных в логи/фикстуры.** Митигация: в события — только числа, enum и хэши;
   golden — только синтетика (ревью при PR); тест `test_perf` уже проверяет отсутствие тела ответа —
   добавить такой же для `llm_operation_completed`.

---

## 11. Открытые вопросы

1. ~~Возвращает ли polza `usage.cost` на `/chat/completions`, в рублях ли, и включён ли в него веб-поиск?~~
   **Проверено 2026-12-05, см. §12: да, да, да.**
2. Каков месячный бюджет на LLM (₽) — нужен для порога C7?
3. Куда слать алерты: Telegram-бот в чат владельца (какой `chat_id`) или достаточно ежедневного отчёта?
4. Можно ли передавать `GIT_SHA` в контейнер через `deploy.sh`/`docker-compose.yml`?
5. Кто пишет и ревьюит golden-сценарии, и допустимо ли брать за основу обезличенные реальные диалоги?
6. Нужна ли стоимость на пользователя (топ-N для квот) — это требует `user_id` в агрегатах PG?

---

## 12. Проверка open question 1: реальные ответы polza (2026-12-05)

Метод: два живых вызова `POST /chat/completions` моделью `qwen/qwen3.8-flash`
(обычный и с web-плагином) + `GET /models?type=chat&include_providers=true`.
Ключ передавался файлом, в логи не попадал.

**1. Стоимость есть, валюта — рубли.** В `usage` приходят `cost_rub` и `cost`,
значения совпадают (0.00071921), поле `cost_rub` однозначно называет валюту.
Каталог это подтверждает: `providers[].pricing.currency = "RUB"`.

**2. Веб-поиск уже включён в общую стоимость.** Вызов с плагином:

```
usage.cost_rub = 0.5163875
usage.plugins.web.total_cost_rub = 0.5
usage.plugins.web.operations[0] = {"operation":"web_search","latency_ms":8364,"cost_rub":0.5}
usage.server_tool_use.web_search_requests = 1
prompt_tokens=250, completion_tokens=214, cached_tokens=0
```

`0.5163875 − 0.5 = 0.0163875` — это ровно стоимость токенов.
Следствие для Ф1: **если `cost_rub` от провайдера есть, `web_search` повторно
не добавляем**; `estimate_cost` добавляет его только в табличном расчёте,
потому что таблица цен поиска не содержит. Иначе двойной счёт денег.

**3. Формат прайса в каталоге — строки.** `providers[].pricing`:

```json
{"prompt_per_million":"17.98200000","completion_per_million":"59.94000000",
 "input_cache_read_per_million":"3.59640000","currency":"RUB"}
```

Значения — строки: `llm_prices.py` обязан делать `float()` и пропускать модель
без `pricing`. Провайдеров у модели несколько с разными ценами, а в ответе
провайдер не указан → оценка по таблице = **максимум по провайдерам**
(консервативно), расхождение ловит C6 drift.

**4. Замер drift на реальном вызове.** Табличная оценка по
`featherless/fp8` (тот провайдер, чей прайс виден первым): 31 токен
входа × 17.982 + 3 токена выхода × 59.94 = 0.000737 ₽; фактически списано
0.00071921 ₽ → drift −2.4%. То есть порядок верный, но точность требует
цены конкретного провайдера; для этого и нужен C6.

**5. Новые поля, которых нет в дизайне.** В `usage` есть
`prompt_tokens_details.cache_write_tokens` (кэш-запись), а в прайсе цены
`cache_write` нет → считать её по цене входа. Также в каталоге у каждого
провайдера есть `capabilities.tools/json_object` со `status`
(`supported|rejected`), полезно для объяснения `llm_retry(reason=unsupported_parameter)`.

Итог: §5 дизайна в силе, с тремя правками — не дублировать стоимость поиска,
парсить строки, учитывать `cache_write_tokens`.
