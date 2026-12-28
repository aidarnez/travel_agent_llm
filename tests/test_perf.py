import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from app import perf


class PerfTests(unittest.TestCase):
    def test_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = perf._dir
            perf._dir = Path(tmp)
            async def app(scope, receive, send):
                perf.bind(user_id=1, trip_id=2, stage="ideas")
                with perf.span("tool_call", tool_name="test"):
                    pass
                perf.account("llm", 40, input_tokens=10)
                await send({"type":"http.response.start","status":200,"headers":[]})
                await send({"type":"http.response.body","body":b"secret"})
            messages = []
            async def send(message): messages.append(message)
            try:
                asyncio.run(perf.ChatPerfMiddleware(app)({"type":"http","method":"POST","path":"/chat"}, None, send))
                rows = [json.loads(line) for line in next(Path(tmp).glob("*.jsonl")).read_text().splitlines()]
                self.assertEqual(len({row["request_id"] for row in rows}), 1)
                self.assertEqual(rows[-1]["trip_id"],2)
                self.assertEqual(rows[-1]["tool_calls"],1)
                self.assertEqual(rows[-1]["llm_calls"],1)
                self.assertEqual(rows[-1]["input_tokens"],10)
                self.assertNotIn("secret", str(rows))
                self.assertEqual(messages[0]["headers"][0][0],b"x-request-id")
                self.assertIsNone(perf._state.get())
            finally:
                perf._dir = original

if __name__ == "__main__":
    unittest.main()
