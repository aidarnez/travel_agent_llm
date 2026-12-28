"""Таблица цен моделей polza для учёта стоимости LLM (app/llm_obs.py, scripts/llm_report.py).

Забирает GET {LLM_BASE_URL}/models?type=chat&include_providers=true и пишет $PERF_LOG_DIR/llm_prices.json:
    {"fetched_at": "...Z", "currency": "RUB",
     "models": {"qwen/qwen3.8-flash": {"input_per_m": 17.982, "output_per_m": 59.94, "cached_per_m": 3.5964,
                                       "web_search": null, "request": null}}}

Запуск (ключ из .env, раз в сутки по cron):
    docker compose run --rm api python scripts/llm_prices.py
    python scripts/llm_prices.py --input catalog.json --out /tmp/llm_prices.json   # без сети

Цены в каталоге — строки ("17.98200000"). У модели несколько провайдеров, а в ответе провайдер
не указан — берём максимум по провайдерам (консервативно). Модели без цены и не в рублях пропускаем.
"""
import argparse
import json
import math
import os
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

BASE_URL = os.environ.get("LLM_BASE_URL", "https://polza.ai/api/v1")
CURRENCY = "RUB"
# ключ каталога → поле llm_prices.json
_KEYS = {"prompt_per_million": "input_per_m", "completion_per_million": "output_per_m",
         "input_cache_read_per_million": "cached_per_m"}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _provider_price(pricing):
    """Цены одного провайдера в формате llm_prices.json или None (нет цены / не рубли)."""
    if not isinstance(pricing, dict):
        return None
    currency = pricing.get("currency")
    if currency not in (None, CURRENCY):
        return None
    price = {field: _number(pricing.get(key)) for key, field in _KEYS.items()}
    if price["input_per_m"] is None or price["output_per_m"] is None:
        return None
    return price


def parse_catalog(data) -> dict:
    """{model_id: price} из ответа /models; защитный разбор — неизвестные ключи игнорируются."""
    rows = data.get("data") if isinstance(data, dict) else data
    models = {}
    for model in rows if isinstance(rows, list) else []:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            continue
        providers = model.get("providers") if isinstance(model.get("providers"), list) else []
        prices = [p for p in (_provider_price(pr.get("pricing")) for pr in providers if isinstance(pr, dict)) if p]
        if not prices:
            top = _provider_price(model.get("pricing"))
            prices = [top] if top else []
        if not prices:
            continue
        cached = [p["cached_per_m"] for p in prices if p["cached_per_m"] is not None]
        models[model["id"]] = {
            "input_per_m": max(p["input_per_m"] for p in prices),
            "output_per_m": max(p["output_per_m"] for p in prices),
            "cached_per_m": max(cached) if cached else None,
            "web_search": None,   # стоимость поиска приходит только в usage провайдера
            "request": None,
        }
    return models


def fetch_catalog(api_key: str) -> dict:
    request = urllib.request.Request(
        f"{BASE_URL.rstrip('/')}/models?type=chat&include_providers=true",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def write_prices(models: dict, out: Path) -> None:
    payload = {"fetched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "currency": CURRENCY, "models": dict(sorted(models.items()))}
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(out)   # атомарно: отчёт и приложение не увидят половину файла


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path,
                        default=Path(os.environ.get("PERF_LOG_DIR", "/app/logs")) / "llm_prices.json")
    parser.add_argument("--input", type=Path, help="готовый ответ /models (без сети)")
    args = parser.parse_args(argv)
    if args.input:
        data = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        api_key = os.environ.get("POLZA_API_KEY")
        if not api_key:
            print("POLZA_API_KEY не задан", file=sys.stderr)
            return 1
        data = fetch_catalog(api_key)
    models = parse_catalog(data)
    if not models:
        print("в каталоге нет ни одной цены — файл не перезаписан", file=sys.stderr)
        return 2
    write_prices(models, args.out)
    print(f"{len(models)} моделей → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
