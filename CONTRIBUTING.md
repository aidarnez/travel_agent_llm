# Contributing

## Окружение

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt   # dev: pytest, ruff, mypy
cp .env.example .env                                      # ключи — только в .env, не в коде
```

Приложение целиком (API, Postgres) — `docker compose up` (см. README).

## Проверки перед PR

```bash
ruff check .        # стиль и баги (конфиг — pyproject.toml)
mypy                # типы: app/eval и app/llm_obs.py (список растёт постепенно)
pytest -q           # без сети и БД
python scripts/eval_run.py --replay eval/fixtures/replay-smoke --format md   # офлайн-гейт eval
```

CI (`.github/workflows/tests.yml`) запускает то же самое. `# noqa`/`# type: ignore` — только точечно
и с причиной в комментарии; правило целиком не отключаем.

## Правила для `eval/`

- Сценарии — `eval/golden/<operation>/<id>.json`, синтетические: без реальных диалогов и персональных данных.
  Схема проверяется `tests/test_golden_schema.py`.
- Новые метрики/проверки/форматы — записью в реестр (`docs/eval.md`), без правок раннера.
- Baseline (`eval/baselines/`) обновляется осознанно, отдельным коммитом с причиной.
- `eval/fixtures/replay-smoke/` — только `route_description`-артефакты без текстов пользователей.

## Правила для `docs/`

- Дизайн и решения — `docs/design/`, пользовательские инструкции — `docs/*.md`; README ссылается, а не дублирует.
- Пути и команды в документах должны работать на текущем коде.

## Что нельзя коммитить

- `.env`, ключи API, токены, webhook-URL с секретами.
- `eval/runs/` (артефакты прогонов, события) и `eval/.cache/` (кэш судьи) — они в `.gitignore`.
- Логи (`logs/`), `__pycache__`, виртуальные окружения.
