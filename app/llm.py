"""Клиент LLM через polza.ai (OpenAI-совместимый API)."""

import json
import logging
import time
from collections.abc import Awaitable, Callable

from openai import APIError, AsyncOpenAI, BadRequestError

from app import llm_obs, perf
from app.config import get_settings
from app.jsonutil import extract_json

logger = logging.getLogger(__name__)

ToolHandler = Callable[[str, dict], Awaitable[dict]]


class LLMError(RuntimeError):
    """Ошибка обращения к LLM или неразбираемый ответ."""


_client: AsyncOpenAI | None = None
# Если провайдер отклонит параметр, запоминаем и больше его не шлём
_json_mode_supported = True
_reasoning_supported = True
_provider_supported = True


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        settings = get_settings()
        if not settings.polza_api_key:
            raise LLMError("POLZA_API_KEY is not configured")
        _client = AsyncOpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.polza_api_key,
            timeout=settings.llm_timeout_seconds,
        )
    return _client


def _usage_str(response) -> str:
    u = getattr(response, "usage", None)
    if not u:
        return "usage=?"
    details = getattr(u, "completion_tokens_details", None)
    reasoning = getattr(details, "reasoning_tokens", None) if details else None
    return f"in={u.prompt_tokens} out={u.completion_tokens}" + (f" reasoning={reasoning}" if reasoning else "")


async def _create(
    messages: list[dict],
    tools: list[dict] | None = None,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    label: str = "",
):
    """Один запрос к модели. Возвращает message (content и, возможно, tool_calls).

    Необязательные параметры (JSON-режим, reasoning, выбор провайдера), которые провайдер отклонил,
    отключаются и запрос повторяется без них.
    """
    global _json_mode_supported, _reasoning_supported, _provider_supported
    settings = get_settings()
    attempt = 0
    while True:
        attempt += 1
        kwargs: dict = dict(model=settings.llm_model, messages=messages, temperature=settings.llm_temperature)
        extra: dict = {}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if max_tokens:
            kwargs["max_tokens"] = max_tokens
        if _json_mode_supported:
            kwargs["response_format"] = {"type": "json_object"}
        if _reasoning_supported and reasoning_effort:
            extra["reasoning"] = {"effort": reasoning_effort, "exclude": True}
        if _provider_supported and settings.llm_provider_sort:
            extra["provider"] = {"sort": settings.llm_provider_sort, "allow_fallbacks": True}
            if settings.llm_provider_ignore:
                extra["provider"]["ignore"] = settings.llm_provider_ignore
        if extra:
            kwargs["extra_body"] = extra

        started = time.monotonic()
        usage = {}
        with perf.span("llm_call", provider="polza.ai", model=settings.llm_model,
                       call_index=perf.call_index(), attempt=attempt, label=label,
                       streaming_enabled=False, ttft_ms=None,
                       reasoning_effort=extra.get("reasoning", {}).get("effort"),
                       tools_count=len(tools or []),
                       prompt_chars_by_role={role: sum(len(str(m.get("content") or "")) for m in messages
                                                       if m.get("role") == role)
                                             for role in ("system", "user", "assistant", "tool")},
                       tool_schema_chars=len(json.dumps(tools or [], ensure_ascii=False))) as trace:
            try:
                response = await _get_client().chat.completions.create(**kwargs)
                u = getattr(response, "usage", None)
                usage = dict(input_tokens=getattr(u, "prompt_tokens", None),
                             output_tokens=getattr(u, "completion_tokens", None),
                             reasoning_tokens=getattr(getattr(u, "completion_tokens_details", None),
                                                      "reasoning_tokens", None),
                             cached_tokens=getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", None))
                trace.update(llm_obs.call_fields(settings.llm_model, llm_obs.usage_from_openai(u),
                                                 label=label, transport="sdk"))
                trace.update(usage, finish_reason=response.choices[0].finish_reason,
                             response_model=getattr(response, "model", None), tokens_per_second=None)
            except BaseException as exc:
                trace.update(llm_obs.failed_call_fields(label, "sdk"))
                trace.update(error_type=type(exc).__name__,
                             status="cancelled" if type(exc).__name__ == "CancelledError" else "error")
                if not isinstance(exc, BadRequestError):
                    raise
                rejected = exc
            else:
                rejected = None
            finally:
                perf.account("llm", perf.ms(started), **usage)
                llm_obs.add_call(trace)
        try:
            if rejected is not None:
                raise rejected
        except BadRequestError:
            # Отключаем по одному необязательному параметру, начиная с самого «экзотического»
            if "reasoning" in extra:
                logger.warning("reasoning params rejected, disabling")
                _reasoning_supported = False
            elif "provider" in extra:
                logger.warning("provider params rejected, disabling")
                _provider_supported = False
            elif "response_format" in kwargs:
                logger.warning("JSON mode rejected, falling back to plain text")
                _json_mode_supported = False
            else:
                raise
            perf.event("llm_retry", reason="unsupported_parameter", attempt=attempt)
            perf.retry()
            llm_obs.note_retry()
            continue

        message = response.choices[0].message
        logger.info(
            "llm %s model=%s effort=%s tools=%s %.1fs %s%s",
            label or "-",
            settings.llm_model,
            reasoning_effort if (_reasoning_supported and reasoning_effort) else "default",
            "yes" if tools else "no",
            time.monotonic() - started,
            _usage_str(response),
            " tool_calls" if getattr(message, "tool_calls", None) else "",
        )
        return message


async def complete_json(
    messages: list[dict],
    tools: list[dict] | None = None,
    tool_handler: ToolHandler | None = None,
    max_tool_rounds: int = 3,
    retries: int = 1,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    label: str = "",
    array_field: str | None = None,
) -> dict:
    """Запрашивает у модели ответ (с возможными вызовами инструментов) и разбирает его как JSON.

    Если модель вызывает инструменты — выполняем их через tool_handler и продолжаем диалог.
    Если итоговый ответ не парсится — один раз просим модель исправиться.
    """
    # Учёт операции: одно событие llm_operation_completed на вызов complete_json
    with llm_obs.operation(label) as op:
        return await _complete_json(op, messages, tools, tool_handler, max_tool_rounds, retries,
                                    reasoning_effort, max_tokens, label, array_field)


async def _complete_json(op, messages, tools, tool_handler, max_tool_rounds, retries,
                         reasoning_effort, max_tokens, label, array_field=None) -> dict:
    history = list(messages)
    rounds = 0
    bad_json = 0
    while True:
        use_tools = tools if (tools and tool_handler and rounds < max_tool_rounds) else None
        try:
            msg = await _create(history, use_tools, reasoning_effort, max_tokens, label)
        except APIError as exc:
            raise LLMError(f"LLM request failed: {exc}") from exc

        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls and use_tools:
            rounds += 1
            op.tool_rounds = rounds
            history.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {"id": c.id, "type": "function",
                         "function": {"name": c.function.name, "arguments": c.function.arguments}}
                        for c in tool_calls
                    ],
                }
            )
            for call in tool_calls:
                try:
                    args = json.loads(call.function.arguments or "{}")
                    with perf.span("tool_call",
                                   tool_name=call.function.name
                                   if call.function.name in ("search_tickets", "search_hotels") else "unknown",
                                   source="llm") as trace:
                        result = await tool_handler(call.function.name, args)
                        trace["result_bytes"] = len(json.dumps(result, ensure_ascii=False).encode())
                        trace["results_count"] = len(result.get("items") or result.get("hotels") or [])
                        if "error" in result:
                            trace["status"] = "error"
                except Exception as exc:  # инструмент не должен ронять весь ответ
                    logger.warning("tool failed: %s", type(exc).__name__)
                    result = {"error": str(exc)}
                history.append(
                    {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, ensure_ascii=False)}
                )
            continue

        text = msg.content or ""
        try:
            if array_field and text and text.lstrip().startswith("["):
                value = json.loads(text)
                if isinstance(value, list):
                    return {array_field: value}
            return extract_json(text)
        except ValueError as exc:
            logger.warning("LLM returned invalid JSON (attempt %s)", bad_json + 1)
            if bad_json >= retries:
                op.outcome = "invalid_json"
                raise LLMError("LLM returned invalid JSON") from exc
            perf.event("llm_retry", reason="invalid_json", attempt=bad_json + 1)
            perf.retry()
            bad_json += 1
            op.json_retries = bad_json
            history += [
                {"role": "assistant", "content": text},
                {
                    "role": "user",
                    "content": "Твой ответ не является корректным JSON. "
                    "Повтори ответ строго одним JSON-объектом по заданной схеме, без текста вокруг.",
                },
            ]
