"""Run with python -m scripts.benchmark_prompt_cache from the project root."""

import asyncio
from statistics import median
from time import perf_counter
from uuid import uuid4

from openai import APIError, AsyncOpenAI

from app.agent import AgentOutput, build_messages
from app.config import get_settings
from app.jsonutil import extract_json
from app.models import User


async def generate(client, settings, messages, extra):
    started = perf_counter()
    stream = await client.chat.completions.create(
        model=settings.llm_model, messages=messages, temperature=settings.llm_temperature,
        response_format={"type": "json_object"}, extra_body=extra,
        stream=True, stream_options={"include_usage": True},
    )
    parts = []
    first = None
    usage = None
    async for chunk in stream:
        if chunk.usage:
            usage = chunk.usage
        if chunk.choices and chunk.choices[0].delta.content:
            if first is None:
                first = perf_counter() - started
            parts.append(chunk.choices[0].delta.content)
    elapsed = perf_counter() - started
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
    result = AgentOutput.model_validate(extract_json("".join(parts)))
    if not result.trip or len(result.trip.days) != 2 or first is None:
        raise ValueError("Модель не вернула маршрут на два дня")
    return cached, first, elapsed, getattr(usage, "completion_tokens", None)


async def main():
    settings = get_settings()
    if not settings.polza_api_key:
        raise SystemExit("POLZA_API_KEY не задан")
    extra = {}
    if settings.llm_reasoning_plan:
        extra["reasoning"] = {"effort": settings.llm_reasoning_plan, "exclude": True}
    if settings.llm_provider_sort:
        extra["provider"] = {"sort": settings.llm_provider_sort, "allow_fallbacks": True}
        if settings.llm_provider_ignore:
            extra["provider"]["ignore"] = settings.llm_provider_ignore
    async with AsyncOpenAI(api_key=settings.polza_api_key, base_url=settings.llm_base_url,
                           max_retries=0, timeout=settings.llm_timeout_seconds) as client:
        for city in ("Казань", "Москва", "Санкт-Петербург", "Екатеринбург", "Калининград"):
            confirmed = []
            for pair in range(1, 6):
                messages = build_messages(User(preferences={"interests": ["музеи"]}), None, [],
                                          f"Город: {city}. На два дня, хочу спокойный темп.")
                messages[0]["content"] = f"ID теста: {uuid4().hex}\n" + messages[0]["content"]
                results = []
                for mode in ("холодный", "повтор"):
                    try:
                        sample = await generate(client, settings, messages, extra)
                    except (APIError, ValueError) as exc:
                        print(f"{city} {pair}/5 {mode}: ошибка {type(exc).__name__}", flush=True)
                        continue
                    cached, first, elapsed, tokens = sample
                    print(f"{city} {pair}/5 {mode}: cached_tokens={cached} первый_текст={first:.2f}с "
                          f"всего={elapsed:.2f}с выходных_токенов={tokens}", flush=True)
                    results.append(sample)
                if len(results) == 2:
                    cold, warm = results
                    if cold[0] == 0 and warm[0] is not None and warm[0] > 0:
                        confirmed.append((cold, warm))
            print(f"{city}: подтверждено пар {len(confirmed)}/5", flush=True)
            if confirmed:
                for index, label in ((1, "до первого текста"), (2, "полная генерация")):
                    cold_time = median(cold[index] for cold, warm in confirmed)
                    warm_time = median(warm[index] for cold, warm in confirmed)
                    print(f"  {label}, медиана: без кеша {cold_time:.2f}с, с кешем {warm_time:.2f}с", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
