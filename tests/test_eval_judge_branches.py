"""Ветки LLM-судьи (app/eval/judge.py), не покрытые test_judge.py: ответ-не-строка, битый файл кэша,
причина сбоя без HTTP-статуса, strict при невалидном вердикте. post_chat подменяется — сети нет."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.eval import judge as j

GOOD = {"relevance": 4, "grounded": 5, "rules": 3, "wishes": 4, "timing": 2, "language": 5}


def _reply(content):
    return {"choices": [{"message": {"content": content}}]}


def test_parse_content_non_string_is_none():
    assert j._parse_content(None) is None
    assert j._parse_content({"relevance": 4}) is None
    assert j._parse_content("Оценка: " + json.dumps(GOOD) + " — готово") == GOOD


def test_error_detail():
    assert j._error_detail(ValueError("x" * 400)) == "ValueError: " + "x" * 300
    request = httpx.Request("POST", "https://polza.test/v1")
    response = httpx.Response(502, request=request, text="bad\ngateway")
    exc = httpx.HTTPStatusError("502", request=request, response=response)
    assert j._error_detail(exc) == "HTTP 502: bad gateway"


def test_corrupt_cache_file_degrades_to_no_cache(tmp_path):
    cache = tmp_path / "judge.sqlite3"
    cache.write_bytes(b"this is not a sqlite database" * 100)
    assert j._cache_get(cache, "k") is None
    j._cache_put(cache, "k", GOOD, "m")              # не бросает
    assert j.is_cached("plan", "{}", {}, model="m", cache_path=cache) is False
    post = AsyncMock(return_value=_reply(json.dumps(GOOD)))
    with patch("app.llm_transport.post_chat", post):
        first = asyncio.run(j.judge("plan", "{}", {}, model="m", cache_path=cache))
        second = asyncio.run(j.judge("plan", "{}", {}, model="m", cache_path=cache))
    assert first.scores == GOOD and (first.cached, second.cached) == (False, False)
    assert post.await_count == 2                     # кэш не работает — каждый раз HTTP


def test_cache_row_with_bad_scores_is_a_miss(tmp_path):
    cache = tmp_path / "judge.sqlite3"
    key = j.cache_key("plan", "{}", {}, "m")
    j._cache_put(cache, key, {**GOOD, "grounded": 9}, "m")
    assert j._cache_get(cache, key) is None
    assert j.is_cached("plan", "{}", {}, model="m", cache_path=cache) is False


def test_strict_invalid_verdict_raises(tmp_path):
    post = AsyncMock(return_value=_reply('{"relevance": 0}'))
    with patch("app.llm_transport.post_chat", post), \
            pytest.raises(j.JudgeError, match="m: невалидный вердикт: '\\{\"relevance\": 0\\}'"):
        asyncio.run(j.judge("chat_reply", "x", {}, model="m", cache_path=tmp_path / "c.sqlite3", strict=True))


def test_strict_network_error_reason(tmp_path):
    post = AsyncMock(side_effect=httpx.ConnectError("нет сети"))
    with patch("app.llm_transport.post_chat", post), pytest.raises(j.JudgeError, match="m: ConnectError: нет сети"):
        asyncio.run(j.judge("chat_reply", "x", {}, model="m", cache_path=tmp_path / "c.sqlite3", strict=True))
