"""События качества и воронки Ф2: agent_postcheck, trip_planned, trip_created, chat_web_search_result.
Проверяем состав полей и то, что в события не попадают тексты ответов и названия мест."""
import json
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import llm_obs
from app import workspace_versions as versions
from app.agent import PlanDay, PlanItem, TripPlan, run_agent, session_trip_items
from app.chat_consultation import answer_question
from app.models import Trip, TripItem, User

SECRET_PLACE = "СекретныйМузей"
SECRET_REPLY = "СЕКРЕТНЫЙ-ОТВЕТ"


class Recorder:
    """Подменяет perf.event: собирает события в память."""

    def __init__(self, test):
        self.events = []
        patcher = patch("app.perf.event", side_effect=lambda name, **f: self.events.append({"event": name, **f}))
        patcher.start()
        test.addCleanup(patcher.stop)

    def of(self, name):
        return [e for e in self.events if e["event"] == name]


def plan_with(*days):
    return TripPlan(title="Поездка", days=[PlanDay(day=n, items=items) for n, items in days])


class TripPlannedTests(unittest.TestCase):
    def test_trip_planned_has_checks_geo_and_no_names(self):
        rec = Recorder(self)
        plan = plan_with((1, [PlanItem(title=SECRET_PLACE, start_time=time(10)), PlanItem(title="b")]),
                         (2, [PlanItem(title=SECRET_PLACE.lower()), PlanItem(title="c")]))
        items = [{"kind": "place", "location_name": SECRET_PLACE, "lat": 55.0, "lon": 37.0},
                 {"kind": "place", "location_name": "b", "lat": None, "lon": None},
                 {"kind": "place", "location_name": "x", "lat": 1.0, "lon": 2.0},
                 {"kind": "note", "location_name": None, "lat": None, "lon": None}]
        llm_obs.record_trip_planned(42, plan, items, route_source="llm", expected_days=3, first=True)
        [event] = rec.of("trip_planned")
        self.assertEqual({k: event[k] for k in ("trip_id", "route_source", "first", "expected_days", "days", "items")},
                         {"trip_id": 42, "route_source": "llm", "first": True, "expected_days": 3, "days": 2,
                          "items": 4})
        self.assertEqual(event["checks"], {"V1": False, "V2": True, "V3": True, "V4": True, "V5": False, "V6": False})
        self.assertAlmostEqual(event["geo_coverage"], 0.6667, places=4)
        self.assertNotIn(SECRET_PLACE.casefold(), json.dumps(event, ensure_ascii=False).casefold())

    def test_trip_planned_without_places_or_expected_days(self):
        rec = Recorder(self)
        plan = plan_with((1, [PlanItem(title="a", kind="transport"), PlanItem(title="b", kind="stay")]))
        llm_obs.record_trip_planned(7, plan, [], route_source="template_manual", expected_days=None, first=False)
        [event] = rec.of("trip_planned")
        self.assertIsNone(event["geo_coverage"])
        self.assertIsNone(event["expected_days"])
        self.assertEqual(set(event["checks"]), {"V2", "V3", "V4", "V5"})   # V1 и V6 не оцениваются
        self.assertFalse(event["first"])
        # Мусор не роняет вызывающий код
        llm_obs.record_trip_planned(8, None, None, route_source=None, expected_days="3", first=True)
        self.assertEqual(rec.of("trip_planned")[-1]["checks"], {"V2": True, "V3": True, "V4": True, "V5": True})

    def test_trip_created_and_web_result_enums(self):
        rec = Recorder(self)
        llm_obs.record_trip_created(5, entry="chat")
        llm_obs.record_trip_created(6, entry="other")
        llm_obs.record_web_search_result(cards_proposed=4, cards_verified=3, status="ok")
        llm_obs.record_web_search_result(cards_proposed=0, cards_verified=0, status="weird")
        self.assertEqual([e["entry"] for e in rec.of("trip_created")], ["chat", "unknown"])
        web = rec.of("chat_web_search_result")
        self.assertEqual((web[0]["cards_proposed"], web[0]["cards_verified"], web[0]["status"]), (4, 3, "ok"))
        self.assertEqual(web[1]["status"], "error")


class FirstPlanTests(unittest.IsolatedAsyncioTestCase):
    """first — по метке meta["_first_plan_at"], а не по status: ручная правка его не занимает."""

    def test_first_plan_claimed_once_with_utc_iso_mark(self):
        trip = Trip(user_id=1, title="t", status="draft", meta={"stage": "planning"})
        self.assertTrue(llm_obs.claim_first_plan(trip))
        mark = trip.meta[llm_obs.FIRST_PLAN_KEY]
        self.assertEqual(datetime.fromisoformat(mark).utcoffset(), timedelta(0))
        self.assertEqual(trip.meta["stage"], "planning")
        self.assertFalse(llm_obs.claim_first_plan(trip))
        self.assertEqual(trip.meta[llm_obs.FIRST_PLAN_KEY], mark)   # повторная сборка метку не двигает

    def test_manual_planned_status_does_not_take_first(self):
        # Пользователь добавил место вручную: status=planned, но метки нет — первый сгенерированный маршрут
        trip = Trip(user_id=1, title="t", status="planned", meta={"stage": "planned"})
        self.assertTrue(llm_obs.claim_first_plan(trip))
        self.assertTrue(llm_obs.claim_first_plan(Trip(user_id=1, title="t", status="draft", meta=None)))

    def test_manual_edit_path_does_not_set_mark(self):
        # trips.py: ручной перевод draft→planned не ставит метку и не пишет trip_planned
        source = (Path(__file__).resolve().parents[1] / "app/routers/trips.py").read_text(encoding="utf-8")
        manual = source[source.index('if trip.status == "draft":'):]
        manual = manual[:manual.index("await session.commit()")]
        self.assertNotIn("claim_first_plan", manual)
        self.assertNotIn("record_trip_planned", manual)

    async def test_undo_keeps_first_plan_mark(self):
        trip = Trip(id=3, user_id=1, title="t", status="planned",
                    meta={"stage": "planned", llm_obs.FIRST_PLAN_KEY: "2026-12-06T10:00:00+00:00"})
        before = {"title": "t", "destination": None, "status": "draft", "meta": {"stage": "planning"},
                  "start_date": None, "end_date": None, "items": []}
        session = SimpleNamespace(execute=AsyncMock(), flush=AsyncMock(), add=lambda _: None)
        await versions.restore(session, trip, before)
        self.assertEqual(trip.status, "draft")
        self.assertEqual(trip.meta[llm_obs.FIRST_PLAN_KEY], "2026-12-06T10:00:00+00:00")
        self.assertFalse(llm_obs.claim_first_plan(trip))


class SessionItemsTests(unittest.TestCase):
    def test_session_trip_items_new_objects_and_garbage(self):
        mine, other = (TripItem(trip_id=1, day=1, position=0, title="a"),
                       TripItem(trip_id=2, day=1, position=0, title="b"))
        session = SimpleNamespace(new=[mine, other, object()], identity_map={})
        self.assertEqual(session_trip_items(session, 1), [mine])
        self.assertEqual(session_trip_items(object(), 1), [])


class AgentPostcheckTests(unittest.IsolatedAsyncioTestCase):
    async def run_turn(self, trip, *answers):
        rec = Recorder(self)
        settings = SimpleNamespace(tutu_enabled=False, llm_reasoning_search="none", llm_reasoning_plan="low")
        with patch("app.agent.get_settings", return_value=settings), \
                patch("app.agent.complete_json", new=AsyncMock(side_effect=list(answers))) as llm:
            result = await run_agent(User(id=1, preferences={}), trip, [], "Привет")
        return rec, result, llm

    async def test_postcheck_records_server_corrections(self):
        trip = Trip(user_id=1, title="t", meta={"stage": "discovery"}, items=[])
        rec, result, llm = await self.run_turn(trip, {
            "reply": SECRET_REPLY + " Куда едем? А когда?", "stage": "transport",
            "quick_replies": ["Казань", "Сочи", "Расскажите о себе"], "hotel_ids": ["h1"], "ticket_ids": ["t1"]})
        self.assertEqual(llm.await_count, 1)
        [event] = rec.of("agent_postcheck")
        self.assertEqual({k: event[k] for k in ("stage", "stage_model", "stage_out", "reply_trimmed",
                                               "quick_replies_in", "quick_replies_out", "unknown_ids", "forced_plan")},
                         {"stage": "discovery", "stage_model": "transport", "stage_out": "discovery",
                          "reply_trimmed": True, "quick_replies_in": 3, "quick_replies_out": 2,
                          "unknown_ids": 2, "forced_plan": False})
        self.assertNotIn(SECRET_REPLY, json.dumps(rec.events, ensure_ascii=False, default=str))
        self.assertEqual(result.output.stage, "discovery")   # поведение enforce_stages не изменилось

    async def test_postcheck_forced_plan_and_shown_tickets(self):
        trip = Trip(user_id=1, title="t", items=[], meta={
            "stage": "ideas", "brief": {"destination": "Казань", "days": 2, "origin": "Москва", "travelers": 1},
            "ideas": [{"id": "i1", "title": "x", "status": "liked"}],
            "tickets": {"outbound": {"items": [{"id": "old"}]}}})
        plan = {"title": "Казань",
                "days": [{"day": 1, "items": [{"title": "a"}, {"title": "b"}]},
                         {"day": 2, "items": [{"title": "c"}, {"title": "d"}]}]}
        rec, result, llm = await self.run_turn(
            trip, {"reply": "Идеи готовы", "stage": "ideas", "ticket_choice_ids": ["old", "nope"]},
            {"reply": "План готов", "stage": "planned", "trip": plan})
        self.assertEqual(llm.await_count, 2)
        self.assertEqual(llm.await_args_list[1].kwargs["label"], "agent_force_plan")
        [event] = rec.of("agent_postcheck")
        self.assertTrue(event["forced_plan"])
        self.assertEqual(event["unknown_ids"], 1)   # "old" уже показан, "nope" — чужой
        self.assertEqual(event["stage_out"], result.output.stage)


class WebSearchResultTests(unittest.IsolatedAsyncioTestCase):
    settings = SimpleNamespace(polza_api_key="k", places_web_search_enabled=True, chat_web_search_model="m")

    async def ask(self, post_chat, found):
        rec = Recorder(self)
        trip = SimpleNamespace(destination="Казань", meta={"stage": "transport"}, items=[])
        with patch("app.chat_consultation.get_settings", return_value=self.settings), \
                patch("app.chat_consultation.post_chat", new=post_chat), \
                patch("app.chat_consultation.find_place", new=AsyncMock(side_effect=found)), \
                patch("app.chat_consultation.complete_json", new=AsyncMock(return_value={"reply": "x"})):
            await answer_question(trip, [], "Найди 2 ресторана")
        return rec.of("chat_web_search_result")

    async def test_cards_proposed_and_verified(self):
        raw = {"reply": SECRET_REPLY,
               "places": [{"title": SECRET_PLACE, "city": "Казань"}, {"title": "B", "city": "Казань"}]}
        payload = {"choices": [{"message": {"content": json.dumps(raw, ensure_ascii=False)}}],
                   "citations": [{"url": "https://example.org/a", "title": "A", "snippet": "A"}]}
        [event] = await self.ask(AsyncMock(return_value=payload), [{"name": "A", "lat": 55.8, "lon": 49.1}, None])
        self.assertEqual((event["cards_proposed"], event["cards_verified"], event["status"]), (2, 1, "ok"))
        self.assertEqual(set(event) - {"event"}, {"cards_proposed", "cards_verified", "status"})

    async def test_error_and_no_reply(self):
        import httpx
        [event] = await self.ask(AsyncMock(side_effect=httpx.ConnectError("boom")), [])
        self.assertEqual((event["cards_proposed"], event["cards_verified"], event["status"]), (0, 0, "error"))
        payload = {"choices": [{"message": {"content": json.dumps({"reply": "", "places": []})}}],
                   "citations": [{"url": "https://example.org/a", "title": "A", "snippet": "A"}]}
        [event] = await self.ask(AsyncMock(return_value=payload), [])
        self.assertEqual(event["status"], "no_reply")


if __name__ == "__main__":
    unittest.main()
