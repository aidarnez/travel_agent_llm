# Спецификация: метрики и оценка прогонов LLM в Remanso

Статус: черновик для обсуждения. Автор: консультант (внешнее ревью).
Дата: 2026-12-04. Целевые файлы: `app/llm.py`, `app/perf.py`, `app/agent.py`,
`app/orchestrator.py`, `app/chat_consultation.py`, `app/web_place_geocoding.py`,
`app/routers/chat.py`, `app/routers/trips.py`, `scripts/`.

---

## 1. Зачем это и чего не хватает сейчас

В проекте уже есть хороший «фундамент наблюдаемости»: `app/perf.py` пишет
события в JSONL по дням, `X-Request-ID` возвращается клиенту, `llm.py:90`
оборачивает каждый вызов модели в `perf.span("llm_call")` с токенами,
латентностью и `label`, `scripts/analyze_perf.py` считает mean/p50/p90/p95.

Проблема не в отсутствии данных, а в **отсутствии модели измерений**:

1. **Метрики центрированы на вызов, а не на результат.** Мы знаем «средняя
   латентность `llm_call` = X», но не знаем «сколько стоит довести поездку до
   готового маршрута» и «какая доля поездок дошла до маршрута».
2. **Нет денег.** `llm.py` не читает `usage.cost`, таблицы цен нет; стоимость
   снимается только в `web_place_geocoding.py:668` вручную.
3. **Нет качества.** Валидность схемы, обрезка по `finish_reason=length`,
   нарушения переходов этапов (`enforce_stages`), выдуманные POI — не
   измеряются. Регрессия после смены модели или промпта видна только «на глаз».
4. **Нет сравнения.** Нет сущности «прогон» с зафиксированными моделью,
   промптом, конфигом и `git_sha`, поэтому нельзя сравнить qwen3.8-flash с
   DeepSeek V4 Flash (PR #13) или «до/после» правки промпта.
5. **Покрытие неполное.** Два из четырёх путей к модели идут мимо `llm.py`:
   `chat_consultation.py:149` (веб-поиск в чате, вообще без метрик) и
   `web_place_geocoding.py:643` (свои метрики, но не в общей модели).
6. **Смешаны две разные оси.** `agent.py:616` передаёт `label=stage`
   (discovery/ideas/transport/lodging/planned), а остальные — имена операций
   (`chat_intent`, `route_intent`, …). В одном измерении лежат этап воронки и
   операция — агрегировать по ним вместе нельзя.

### Принципы, на которых строится набор метрик

- **Метрика без решения не нужна.** У каждой метрики в каталоге есть колонка
  «решение/действие»: что мы сделаем, если она выйдет за порог.
- **Цель (goal) и ограда (guardrail) раздельно.** Целевые: доля успешных
  маршрутов, качество ответа. Ограды: латентность, стоимость, ошибки — их
  нарушение останавливает выкатку, даже если цель улучшилась.
- **Знаменатель всегда явный.** Не «1000 вызовов», а «₽/успешный маршрут»,
  «вызовов на реплику», «доля реплик с валидным планом».
- **Сравнение только с базой.** Любая метрика качества имеет смысл как
  дельта к baseline-прогону, а не как абсолют.
- **Дешёвое — всегда, дорогое — выборочно.** Технические счётчики пишутся на
  100% вызовов; LLM-судья — на 3–5% трафика и на 100% golden-прогонов.
- **В прод не попадают тексты промптов и ответов.** Только хэши, длины, счётчики
  и структурные признаки (см. §8).

---

## 2. Уровни агрегации (модель данных)

Пять уровней; каждый агрегирует предыдущий и имеет свой ключ.

| Уровень | Ключ | Что описывает | Где рождается |
|---|---|---|---|
| L1 call | `call_id` | один запрос к модели или один вызов инструмента | `llm.py:_create`, `llm.py:191`, `agent.py:534` |
| L2 stage/operation | `(request_id, operation)` | все вызовы одной операции в рамках реплики (включая tool-rounds) | `complete_json` |
| L3 request | `request_id` | один HTTP-запрос пользователя (`/chat`, `/chat/prepare`, `/trips/{id}/map-locations`, `/trips/{id}/recognize-place`) | `perf.ChatPerfMiddleware` + middleware на остальные пути |
| L4 trip | `trip_id` | поездка как продукт: от создания до `status=planned` и дальше | `apply_plan`, `enforce_stages`, `Trip.status` |
| L5 run | `run_id` | прогон набора (golden/eval) или календарный период | `scripts/eval_run.py`, ночная агрегация |

### Обязательные измерения (для любой записи L1–L4)

| Измерение | Значения | Источник | Зачем |
|---|---|---|---|
| `funnel_stage` | discovery, ideas, transport, lodging, planned | `trip_stage(trip)`, `perf.bind(stage=…)` | сравнение этапов воронки |
| `operation` | chat_intent, chat_answer, planned, route_intent, route_description, regional_hubs, route_edit_intent, destinations, planning_chat, place_photo, map_web_search, chat_web_search | `label=` | цена/качество конкретной операции |
| `route_source` | template, wikipedia, osm, hybrid, regional, rules, rules_osm, llm, route_edit | `perf.bind(route_source=…)` (`orchestrator.py:33/35`, `route_templates.py:136`, `route_edit.py:117`) | сколько стоит «умный» путь против детерминированного |
| `model`, `provider`, `effort` | из `settings.llm_model`, `usage`, `reasoning_effort` | `_create` | сравнение моделей |
| `prompt_hash` | `sha256(system-промпт + версия схемы)` | новый | атрибуция качества промпту |
| `config_hash` | `sha256` от ключей настроек LLM | новый | воспроизводимость прогона |
| `git_sha` | `git rev-parse --short HEAD` при старте | новый | привязка к версии кода |
| `schema_version` | версия формата событий | новый | эволюция без поломки отчётов |

---

## 3. Каталог метрик

Ниже — полный набор. `S` — источник (существующее событие/поле или новое).
Уровень указан в ID: T — техническое, C — деньги, X — сложность, Q — качество,
P — сквозное/продуктовое.

### 3.1 Технические и скорость (T)

| ID | Метрика | Формула | Ед. | S | Решение при выходе за порог |
|---|---|---|---|---|---|
| T1 | Латентность вызова | p50/p95 `duration_ms` по `(operation, model)` | мс | есть (`llm_call_completed`) | p95 > 45 с на диалоговых операциях → урезать промпт/историю |
| T2 | TTFT | время до первого токена (только при стриминге) | мс | **нет** — нужен `stream_options` | > 2 с → включить стриминг для чата |
| T3 | Токены | `input / output / reasoning / cached` на вызов | шт | есть | cached < 20% на стабильном system → проверить префикс промпта |
| T4 | Скорость генерации | `output_tokens / (duration_ms/1000)` | ток/с | есть (поля) — не считается | падение > 30% к baseline → смена провайдера |
| T5 | Попытки | среднее `attempt` и `retry_count` на вызов | шт | есть (`llm_retry`) | > 1.1 → параметры не поддерживаются, чинить совместимость |
| T6 | Ошибки | доля `status != success` по `(operation, error_type)` | % | есть | > 2% (502/timeout) → деградация провайдера, алерт |
| T7 | Обрезка ответа | доля `finish_reason == length` | % | есть (`finish_reason`) | > 1% → поднять `max_tokens`, иначе битый JSON |
| T8 | Валидность ответа | доля ответов, прошедших `json` + pydantic-схему | % | **новое** (сейчас ловится только исключением) | < 99.5% → правка промпта/схемы |
| T9 | JSON-ретраи | доля `llm_retry(reason=invalid_json)` | % | есть | > 1% → модель не держит JSON, менять модель или `response_format` |
| T10 | Размер промпта | токены по ролям (`system/user/assistant/tool`) и размер схем инструментов | ток/знаки | частично (`prompt_chars_by_role`, `tool_schema_chars`) | system > 8k токенов → кэширование/сжатие |
| T11 | Латентность инструмента | p50/p95 `tool_call_completed` по `tool_name` | мс | есть | p95 > 15 с → таймаут/кэш |
| T12 | Ошибки инструментов | доля `tool_call status=error` и таймаутов | % | есть | > 3% → проблемы MCP Туту |
| T13 | Размер результата инструмента | байты и число позиций (`result_bytes`, `results_count`) | байт/шт | есть | > 50 КБ → резать выдачу до вызова модели (экономия токенов) |
| T14 | Сквозная латентность запроса | p50/p95 `request_completed.duration_ms` по эндпоинту | мс | есть (только `/chat`) | расширить middleware на остальные LLM-эндпоинты |
| T15 | Накладные расходы пайплайна | `request_ms − Σ llm_ms − Σ tool_ms` | мс | новое | > 30% запроса → оптимизировать Python-оркестрацию |

### 3.2 Деньги (C)

Цена — из каталога polza (`GET /models` c `include_providers=true`, там есть
pricing; `scripts/check_models.py` уже ходит в этот эндпоинт), кэшируется в
`pricing.json`; ручные переопределения — в env (`PRICING_OVERRIDES`).
Формула: `cost = in×price_in/1e6 + out×price_out/1e6 + reasoning×price_out/1e6
+ cached×price_cached/1e6 + web_search_requests×price_search`.

| ID | Метрика | Формула | Ед. | S | Решение |
|---|---|---|---|---|---|
| C1 | Стоимость вызова | по формуле выше | ₽ | **новое** | — |
| C2 | Стоимость операции | Σ C1 по `operation` | ₽ | новое | самая дорогая операция → оптимизировать первой |
| C3 | Доля операции в расходах | C2 / Σ всех C1 | % | новое | > 40% у одной операции → приоритет |
| C4 | Стоимость реплики | Σ C1 по `request_id` | ₽ | новое | p95 > 25 ₽ → ограничить историю/тулы |
| C5 | Стоимость поездки до плана | Σ C1 по `trip_id` до `status=planned` | ₽ | новое | > бюджета на пользователя → урезать fallback-цепочку |
| C6 | Стоимость успешного маршрута | C5 только по поездкам с валидным планом / их число | ₽/шт | новое | **главная денежная цель** |
| C7 | Экономия на кэше | `cached_tokens × (price_in − price_cached)` | ₽ | новое | < 10% от C2 → промпт не кэшируется стабильно |
| C8 | Платный веб-поиск | `web_search_requests` × цена, по `operation` | ₽/шт | частично (`map_web_search`) | > 15% расходов → ужесточить `PLACES_WEB_SEARCH_MAX_ITEMS` |
| C9 | Стоимость инструментов | платные вызовы MCP/внешних API | ₽ | частично | > 20% → кэш/дедуп |
| C10 | Стоимость минуты диалога | C4 / длительность сессии | ₽/мин | новое | аномалия > 3σ → алерт |
| C11 | Стоимость на пользователя | Σ C1 / `user_id`, за день/месяц | ₽ | новое | топ-1% > X ₽/мес → квота |
| C12 | Прогноз месяца | 7-дневное скользящее × 30 | ₽ | новое | > план → алерт владельцу |
| C13 | TCO маршрута | C6 + C9 + C8 | ₽/шт | новое | сопоставить с ценностью продукта |

### 3.3 Сложность и эффективность (X)

Сколько «работы» нужно на единицу результата. Именно эта группа отвечает на
вопрос «у нас дорого из-за модели или из-за того, что мы гоняем 6 раундов
тулов и 40k токенов контекста».

| ID | Метрика | Формула | Ед. | S | Решение |
|---|---|---|---|---|---|
| X1 | Вызовов модели на реплику | `llm_calls / request` по `funnel_stage` | шт | есть (`request_completed.llm_calls`) | > 2.5 → лишние промежуточные вызовы |
| X2 | Раундов инструментов | число `tool_call` на реплику по `source` (llm/presearch) | шт | есть | > 3 → ограничить `max_tool_rounds`/число вызовов в ответе |
| X3 | Вызовов модели на операцию | среднее число `llm_call` внутри `operation` | шт | новое | > 1.5 → операция делает лишние круги |
| X4 | Токенов на реплику | `input+output` на `request_id` | шт | есть частично | p95 > 30k → сократить историю/контекст |
| X5 | Рост контекста | `input_tokens` по номеру реплики в поездке | шт | новое | линейный рост → усечение истории |
| X6 | Конверсия стадий | переходов `stage` вверх на 100 реплик | % | новое (из `stage_out`) | падение → агент застревает |
| X7 | Доля детерминированных путей | `route_source ∈ {template,rules,osm,wiki,regional,route_edit}` / все | % | есть (`route_template_selected`) | < 50% → дешёвый путь не срабатывает, растёт C6 |
| X8 | Доля fallback на LLM | 1 − X7 | % | новое | > 50% → расширять шаблоны/каталог, а не промпты |
| X9 | Стоимость единицы качества | C6 / средний Q-балл маршрута | ₽/балл | новое | сравнение моделей и путей между собой |

### 3.4 Качество (Q)

Смешиваем три механизма: **валидаторы** (детерминированные, на 100% трафика),
**судья** (LLM, на сэмпле), **golden-набор** (регрессия, офлайн).

#### Q-a. Детерминированные валидаторы (на 100%, бесплатно)

| ID | Проверка | Как | Решение |
|---|---|---|---|
| Q1 | JSON + схема | `AgentOutput`/`TripPlan.model_validate` | ошибка схемы = дефект промпта |
| Q2 | Переход этапа | `enforce_stages` изменил `stage` модели (счётчик `stage_override`) | > 5% → модель не понимает правила этапов |
| Q3 | Один вопрос в ответе | `one_question(reply)` изменил текст | > 10% → правка промпта |
| Q4 | Валидные quick replies | `clean_quick_replies` удалил ≥1 кнопку | > 10% → промпт/схема |
| Q5 | Длина ответа | `len(reply)` в границах схемы, нет обрезки | > 2% слишком длинных → `max_tokens` |
| Q6 | Дни плана | число `days` == `brief.days` | обязательно 100% |
| Q7 | Плотность дня | 3–6 пунктов в день, нет дублей названий между днями | нарушения < 1% |
| Q8 | Время | `start_time` монотонно в дне, нет наложений | нарушения < 1% |
| Q9 | Геодостоверность | доля пунктов с подтверждёнными координатами (каталог/OSM/wiki/verified_web_places) | < 90% → карта врёт, чинить `map_locations` |
| Q10 | Отсутствие выдуманных ссылок | HEAD/кэш по `url` пунктов и карточек | 0 битых ссылок в выдаче |
| Q11 | Описание соответствует плану | `route_description`: множество мест в тексте == множеству в плане | 100% (сильный и дешёвый чек) |
| Q12 | Интент распознан | `route_intent`/`chat_intent` против метки golden-набора | точность ≥ 0.9 |
| Q13 | Веб-поиск опирается на источники | доля карточек с verified-координатами (`map_web_place_result`) | < 60% → поиск бесполезен, выключать |

#### Q-b. LLM-судья (3–5% трафика + 100% golden)

Рубрика 1–5, замороженный промпт, дешёвая модель (`judge_model`), кэш по
`(prompt_hash, response_hash)`:

| ID | Критерий | Вес |
|---|---|---|
| Q14 | Релевантность запросу и этапу | 0.3 |
| Q15 | Опора на данные: нет выдуманных цен, часов, брони, мест | 0.4 |
| Q16 | Соблюдение роли и ограничений (не обещает бронь, один вопрос) | 0.2 |
| Q17 | Язык и тон (русский, без канцелярита) | 0.1 |

`Q18` — итоговый балл 0–5 и доля ответов < 3. Это **целевая** метрика качества.

#### Q-c. Golden-набор (регрессия)

`eval/golden/*.json`: 30 сценариев, по 3–6 на операцию
(`chat_intent`, `planned`, `chat_answer`, `route_intent`, `route_description`,
`map_web_search`). Сценарий = вход + ожидаемые *свойства* (не текст):
schema_ok, планируемые дни, запрещённые фразы/выдумки, ожидаемый `route_source`,
допустимый диапазон стоимости.

| ID | Метрика прогона | Решение |
|---|---|---|
| Q19 | pass rate сценариев | блокировать выкатку при падении > 5% |
| Q20 | средний judge-балл + 95% CI | регрессия > 0.3 = стоп |
| Q21 | win rate при pairwise-сравнении моделей | выбор модели для прода (для PR #13) |
| Q22 | разброс между прогонами (одна модель, 3 повтора) | низкая стабильность = дорогой и опасный промпт |

### 3.5 Сквозные и продуктовые (P)

| ID | Метрика | Формула | Решение |
|---|---|---|---|
| P1 | Доля поездок с готовым маршрутом | `status=planned` / созданные за период | < 60% → узкое место в воронке |
| P2 | Время до первого плана | p50/p95 от создания до `apply_plan` | > 10 мин медиана → упростить ранние шаги |
| P3 | Реплик до плана | число `/chat` на поездку до `planned` | > 12 → агент переспрашивает лишнее |
| P4 | Пересборок на поездку | вызовы `apply_plan` и `parameter_update` на поездку | > 3 → нестабильный билдер |
| P5 | Брошенные черновики | draft без активности > 24 ч / все draft | > 40% → мусор в БД и расходы на пустые поиски |
| P6 | Деградация после выкатки | Q18/C6/T14 за 24 ч после деплоя vs предыдущие 7 дней | авто-алерт и откат |
| P7 | Бюджет расходов | Σ C1 за день vs лимит | остановка платных путей (веб-поиск/судья) при превышении |

### 3.6 Что сознательно НЕ меряем

- Тексты запросов/ответов в проде (приватность; только хэши и длины).
- Отдельно «средний размер промпта» как самостоятельную цель — только как
  драйвер C1 и X4.
- Количество `perf`-событий и прочие метрики самого логгера.
- Точность извлечения координат моделью — уже заменено детерминированной
  проверкой; мерить надо **результат** (Q9), а не намерение.

---

## 4. Инфраструктура: куда встраивать

### 4.1 Швы (choke points) — минимальный набор правок

```
                    ┌─────────────────────────────┐
 HTTP /chat ───────▶│ ChatPerfMiddleware (есть)   │  L3: request_id, e2e, budget
                    └──────────────┬──────────────┘
                                   ▼
                    ┌─────────────────────────────┐
                    │ orchestrator.plan (есть)    │  route_source: template|llm|route_edit
                    └──────────────┬──────────────┘
              ┌────────────────────┼─────────────────────┐
              ▼                    ▼                     ▼
    agent.run_agent        route_templates        route_edit (детерминированный)
              │
              ▼
   ┌──────────────────────────────┐
   │ llm.complete_json            │  L2: operation, rounds, schema_ok
   │   └─ _create ──▶ post_chat() │  L1: tokens, latency, cost  ◀── единый шов
   └──────────────────────────────┘         ▲
                                            │
      chat_consultation.py:149 ─────────────┤  (сейчас мимо: перевод на post_chat)
      web_place_geocoding.py:643 ───────────┘
```

| # | Точка | Что добавить |
|---|---|---|
| 1 | `app/llm.py:88–115` (`_create`) | Вокруг вызова: `call_id`, `operation`, `prompt_hash`, `stage`, `attempt`, `schema_ok`; после `usage` — расчёт `cost_rub`; запись `CallRecord` |
| 2 | новый `app/llm_transport.py` (`post_chat`) | Общий httpx-вызов для `llm.py`, `chat_consultation.py:149`, `web_place_geocoding.py:643`; внутри — единый учёт usage/cost/латентности |
| 3 | `app/llm.py:150–223` (`complete_json`) | Счётчики раундов/вызовов инструментов → L2-запись операции |
| 4 | `app/agent.py:534, 594` | В `perf.span` уже есть; добавить `stage`, `route_source` из контекста; в `enforce_stages` (644) — флаг «stage_override» |
| 5 | `app/agent.py:775` (`apply_plan`) | Событие `trip_outcome`: `route_source`, число дней/пунктов, результаты Q6–Q8 |
| 6 | `app/routers/chat.py:227–419` | Уже `request_id`; добавить `trip_outcome` при `plan_ready`, `stage_out` |
| 7 | `app/routers/trips.py:160, 504` | Распространить middleware (T14/T15) на `map-locations`, `recognize-place`, `booking-search` |
| 8 | `app/perf.py` | `contextvar` дополняется `run_id`, `prompt_hash`, `stage`, `route_source`; `event()` получает `schema_version` |

Правок в бизнес-логике — ноль: всё обёртками в существующих швах.

### 4.2 Новые модули

```
app/llm_obs.py        # CallRecord, OperationRecord, стоимость, prompt_hash, запись JSONL + batch → PG
app/llm_transport.py  # единый HTTP-клиент к polza (сейчас 3 разных)
app/eval/
  validators.py       # Q1–Q13: чистые функции (artifact, context) -> list[CheckResult]
  judge.py            # Q14–Q18: рубрика, кэш, сэмплирование
  suites.py           # загрузка golden-наборов
scripts/
  eval_run.py         # прогон набора: run_id, baseline, сравнение
  llm_report.py       # отчёт: технические/деньги/качество, md|json, --since, --group-by
  llm_aggregate.py    # ночная агрегация JSONL → PG + тренды
```

### 4.3 Конфиг (в `app/config.py`)

```python
metrics_enabled: bool = True
metrics_retention_days: int = 90
pricing_table_path: str = "app/pricing.json"
pricing_overrides: dict[str, dict] = {}   # {"qwen/qwen3.8-flash": {"in": 0.0, "out": 0.0}}
judge_enabled: bool = True
judge_model: str = "qwen/qwen3.8-flash"
judge_sample_rate: float = 0.03
quality_alert_webhook: str = ""           # Telegram/HTTP для алертов
daily_cost_limit_rub: float = 0.0         # 0 — без лимита
```

### 4.4 Хранение: три слоя

| Слой | Что | Формат | Срок | Зачем |
|---|---|---|---|---|
| Hot | сырые события L1–L4 | JSONL, 1 файл/день, как сейчас (`/app/logs`) | 30 дней | разбор инцидентов, локальные отчёты |
| Warm | агрегаты и записи вызовов | Postgres: `llm_calls`, `trip_outcomes`, `quality_scores`, `eval_runs`, `daily_metrics` | 12 месяцев | отчёты, тренды, дашборд |
| Cold | отчёты и baseline | Markdown + JSON в репо (`eval/baselines/*.json`, `reports/`) | бессрочно | сравнение версий, история продукта |

Схема Postgres (Alembic-миграция):

```sql
llm_calls(id bigserial pk, run_id text, ts timestamptz, request_id text,
          trip_id int, user_id int, funnel_stage text, operation text,
          route_source text, model text, provider text, effort text,
          prompt_hash text, config_hash text, git_sha text,
          input_tokens int, output_tokens int, reasoning_tokens int,
          cached_tokens int, cost_rub numeric(12,4), latency_ms int,
          attempts int, status text, error_type text, schema_ok bool,
          tool_calls jsonb, finish_reason text);
-- индексы: (ts), (operation, ts), (trip_id), (run_id)
trip_outcomes(trip_id pk, created_at, planned_at, route_source,
              llm_calls int, tool_calls int, cost_rub numeric,
              messages_to_plan int, plan_days int, plan_items int,
              validators jsonb, quality_score numeric);
quality_scores(id, ts, request_id, trip_id, artifact text, validator text,
               passed bool, score numeric, judge_model text, run_id text);
eval_runs(run_id pk, started_at, suite text, model text, config_hash text,
          git_sha text, scenarios int, pass_rate numeric, metrics jsonb,
          baseline_run_id text);
daily_metrics(day date, metric text, dims jsonb, value numeric, primary key(day, metric, dims));
```

Notes:
- `llm_calls` — не «все вызовы навсегда»: партиционирование по месяцу или
  `DELETE WHERE ts < now() - 90 days` в ночной задаче.
- В JSONL текст не пишется; в PG тоже (только хэши и счётчики).
- For `trip_outcomes` обновляется идемпотентно (`ON CONFLICT (trip_id) DO UPDATE`).

---

## 5. Как это работает: расписание

| Когда | Что | Где | Стоимость | Куда пишет |
|---|---|---|---|---|
| На каждом вызове LLM (always-on) | L1/L2: токены, латентность, cost, schema_ok, retries | `llm.py` | ~0 (счётчики) | JSONL |
| На каждом `/chat` | L3: e2e, calls, tools, stage_out, plan_ready | middleware | ~0 | JSONL |
| После `apply_plan` | L4: trip_outcome, валидаторы Q6–Q11 | `agent.py` | ~0 | JSONL + PG (async) |
| 5 мин | batch JSONL → PG (`llm_aggregate`) | cron/loop в API | ~0 | PG |
| Ночь 03:00 | агрегаты дня: `daily_metrics`, тренды, прогноз месяца, проверка порогов | cron | ~0 | PG + отчёт |
| Ночь 03:15 | отчёт в Markdown + JSON, алерты при нарушении порогов | cron | ~0 | `reports/`, webhook |
| Сутки | 3–5% сэмпл → judge Q14–Q18 (с кэшем) | фон | ≈ 1–2% LLM-расходов | PG |
| Неделя (вс) | golden-прогон текущей моделью + сравнение с baseline, регрессия Q19–Q21 | `eval_run.py` | ~30 сценариев × стадии | PG + `eval/baselines/` |
| Перед PR, меняющим промпт/модель | golden-прогон + pairwise, приложить diff к PR | вручную/CI | то же | PG |
| По запросу | A/B моделей, разбор инцидента по `request_id`/`trip_id` | CLI | — | отчёт |

Пороговые алерты (в webhook, формат «метрика — значение — порог — ссылка на
`X-Request-ID` примера»):

| Метрика | Порог | Действие |
|---|---|---|
| T6 ошибки LLM | > 2% за 15 мин | алерт, не откатывать — смотреть провайдера |
| T1 p95 диалоговой операции | > 45 с | алерт |
| T8 schema pass | < 99% | алерт, стоп выкатке |
| C4 p95 стоимость реплики | > 3× базовой | алерт |
| C12 прогноз месяца | > 120% лимита | остановить веб-поиск/судью |
| Q18 средний judge | −0.3 к baseline за 7 дней | алерт, разбор |
| P1 доля маршрутов | < 50% за сутки | алерт |
| Q2 stage_override | > 10% | алерт, правка промпта |

---

## 6. Отчёт

`python scripts/llm_report.py --since 7d --group-by funnel_stage --format md`

```
# LLM report 2026-11-27 … 2026-12-04  (git c686cbd, qwen/qwen3.8-flash)

## Технические
| operation | calls | p50 | p95 | err | schema | retry |
...
## Деньги
| operation | расход ₽ | доля | ₽/реплика | ₽/успешный маршрут |
...
Итого 4 218 ₽, прогноз месяца 18 100 ₽, экономия кэша 612 ₽ (14.5%)
## Качество
schema 99.6% · stage_override 4.1% · валидных маршрутов 68%
judge 4.2 (n=120, CI 4.0–4.4) · геодостоверность 93% · битых ссылок 0
## Пути сборки маршрута
template 41% (₽0.9/маршрут), osm/wiki 22% (₽1.2), llm 31% (₽14.6), route_edit 6%
## Регрессии
нет; последний golden: pass 28/30 (−1), judge 4.1 (−0.1)
```

Два формата: Markdown для человека, JSON — для дашборда/алертов. Отчёт — не
цель, а артефакт: решения принимаются по алертам и diff к baseline.

---

## 7. Приватность и стоимость самого мониторинга

- В прод-метриках: длины, счётчики, хэши `sha256`, классы ошибок, значения
  enum. Нет текстов, нет URL из пользовательских сообщений.
- `prompt_hash` считается от system-промпта и версии схемы — позволяет
  сравнивать версии без хранения текста.
- Судья включается только на сэмпле (3–5%) и на полном golden-наборе;
  `C13`/`C9` покажут его стоимость в общем бюджете.
- Сэмплирование детерминированное (`sha256(request_id) % 100 < rate`), чтобы
  отчёт был воспроизводимым.
- Лимит расходов на сам мониторинг: `metrics_max_cost_rub_per_day`, при
  превышении судья автоматически выключается (guardrail на наблюдаемость).

---

## 8. План внедрения

| Фаза | Объём | Критерий приёмки |
|---|---|---|
| Ф1. Сбор и деньги (2 дня) | `llm_obs.py`, `llm_transport.py`, `post_chat` вместо двух httpx-вызовов, `prompt_hash`, pricing, `CallRecord` в JSONL | 100% LLM-трафика имеет `cost_rub`; `llm_report.py --group-by operation` показывает тех. и денежные метрики; `analyze_perf.py` остаётся работать |
| Ф2. Валидаторы и отчёт (2 дня) | `eval/validators.py` (Q1–Q13), `trip_outcomes`, `daily_metrics`, отчёт с тремя блоками, алерты | поездка даёт `quality_json`; отчёт по 7 дням воспроизводится на исторических JSONL |
| Ф3. Golden и судья (2–3 дня) | `eval/judge.py` с кэшем, 30 сценариев, `eval_run.py`, baseline-файлы, сравнение прогонов | прогон qwen3.8-flash vs DeepSeek V4 Flash даёт pass rate, judge и Δcost |
| Ф4. Автоматика (1–2 дня) | cron-задачи, webhook-алерты, опционально CI-гейт перед мержем промптов | деградация ловится в течение суток без ручного запуска |

Зависимости: Ф2 использует поля Ф1; Ф3 не зависит от Ф2 (можно параллельно);
Ф4 — после любой из Ф2/Ф3.

---

## 9. Решения, которые надо принять

1. **Postgres или только JSONL?** JSONL достаточно для отчётов, PG нужен для
   трендов/дашборда и дешёвых запросов по `trip_id`. Предложение: PG сразу
   (миграция есть, боли нет), но с JSONL как hot-слоем.
2. **Судья: свой или внешний?** Свой на `polza` дешевле и без новых секретов.
3. **Стриминг чата.** Без него T2 (TTFT) и UX-метрики не измерить; это
   отдельная задача (по `benchmark_prompt_cache.py` уже видно, что стриминг
   работает).
4. **Хранить ли тексты ответов для разбора.** Предложение: 30 дней в JSONL
   только при `metrics_debug=true` на dev/staging, в проде — никогда.
5. **Кто владелец порогов.** Пороговые значения живут в одном файле
   (`app/eval/thresholds.py`), меняются PR-ом с обоснованием.

---

## Приложение A. Существующие события (переиспользуются)

`request_started/completed`, `llm_call_started/completed`, `llm_retry`,
`tool_call_started/completed`, `prompt_build`, `route_template_lookup/selected`,
`route_intent{,_fallback}`, `route_description_ready/_fallback`,
`route_edit_apply/_rejected/_intent_fallback`, `route_osm_*`,
`route_wiki_geosearch`, `map_*` (включая `map_web_place_result`,
`map_web_search_error`, `map_web_retry`), `context_load_*`, `postprocess_*`.

Поля, которые уже пишутся и покрывают ~60% каталога: `duration_ms`,
`input_tokens`, `output_tokens`, `reasoning_tokens`, `cached_tokens`,
`attempt`, `finish_reason`, `status`, `error_type`, `tool_name`,
`result_bytes`, `results_count`, `stage`, `route_source`, `request_id`,
`trip_id`, `user_id`, `X-Request-ID`.

Чего физически нет и что надо добавить: `cost_rub`, `prompt_hash`,
`config_hash`, `git_sha`, `schema_ok`, `stage_override`, `judge_score`,
`funnel_stage` отдельно от `operation`, а также записи уровня `trip_outcome`
и `eval_run`.
