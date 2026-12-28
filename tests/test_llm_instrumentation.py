"""Учёт вызовов в app/llm.py: поля llm_call_completed и события llm_operation_completed. Без сети."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from openai import BadRequestError
from openai.types.chat import ChatCompletion

from app import llm, llm_obs, perf

SECRET_USER = "SECRET-USER-TEXT-1234"
SECRET_REPLY = "SECRET-REPLY-5678"


def completion(content=None, tool_calls=None, cost=0.01, finish="stop"):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
             "prompt_tokens_details": {"cached_tokens": 40}}
    if cost is not None:
        usage["cost_rub"] = cost
    return ChatCompletion.model_validate({
        "id": "c1", "object": "chat.completion", "created": 0, "model": "qwen/qwen3.8-flash",
        "choices": [{"index": 0, "finish_reason": finish, "message": message}], "usage": usage})


def tool_call(name="search_tickets"):
    return [{"id": "t1", "type": "function", "function": {"name": name, "arguments": "{}"}}]


def bad_request():
    request = httpx.Request("POST", "https://polza.example/api/v1/chat/completions")
    return BadRequestError("reasoning not supported", response=httpx.Response(400, request=request), body=None)


class InstrumentationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        original = perf._dir
        perf._dir = self.tmp
        self.addCleanup(setattr, perf, "_dir", original)
        settings = SimpleNamespace(
            llm_model="qwen/qwen3.8-flash", llm_temperature=0.4, llm_provider_sort="", llm_provider_ignore=[],
            llm_prices_path=str(self.tmp / "none.json"), llm_price_overrides={}, git_sha="test-sha")
        for target in ("app.llm.get_settings", "app.config.get_settings"):
            patcher = patch(target, return_value=settings)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Флаги отключения параметров — глобальные, возвращаем как было
        for flag in ("_json_mode_supported", "_reasoning_supported", "_provider_supported"):
            patcher = patch.object(llm, flag, True)
            patcher.start()
            self.addCleanup(patcher.stop)
        llm_obs.runtime_fingerprint.cache_clear()
        self.addCleanup(llm_obs.runtime_fingerprint.cache_clear)
        self.create = AsyncMock()
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        patcher = patch("app.llm._get_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def events(self, name=None):
        rows = [json.loads(line) for path in self.tmp.glob("agent_*.jsonl") for line in path.read_text().splitlines()]
        return [row for row in rows if name is None or row["event"] == name]

    async def test_create_emits_operation_cost_and_transport_sdk(self):
        self.create.side_effect = [completion('{"ok": true}', cost=0.0123)]
        with perf.scope(endpoint="/chat") as state:
            self.assertEqual(await llm.complete_json([{"role": "user", "content": "hi"}], label="agent_turn"),
                             {"ok": True})
        call = self.events("llm_call_completed")[0]
        self.assertEqual(call["operation"], "agent_turn")
        self.assertEqual(call["transport"], "sdk")
        self.assertEqual((call["cost_rub"], call["cost_source"]), (0.0123, "provider"))
        self.assertEqual((call["input_tokens"], call["cached_tokens"], call["output_tokens"]), (100, 40, 20))
        self.assertEqual(call["git_sha"], "test-sha")
        self.assertEqual(call["endpoint"], "/chat")
        self.assertEqual(call["schema_version"], 2)
        self.assertEqual(state["llm_calls"], 1)
        op = self.events("llm_operation_completed")[0]
        self.assertEqual((op["operation"], op["calls"], op["outcome"], op["cost_rub"]), ("agent_turn", 1, "ok", 0.0123))

    async def test_complete_json_operation_counts_tool_rounds(self):
        self.create.side_effect = [completion(None, tool_calls=tool_call(), cost=0.01),
                                   completion('{"reply": "ok"}', cost=0.02)]
        handler = AsyncMock(return_value={"items": []})
        await llm.complete_json([{"role": "user", "content": "билеты"}], tools=[{"type": "function"}],
                                tool_handler=handler, label="agent_turn")
        op = self.events("llm_operation_completed")[0]
        self.assertEqual((op["calls"], op["tool_rounds"], op["json_retries"], op["outcome"]), (2, 1, 0, "ok"))
        self.assertAlmostEqual(op["cost_rub"], 0.03)
        self.assertEqual(op["cost_unknown_calls"], 0)
        self.assertEqual(len(self.events("llm_call_completed")), 2)

    async def test_invalid_json_twice_outcome_invalid_json(self):
        self.create.side_effect = [completion("not json"), completion("still not json", cost=None)]
        with self.assertRaises(llm.LLMError):
            await llm.complete_json([{"role": "user", "content": "x"}], retries=1, label="chat_answer")
        op = self.events("llm_operation_completed")[0]
        self.assertEqual((op["operation"], op["outcome"], op["calls"], op["json_retries"]),
                         ("chat_answer", "invalid_json", 2, 1))
        self.assertEqual(op["cost_unknown_calls"], 1)   # второй ответ без цены, таблицы нет
        self.assertEqual(op["cost_rub"], 0.01)
        self.assertEqual([r["reason"] for r in self.events("llm_retry")], ["invalid_json"])

    async def test_bad_request_retry_counted_once_in_operation(self):
        self.create.side_effect = [bad_request(), completion('{"a": 1}')]
        await llm.complete_json([{"role": "user", "content": "x"}], reasoning_effort="low", label="agent_force_plan")
        calls = self.events("llm_call_completed")
        self.assertEqual([c["status"] for c in calls], ["error", "success"])
        self.assertEqual(calls[0]["cost_source"], "unknown")
        self.assertEqual(calls[0]["operation"], "agent_force_plan")
        ops = self.events("llm_operation_completed")
        self.assertEqual(len(ops), 1)
        self.assertEqual((ops[0]["calls"], ops[0]["retries"], ops[0]["outcome"]), (2, 1, "ok"))
        self.assertEqual(len(self.events("llm_retry")), 1)
        self.assertNotIn("reasoning", self.create.await_args_list[1].kwargs.get("extra_body", {}))

    async def test_cancelled_call_outcome_cancelled(self):
        async def hang(**kwargs):
            await asyncio.sleep(10)
        self.create.side_effect = hang
        with self.assertRaises(TimeoutError):
            # Как route_templates.py: таймаут wait_for отменяет вызов
            await asyncio.wait_for(llm.complete_json([{"role": "user", "content": "x"}], retries=0,
                                                     label="route_intent"), timeout=0.05)
        call = self.events("llm_call_completed")[0]
        self.assertEqual((call["status"], call["cost_source"], call["cost_rub"]), ("cancelled", "unknown", None))
        op = self.events("llm_operation_completed")[0]
        self.assertEqual((op["operation"], op["outcome"], op["cost_unknown_calls"]), ("route_intent", "cancelled", 1))
        self.assertIsNone(op["cost_rub"])

    async def test_operation_record_has_no_message_text(self):
        self.create.side_effect = [completion(json.dumps({"reply": SECRET_REPLY}))]
        await llm.complete_json([{"role": "system", "content": "sys " + SECRET_USER},
                                 {"role": "user", "content": SECRET_USER}], label="chat_answer")
        text = json.dumps(self.events(), ensure_ascii=False)
        self.assertIn("llm_operation_completed", text)
        self.assertNotIn(SECRET_USER, text)
        self.assertNotIn(SECRET_REPLY, text)


if __name__ == "__main__":
    unittest.main()
