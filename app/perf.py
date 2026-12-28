"""Structured, content-free performance events; one UTC JSONL file per day."""
import asyncio
import contextvars
import json
import logging
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

_state = contextvars.ContextVar("perf_request", default=None)
_log = logging.getLogger(__name__)
_dir = Path(os.getenv("PERF_LOG_DIR", "/app/logs"))
_last_day = None
SCHEMA_VERSION = 2
# Поля контекста, которые копируются в каждое событие (отсутствующие — None)
_CONTEXT_KEYS = ("request_id", "user_id", "trip_id", "stage", "endpoint", "run_id")
# POST-запросы, которые трассирует middleware (все пути с вызовами LLM)
_TRACED = re.compile(r"^/chat(/destinations|/planning)?$|^/trips/(\d+)/(map-locations|recognize-place)$")


def ms(start):
    return round((time.monotonic() - start) * 1000, 2)


def event(name, **fields):
    global _last_day
    state = _state.get()
    now = datetime.now(UTC)
    day = now.date()
    record = {"timestamp": now.isoformat(), "event": name, "schema_version": SCHEMA_VERSION}
    if state:
        record.update({k: state.get(k) for k in _CONTEXT_KEYS})
    record.update(fields)
    try:
        _dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        if _last_day != day:
            cutoff = day - timedelta(days=29)
            for path in _dir.glob("agent_????-??-??.jsonl"):
                if path.stem[6:] < cutoff.isoformat():
                    path.unlink(missing_ok=True)
            _last_day = day
        data = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode()
        fd = os.open(_dir / f"agent_{day}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:
        _log.warning("performance log write failed", exc_info=False)


def bind(**fields):
    state = _state.get()
    if state:
        state.update(fields)


def account(kind, duration, **usage):
    state = _state.get()
    if state:
        state[kind + "_calls"] += 1
        state[kind + "_total_ms"] += duration
        for key, value in usage.items():
            if isinstance(value, int):
                state[key] = (state.get(key) or 0) + value


def retry():
    state = _state.get()
    if state:
        state["retry_count"] += 1


def call_index():
    state = _state.get()
    return state["llm_calls"] + 1 if state else None


@contextmanager
def span(name, **fields):
    started = time.monotonic()
    span_id = uuid.uuid4().hex
    info = dict(fields, span_id=span_id)
    event(name + "_started", **info)
    status = "success"
    try:
        yield info
    except BaseException as exc:
        status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
        info["error_type"] = type(exc).__name__
        raise
    finally:
        duration = ms(started)
        status = info.pop("status", status)
        if name == "tool_call":
            account("tool", duration)
        event(name + "_completed", duration_ms=duration, status=status, **info)


def _new_state(**fields):
    state = dict(request_id=uuid.uuid4().hex, user_id=None, trip_id=None, stage=None,
                 llm_calls=0, llm_total_ms=0, tool_calls=0, tool_total_ms=0,
                 input_tokens=None, output_tokens=None, reasoning_tokens=None, cached_tokens=None,
                 retry_count=0)
    state.update(fields)
    return state


@contextmanager
def scope(**fields):
    """Состояние запроса вне HTTP (eval-прогоны, фоновые задачи): run_id, endpoint и т.п.

    Внутри работают bind/account/call_index, а события получают поля контекста.
    """
    state = _new_state(**fields)
    token = _state.set(state)
    try:
        yield state
    finally:
        _state.reset(token)


def _traced_endpoint(request):
    """Нормализованный путь трассируемого POST-запроса и trip_id из пути; иначе (None, None)."""
    if request["type"] != "http" or request.get("method") != "POST":
        return None, None
    path = request["path"].rstrip("/") or "/"
    match = _TRACED.match(path)
    if not match:
        return None, None
    if match.group(2):
        return f"/trips/{{id}}/{match.group(3)}", int(match.group(2))
    return path, None


class ChatPerfMiddleware:
    """Plain ASGI middleware measures the whole chat request, including dependencies.

    Трассирует POST /chat, /chat/destinations, /chat/planning и /trips/{id}/(map-locations|recognize-place).
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, request, receive, send):
        endpoint, trip_id = _traced_endpoint(request)
        if endpoint is None:
            return await self.app(request, receive, send)
        with scope(endpoint=endpoint, trip_id=trip_id) as state:
            await self._traced(request, receive, send, state)

    async def _traced(self, request, receive, send, state):
        started = time.monotonic()
        status_code = 500
        first = None
        error_type = None
        event("request_started")

        async def traced_send(message):
            nonlocal status_code, first
            if message["type"] == "http.response.start":
                status_code = message["status"]
                message = {**message, "headers": [*message.get("headers", []),
                           (b"x-request-id", state["request_id"].encode())]}
            if message["type"] == "http.response.body" and message.get("body") and first is None:
                first = ms(started)
                event("response_first_body", elapsed_ms=first)
            await send(message)
        try:
            await self.app(request, receive, traced_send)
        except BaseException as exc:
            error_type = type(exc).__name__
            raise
        finally:
            event("request_completed", **state, duration_ms=ms(started), http_status=status_code,
                  first_response_body_ms=first, first_visible_text_ms=None, error_type=error_type,
                  status="cancelled" if error_type == "CancelledError" else
                  "success" if status_code < 400 and not error_type else "error")
