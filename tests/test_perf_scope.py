"""Контекст perf: schema_version, perf.scope и трассируемые пути middleware."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from app import perf


def read_events(directory):
    return [json.loads(line) for path in sorted(Path(directory).glob("*.jsonl"))
            for line in path.read_text().splitlines()]


class PerfScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        original = perf._dir
        perf._dir = Path(tmp.name)
        self.addCleanup(setattr, perf, "_dir", original)

    def run_middleware(self, method, path):
        calls = []

        async def app(scope, receive, send):
            calls.append(path)
            perf.bind(user_id=5)
            perf.account("llm", 10, input_tokens=3)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        async def send(message):
            pass

        asyncio.run(perf.ChatPerfMiddleware(app)({"type": "http", "method": method, "path": path}, None, send))
        return calls

    def test_event_has_schema_version(self):
        perf.event("probe", value=1)
        row = read_events(self.tmp)[0]
        self.assertEqual(row["schema_version"], 2)
        self.assertEqual(row["value"], 1)
        self.assertNotIn("request_id", row)   # вне контекста поля запроса не появляются

    def test_scope_outside_http_sets_run_id(self):
        with perf.scope(run_id="eval-1") as state:
            perf.bind(stage="ideas")
            perf.account("llm", 12.5, input_tokens=7)
            self.assertEqual(perf.call_index(), 2)
            perf.event("probe")
        self.assertIsNone(perf._state.get())
        self.assertEqual(state["llm_calls"], 1)
        self.assertEqual(state["input_tokens"], 7)
        row = read_events(self.tmp)[0]
        self.assertEqual(row["run_id"], "eval-1")
        self.assertEqual(row["stage"], "ideas")
        self.assertIsNone(row["endpoint"])
        self.assertEqual(row["request_id"], state["request_id"])

    def test_middleware_traces_destinations_and_recognize_place(self):
        for path, _endpoint, _trip_id in (("/chat/destinations", "/chat/destinations", None),
                                        ("/chat/planning/", "/chat/planning", None),
                                        ("/chat", "/chat", None),
                                        ("/trips/42/recognize-place", "/trips/{id}/recognize-place", 42),
                                        ("/trips/7/map-locations", "/trips/{id}/map-locations", 7)):
            self.assertEqual(self.run_middleware("POST", path), [path])
        done = [row for row in read_events(self.tmp) if row["event"] == "request_completed"]
        self.assertEqual([row["endpoint"] for row in done],
                         ["/chat/destinations", "/chat/planning", "/chat",
                          "/trips/{id}/recognize-place", "/trips/{id}/map-locations"])
        self.assertEqual([row["trip_id"] for row in done], [None, None, None, 42, 7])
        self.assertTrue(all(row["llm_calls"] == 1 and row["user_id"] == 5 and row["schema_version"] == 2
                            for row in done))
        started = [row for row in read_events(self.tmp) if row["event"] == "request_started"]
        self.assertEqual(started[3]["endpoint"], "/trips/{id}/recognize-place")
        self.assertIsNone(perf._state.get())

    def test_middleware_ignores_get_and_untraced_paths(self):
        for method, path in (("GET", "/chat"), ("GET", "/chat/history"), ("POST", "/chat/prepare"),
                             ("POST", "/trips/1/items"), ("POST", "/trips/abc/map-locations"),
                             ("POST", "/trips/1/map-locations/extra"), ("POST", "/chatx")):
            self.assertEqual(self.run_middleware(method, path), [path])
        self.assertEqual(read_events(self.tmp), [])

    def test_event_tolerates_state_without_new_keys(self):
        # Состояние в старом формате (без endpoint/run_id) не должно ломать запись
        token = perf._state.set({"request_id": "r1", "user_id": 1, "trip_id": 2, "stage": "ideas"})
        try:
            perf.event("probe")
        finally:
            perf._state.reset(token)
        row = read_events(self.tmp)[0]
        self.assertEqual((row["request_id"], row["trip_id"], row["stage"]), ("r1", 2, "ideas"))
        self.assertIsNone(row["endpoint"])
        self.assertIsNone(row["run_id"])


if __name__ == "__main__":
    unittest.main()
