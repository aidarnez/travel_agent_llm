"""httpx-транспорт polza (app/llm_transport.py) на httpx.MockTransport. Без сети."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app import llm_obs, perf
from app.llm_transport import post_chat

PAYLOAD = {"model": "openai/gpt-6.1-sol", "messages": [{"role": "user", "content": "кафе"}],
           "plugins": [{"id": "web", "engine": "google", "max_results": 5}]}
# Реальная форма ответа polza с web-плагином (§12): поиск уже внутри cost_rub
RESPONSE = {"model": "openai/gpt-6.1-sol",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 250, "completion_tokens": 214, "total_tokens": 464,
                      "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                      "cost_rub": 0.5163875, "cost": 0.5163875,
                      "server_tool_use": {"web_search_requests": 1},
                      "plugins": {"web": {"total_cost_rub": 0.5}}}}


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        original = perf._dir
        perf._dir = self.tmp
        self.addCleanup(setattr, perf, "_dir", original)
        self.settings = SimpleNamespace(llm_base_url="https://polza.example/api/v1/", polza_api_key="test-key",
                                        llm_prices_path=str(self.tmp / "none.json"), llm_price_overrides={},
                                        git_sha="test-sha")
        patcher = patch("app.config.get_settings", return_value=self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        llm_obs.runtime_fingerprint.cache_clear()
        self.addCleanup(llm_obs.runtime_fingerprint.cache_clear)
        self.real_client = httpx.AsyncClient
        self.requests = []

    def events(self, name):
        rows = [json.loads(line) for path in self.tmp.glob("agent_*.jsonl") for line in path.read_text().splitlines()]
        return [row for row in rows if row["event"] == name]

    def own_client(self, handler):
        """Подменяет клиент, который post_chat создаёт сам, на MockTransport."""
        def factory(**kwargs):
            self.assertEqual(kwargs.get("timeout"), 14)
            return self.real_client(transport=httpx.MockTransport(handler), **kwargs)
        return patch("app.llm_transport.httpx.AsyncClient", side_effect=factory)

    async def test_post_chat_emits_llm_call_with_web_search_cost(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(200, json=RESPONSE)
        with self.own_client(handler), perf.scope(endpoint="/chat") as state:
            data = await post_chat(PAYLOAD, label="chat_web_search", timeout=14)
        self.assertEqual(data, RESPONSE)
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://polza.example/api/v1/chat/completions")
        self.assertEqual(request.headers["Authorization"], "Bearer test-key")
        self.assertEqual(json.loads(request.content), PAYLOAD)
        call = self.events("llm_call_completed")[0]
        self.assertEqual((call["transport"], call["operation"], call["model"], call["status"]),
                         ("httpx", "chat_web_search", "openai/gpt-6.1-sol", "success"))
        # Цена провайдера уже включает поиск 0.5 ₽ — не удваиваем
        self.assertEqual((call["cost_rub"], call["cost_source"]), (0.5163875, "provider"))
        self.assertEqual((call["web_search_requests"], call["cache_write_tokens"]), (1, 0))
        self.assertEqual(call["endpoint"], "/chat")
        self.assertEqual(state["llm_calls"], 1)
        self.assertEqual(state["input_tokens"], 250)
        op = self.events("llm_operation_completed")[0]
        self.assertEqual((op["operation"], op["calls"], op["outcome"], op["transport"]),
                         ("chat_web_search", 1, "ok", "httpx"))
        self.assertNotIn("test-key", json.dumps(self.events("llm_call_completed")))

    async def test_post_chat_http_error_reraised_and_logged_error(self):
        def handler(request):
            return httpx.Response(502, json={"error": {"code": "upstream"}})
        with self.own_client(handler):
            with self.assertRaises(httpx.HTTPStatusError) as ctx:
                await post_chat(PAYLOAD, label="chat_web_search", timeout=14)
        self.assertEqual(ctx.exception.response.status_code, 502)
        call = self.events("llm_call_completed")[0]
        self.assertEqual((call["status"], call["error_type"], call["http_status"]), ("error", "HTTPStatusError", 502))
        self.assertEqual((call["cost_rub"], call["cost_source"], call["operation"]),
                         (None, "unknown", "chat_web_search"))
        op = self.events("llm_operation_completed")[0]
        self.assertEqual((op["outcome"], op["cost_unknown_calls"]), ("llm_error", 1))

    async def test_post_chat_uses_passed_client(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(200, json=RESPONSE)
        async with self.real_client(transport=httpx.MockTransport(handler),
                                    headers={"User-Agent": "Remanso-test"}, follow_redirects=False) as client:
            with patch("app.llm_transport.httpx.AsyncClient", side_effect=AssertionError("own client created")):
                await post_chat({**PAYLOAD, "model": "qwen/qwen3.8-flash"}, label="map_web_search",
                                timeout=4, client=client)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].headers["User-Agent"], "Remanso-test")
        self.assertEqual(self.requests[0].headers["Authorization"], "Bearer test-key")
        self.assertEqual(self.events("llm_call_completed")[0]["operation"], "map_web_search")


if __name__ == "__main__":
    unittest.main()
