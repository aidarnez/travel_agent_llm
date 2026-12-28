"""Единый httpx-вызов chat/completions polza для путей мимо openai SDK (веб-поиск, судья, SVG)."""
import asyncio
import time

import httpx

from app import llm_obs


async def post_chat(payload: dict, *, label: str, timeout: float,
                    client: httpx.AsyncClient | None = None) -> dict:
    """POST {llm_base_url}/chat/completions. Возвращает JSON ответа.

    Внутри: perf.span("llm_call", transport="httpx", ...) + llm_obs.call_fields, perf.account("llm", ...).
    Исключения httpx (и ValueError разбора JSON) пробрасываются без изменений — их обрабатывает
    вызывающий код. Семафоры и asyncio.timeout остаются снаружи.
    """
    # Импорт при вызове: тесты подменяют app.config/app.perf через sys.modules
    from app import perf
    from app.config import get_settings

    settings = get_settings()
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {settings.polza_api_key}"}
    model = payload.get("model")
    call_index = getattr(perf, "call_index", lambda: None)()
    with llm_obs.operation(label, transport="httpx") as op:
        started = time.monotonic()
        usage = llm_obs.Usage()
        fields: dict = {}
        with perf.span("llm_call", provider="polza.ai", transport="httpx", model=model,
                       call_index=call_index, attempt=1, label=label, streaming_enabled=False,
                       ttft_ms=None) as trace:
            try:
                if client is None:
                    async with httpx.AsyncClient(timeout=timeout) as own:
                        response = await own.post(url, headers=headers, json=payload, timeout=timeout)
                else:
                    response = await client.post(url, headers=headers, json=payload, timeout=timeout)
                response.raise_for_status()
                data = response.json()
                usage = llm_obs.usage_from_payload(data)
                fields = llm_obs.call_fields(model, usage, label=label, transport="httpx")
                trace.update(fields)
                try:
                    choice = (data.get("choices") or [{}])[0]
                    trace.update(finish_reason=choice.get("finish_reason"), response_model=data.get("model"))
                except Exception:
                    pass
                return data
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    op.outcome = "llm_error"
                if isinstance(exc, httpx.HTTPStatusError):
                    trace["http_status"] = exc.response.status_code
                fields = llm_obs.failed_call_fields(label, "httpx")
                trace.update(fields)
                raise
            finally:
                llm_obs.add_call(fields)
                account = getattr(perf, "account", None)
                if account:
                    account("llm", round((time.monotonic() - started) * 1000, 2),
                            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                            reasoning_tokens=usage.reasoning_tokens, cached_tokens=usage.cached_tokens)
