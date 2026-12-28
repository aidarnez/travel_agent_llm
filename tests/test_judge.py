"""LLM-судья (app/eval/judge.py): ключ кэша, разбор вердикта, взвешивание, кэш без HTTP.
Сеть не трогаем: post_chat подменяется."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.eval import judge as j

GOOD = {"relevance": 4, "grounded": 5, "rules": 3, "wishes": 4, "timing": 2, "language": 5}


def reply(content):
    return {"choices": [{"message": {"content": content}}]}


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "judge.sqlite3"

    def test_cache_key_changes_with_model_and_rubric(self):
        ctx = {"stage": "ideas", "brief": {"destination": "Казань"}}
        base = j.cache_key("chat_reply", "ответ", ctx, "m1")
        self.assertEqual(base, j.cache_key("chat_reply", "ответ", dict(reversed(list(ctx.items()))), "m1"))
        self.assertNotEqual(base, j.cache_key("chat_reply", "ответ", ctx, "m2"))
        self.assertNotEqual(base, j.cache_key("plan", "ответ", ctx, "m1"))
        self.assertNotEqual(base, j.cache_key("chat_reply", "ответ!", ctx, "m1"))
        self.assertNotEqual(base, j.cache_key("chat_reply", "ответ", {**ctx, "stage": "transport"}, "m1"))
        with patch.object(j, "RUBRIC_VERSION", "j3"):
            self.assertNotEqual(base, j.cache_key("chat_reply", "ответ", ctx, "m1"))

    def test_parse_verdict_rejects_out_of_range(self):
        self.assertEqual(j.parse_verdict(GOOD), GOOD)
        self.assertEqual(j.parse_verdict({**GOOD, "comment": "лишнее игнорируем"}), GOOD)
        for bad in ({**GOOD, "grounded": 0}, {**GOOD, "grounded": 6}, {**GOOD, "rules": 3.5},
                    {**GOOD, "rules": "3"}, {**GOOD, "language": True}, {**GOOD, "relevance": None},
                    {k: v for k, v in GOOD.items() if k != "grounded"}, [], None, "{}"):
            self.assertIsNone(j.parse_verdict(bad), bad)

    def test_weighted_total(self):
        # 0.2·4 + 0.3·5 + 0.15·3 + 0.15·4 + 0.1·2 + 0.1·5 = 4.05
        self.assertAlmostEqual(j.weighted_total(GOOD), 4.05)
        self.assertEqual(j.weighted_total(dict.fromkeys(j.CRITERIA, 1)), 1.0)
        self.assertEqual(j.weighted_total(dict.fromkeys(j.CRITERIA, 5)), 5.0)
        self.assertAlmostEqual(sum(j.CRITERIA.values()), 1.0)

    async def test_cached_verdict_no_http(self):
        ctx = {"message": "Что посмотреть?", "stage": "ideas"}
        post = AsyncMock(return_value=reply("```json\n" + json.dumps(GOOD) + "\n```"))
        with patch("app.llm_transport.post_chat", post):
            first = await j.judge("chat_reply", "Кремль и набережная", ctx, model="m1", cache_path=self.cache)
            second = await j.judge("chat_reply", "Кремль и набережная", ctx, model="m1", cache_path=self.cache)
        self.assertEqual(post.await_count, 1)
        self.assertEqual((first.cached, second.cached), (False, True))
        self.assertEqual(second.scores, GOOD)
        self.assertAlmostEqual(second.total, 4.05)
        self.assertEqual((second.model, second.rubric), ("m1", "j2"))
        payload = post.await_args.args[0]
        self.assertEqual((payload["model"], payload["temperature"], payload["reasoning"]["effort"]),
                         ("m1", 0, "minimal"))   # settings.judge_reasoning_effort
        self.assertEqual(post.await_args.kwargs["label"], "judge")
        # В кэше — только ключ и баллы, без артефакта и контекста
        with closing(sqlite3.connect(self.cache)) as conn:
            dump = "\n".join(map(str, conn.execute("SELECT * FROM verdicts").fetchall()))
        self.assertNotIn("Кремль", dump)
        self.assertNotIn("посмотреть", dump)
        # Другая модель — промах кэша, новый вызов
        with patch("app.llm_transport.post_chat", post):
            other = await j.judge("chat_reply", "Кремль и набережная", ctx, model="m2", cache_path=self.cache)
        self.assertEqual(post.await_count, 2)
        self.assertFalse(other.cached)

    async def test_invalid_answer_or_network_error_is_none_and_not_cached(self):
        cases = [AsyncMock(return_value=reply('{"relevance": 9, "grounded": 5, "rules": 3, "wishes": 4, '
                                               '"timing": 3, "language": 5}')),
                 AsyncMock(return_value=reply("не JSON")),
                 AsyncMock(return_value={"choices": []}),
                 AsyncMock(side_effect=httpx.ConnectError("нет сети"))]
        for post in cases:
            with patch("app.llm_transport.post_chat", post):
                self.assertIsNone(await j.judge("plan", "{}", {}, model="m1", cache_path=self.cache))
        good = AsyncMock(return_value=reply(json.dumps(GOOD)))
        with patch("app.llm_transport.post_chat", good):
            verdict = await j.judge("plan", "{}", {}, model="m1", cache_path=self.cache)
        self.assertFalse(verdict.cached)   # невалидные ответы в кэш не попали

    def test_history_trimmed_to_four_messages(self):
        history = [{"role": "user", "content": f"m{i}"} for i in range(7)]
        user = j.build_messages("chat_reply", "a", {"history": history})[1]["content"]
        self.assertNotIn('"m2"', user)
        self.assertIn('"m3"', user)

    async def test_strict_raises_with_http_reason_default_returns_none(self):
        request = httpx.Request("POST", "https://polza.test/chat/completions")
        response = httpx.Response(400, request=request, text='{"error":"reasoning is mandatory"}')
        post = AsyncMock(side_effect=httpx.HTTPStatusError("400", request=request, response=response))
        with patch("app.llm_transport.post_chat", post):
            self.assertIsNone(await j.judge("chat_reply", "x", {}, model="m", cache_path=self.cache))
            with self.assertRaisesRegex(j.JudgeError, "HTTP 400: .*reasoning is mandatory"):
                await j.judge("chat_reply", "x", {}, model="m", cache_path=self.cache, strict=True)
        self.assertFalse(j.is_cached("chat_reply", "x", {}, model="m", cache_path=self.cache))


if __name__ == "__main__":
    unittest.main()
