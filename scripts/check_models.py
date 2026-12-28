"""Проверка, что модели polza.ai поддерживают tool calling и JSON-режимы.

Запуск на сервере (ключ берётся из .env):
    docker compose run --rm api python scripts/check_models.py
    docker compose run --rm api python scripts/check_models.py qwen/qwen3.8-flash qwen/qwen3.8-max
"""

import json
import os
import sys
import urllib.request

DEFAULT_MODELS = ["qwen/qwen3.8-flash", "qwen/qwen3.8-max", "qwen/qwen3.6-plus"]
BASE_URL = os.environ.get("LLM_BASE_URL", "https://polza.ai/api/v1")


def main() -> None:
    api_key = os.environ.get("POLZA_API_KEY")
    if not api_key:
        sys.exit("POLZA_API_KEY не задан")
    wanted = sys.argv[1:] or DEFAULT_MODELS

    request = urllib.request.Request(
        f"{BASE_URL}/models?type=chat&include_providers=true&include_capabilities=true",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        models = {m["id"]: m for m in json.load(response).get("data", [])}

    for model_id in wanted:
        print(f"\n=== {model_id} ===")
        model = models.get(model_id)
        if model is None:
            print("  не найдена в каталоге")
            continue
        params = model.get("supported_parameters")
        if params:
            print("  supported_parameters:", ", ".join(params))
        providers = model.get("providers") or []
        if not providers and model.get("capabilities"):
            providers = [{"name": "-", "capabilities": model["capabilities"]}]
        for provider in providers:
            caps = provider.get("capabilities") or {}
            name = provider.get("name") or provider.get("id") or "?"
            summary = {k: caps.get(k) for k in ("tools", "json_object", "json_schema_strict")}
            print(f"  provider {name}: {summary}")
        if not params and not providers:
            # Формат ответа неизвестен — печатаем как есть, чтобы было что разобрать
            print(json.dumps(model, ensure_ascii=False, indent=2)[:3000])


if __name__ == "__main__":
    main()
