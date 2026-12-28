import asyncio
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from app import booking_search, prefetch
from app.tutu import (
    TutuError,
    TutuMCP,
    fetch_hotel_details,
    normalize_hotel,
    normalize_hotel_details,
    search_hotels,
    search_tickets,
    tutu,
)

START = date.today() + timedelta(days=10)
END = START + timedelta(days=3)
BRIEF = dict(destination="Казань", origin="Москва", start_date=START, end_date=END, travelers=2)


class BookingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        prefetch._cache.clear()
        self.calls = []
        self.release = asyncio.Event()

        async def hotels(args):
            self.calls.append(("hotel", args))
            await self.release.wait()
            return {
                **args,
                "hotels": [
                    {"id": "h1", "name": "Отель", "url": "https://hotel.tutu.ru/", "checkout_ref": {"secret": 1}}
                ],
            }

        async def tickets(args):
            self.calls.append((args["direction"], args))
            if args["direction"] == "return":
                raise TutuError("temporary failure")
            await self.release.wait()
            return {**args, "items": [{"id": "a1", "mode": "avia"}, {"id": "r1", "mode": "rail"}]}

        self.patch = patch.dict(prefetch._SEARCHERS, {"hotels": hotels, "tickets": tickets})
        self.patch.start()
        self.enabled = patch.object(prefetch, "get_settings", return_value=SimpleNamespace(tutu_enabled=True))
        self.enabled.start()
        self.enabled2 = patch.object(booking_search, "get_settings", return_value=SimpleNamespace(tutu_enabled=True))
        self.enabled2.start()

    async def asyncTearDown(self):
        self.release.set()
        await asyncio.gather(*(task for _, task in prefetch._cache.values()), return_exceptions=True)
        prefetch._cache.clear()
        self.patch.stop()
        self.enabled.stop()
        self.enabled2.stop()

    async def test_automatic_start_partial_failure_dedup_and_selection(self):
        prefetch.after_form(BRIEF)
        first = booking_search.search_snapshot(BRIEF)
        self.assertEqual([r["status"] for r in first.values()], ["loading"] * 3)
        await asyncio.sleep(0)
        self.assertEqual({a for a, _ in self.calls}, {"hotel", "outbound", "return"})
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(booking_search.search_snapshot(BRIEF)["return"]["status"], "error")
        self.release.set()
        await asyncio.sleep(0)
        snap = booking_search.search_snapshot(BRIEF)
        self.assertEqual(snap["hotel"]["status"], "ready")
        self.assertEqual(snap["outbound"]["status"], "ready")
        self.assertEqual(snap["return"]["status"], "error")
        self.assertEqual({i["mode"] for i in snap["outbound"]["result"]["items"]}, {"rail", "avia"})
        self.assertNotIn("checkout_ref", snap["hotel"]["result"]["items"][0])
        self.assertEqual(len(self.calls), 3)
        key = snap["hotel"]["key"]
        with patch.object(booking_search, "checkout_link", return_value="https://hotel.tutu.ru/checkout"):
            offer = await booking_search.choose_offer(BRIEF, "hotel", "h1", key)
        self.assertEqual(offer["url"], "https://hotel.tutu.ru/checkout")
        self.assertEqual(
            (offer["check_in"], offer["check_out"], offer["adults"]), (START.isoformat(), END.isoformat(), 2)
        )
        self.assertEqual(offer["name"], "Отель")
        self.assertIsNone(await booking_search.choose_offer({**BRIEF, "destination": "Сочи"}, "hotel", "h1", key))
        self.assertIsNone(await booking_search.choose_offer(BRIEF, "hotel", "fake", key))

    async def test_hotel_details_are_scoped_to_current_offer_or_saved_dates(self):
        prefetch.after_form(BRIEF)
        await asyncio.sleep(0)
        self.release.set()
        await asyncio.sleep(0)
        key = booking_search.search_snapshot(BRIEF)["hotel"]["key"]
        with patch.object(booking_search, "fetch_hotel_details", return_value={"rooms": []}) as load:
            self.assertIsNone(await booking_search.hotel_details(BRIEF, "fake", key))
            self.assertIsNone(await booking_search.hotel_details(BRIEF, "h1", "wrong"))
            self.assertEqual(load.call_count, 0)
            self.assertEqual(await booking_search.hotel_details(BRIEF, "h1", key), {"rooms": []})
            load.assert_awaited_once_with("h1", START.isoformat(), END.isoformat(), 2)
            saved = dict(id="h1", check_in=START.isoformat(), check_out=END.isoformat(), adults=3)
            await booking_search.hotel_details({**BRIEF, "destination": "Сочи"}, "h1", None, saved)
            self.assertEqual(load.call_args.args, ("h1", START.isoformat(), END.isoformat(), 3))
            saved.update(id="h1:old-rate", hotel_id="h1")
            await booking_search.hotel_details(BRIEF, "h1:old-rate", None, saved)
            self.assertEqual(load.call_args.args, ("h1", START.isoformat(), END.isoformat(), 3))

    async def test_missing_dates_origin_same_city_and_disabled(self):
        self.assertEqual(
            booking_search.search_snapshot({"destination": "Казань", "days": 1})["hotel"]["status"], "unavailable"
        )
        snap = booking_search.search_snapshot({**BRIEF, "origin": "Казань", "accommodation": "есть жильё"})
        self.assertTrue(all(r["status"] == "unavailable" for r in snap.values()))
        snap = booking_search.search_snapshot({**BRIEF, "travelers": 7})
        self.assertTrue(all(r["status"] == "unavailable" for r in snap.values()))
        snap = booking_search.search_snapshot({**BRIEF, "start_date": "2030-02-30", "end_date": None})
        self.assertTrue(all(r["status"] == "unavailable" for r in snap.values()))
        with patch.object(booking_search, "get_settings", return_value=SimpleNamespace(tutu_enabled=False)):
            self.assertTrue(all(r["status"] == "disabled" for r in booking_search.search_snapshot(BRIEF).values()))
        self.assertEqual(self.calls, [])

    async def test_undated_search_requires_explicit_preview(self):
        brief = {"origin": "Москва", "destination": "Казань", "days": 3, "travelers": 2}
        prefetch.after_form(brief)
        self.assertTrue(all(not row.get("key") for row in booking_search.search_snapshot(brief).values()))
        await asyncio.sleep(0)
        self.assertFalse(self.calls)

    async def test_undated_preview_search_and_no_selection(self):
        brief = {"origin": "Москва", "destination": "Казань", "days": 3, "travelers": 2}
        brief["preview_weekend"] = True
        effective, provisional = prefetch.booking_dates(brief)
        self.assertTrue(provisional)
        start = date.fromisoformat(effective["start_date"])
        self.assertEqual(start.weekday(), 5)
        self.assertEqual(date.fromisoformat(effective["end_date"]), start + timedelta(days=2))
        prefetch.after_form(brief)
        snap = booking_search.search_snapshot(brief)
        self.assertTrue(all(r["preliminary"] for r in snap.values()))
        self.assertEqual(snap["hotel"]["search_dates"]["start_date"], start.isoformat())
        await asyncio.sleep(0)
        self.assertEqual(len(self.calls), 3)
        self.release.set()
        await asyncio.sleep(0)
        snap = booking_search.search_snapshot(brief)
        self.assertIsNone(await booking_search.choose_offer(brief, "hotel", "h1", snap["hotel"]["key"]))
        self.assertEqual(snap["hotel"]["result"]["check_in"], start.isoformat())
        self.assertNotIn("start_date", brief)

    def test_weekend_dates_and_duration(self):
        for today, expected in [
            (date(2026, 12, 1), date(2026, 12, 5)),
            (date(2026, 12, 5), date(2026, 12, 5)),
            (date(2026, 12, 6), date(2026, 12, 12)),
        ]:
            effective, estimated = prefetch.booking_dates({"days": 2, "preview_weekend": True}, today=today)
            self.assertTrue(estimated)
            self.assertEqual(effective["start_date"], expected.isoformat())
            self.assertEqual(effective["end_date"], (expected + timedelta(days=1)).isoformat())
        self.assertEqual(prefetch.booking_dates(BRIEF), (BRIEF, False))
        self.assertEqual(prefetch.booking_dates({"start_date": START}), ({"start_date": START}, False))

    async def test_refresh_reuses_pending_and_retries_errors(self):
        booking_search.search_snapshot(BRIEF)
        booking_search.search_snapshot(BRIEF, refresh=True)
        await asyncio.sleep(0)
        self.assertEqual(len(self.calls), 3)
        booking_search.search_snapshot(BRIEF, refresh=True)
        await asyncio.sleep(0)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([name for name, _ in self.calls].count("return"), 2)

    def test_trip_dates_authoritative(self):
        trip = SimpleNamespace(meta={"brief": BRIEF}, destination="Сочи", start_date=None, end_date=None)
        brief = booking_search.trip_brief(trip)
        self.assertEqual(brief["destination"], "Сочи")
        self.assertIsNone(brief["start_date"])
        self.assertTrue(all(args is None for _, args in booking_search.queries(brief).values()))
        self.assertIsNone(brief["start_date"])


class MCPConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_independent_calls_share_single_initialization(self):
        mcp = TutuMCP()
        release = asyncio.Event()
        calls = []

        async def rpc(method, params=None, notify=False):
            calls.append((method, params))
            if method == "initialize":
                mcp._session_id = "test-session"
                return {}
            if method == "tools/call":
                await release.wait()
                return {"structuredContent": {"ok": params["name"]}}
            return None

        with patch.object(mcp, "_rpc", side_effect=rpc):
            tasks = [
                asyncio.create_task(mcp.call_tool(name, {})) for name in ("search_hotels", "search_avia", "search_rail")
            ]
            await asyncio.sleep(0)
            self.assertEqual(sum(m == "initialize" for m, _ in calls), 1)
            self.assertEqual(sum(m == "tools/call" for m, _ in calls), 3)
            release.set()
            result = await asyncio.gather(*tasks)
            self.assertEqual(len(result), 3)

    async def test_concurrent_searches_share_session_timeout_then_can_retry(self):
        import httpx

        mcp = TutuMCP()

        async def fail(*args, **kwargs):
            await asyncio.sleep(0)
            raise httpx.ConnectTimeout("partner timeout")

        with patch.object(mcp, "_rpc", side_effect=fail) as rpc:
            errors = await asyncio.gather(
                *(mcp.call_tool(name, {}) for name in ("search_rail", "search_avia", "search_hotels")),
                return_exceptions=True,
            )
            self.assertTrue(all(isinstance(err, TutuError) for err in errors))
            self.assertEqual(rpc.call_count, 1)
            with self.assertRaises(TutuError):
                await mcp.call_tool("search_rail", {})
            self.assertEqual(rpc.call_count, 2)

    async def test_provider_tools_receive_structured_arguments(self):
        calls = []

        async def tool(name, args):
            calls.append((name, args))
            if name == "search_hotels":
                return {
                    "stay": {"check_in": args["check_in"], "check_out": args["check_out"], "nights": 3},
                    "hotels": [{"hotel_id": 55, "name": "Тест", "best_offer": {"price": {"amount": 15000}}}],
                }
            return {"offers": [{"offer_id": name, "price": {"amount": 1000}, "price_party": {"amount": 2000}}]}

        with patch.object(tutu, "call_tool", side_effect=tool):
            results = await asyncio.gather(
                search_hotels(prefetch.hotel_args(BRIEF)),
                search_tickets(prefetch.ticket_args(BRIEF, "outbound")),
                search_tickets(prefetch.ticket_args(BRIEF, "return")),
            )
        self.assertEqual(len(calls), 5)
        self.assertEqual({item["mode"] for item in results[1]["items"]}, {"rail", "avia"})
        self.assertEqual(results[0]["hotels"][0]["price_total"], 15000)
        self.assertEqual(results[2]["origin"], "Казань")
        self.assertEqual(results[2]["destination"], "Москва")
        self.assertEqual(
            {args["departure_date"] for name, args in calls if name != "search_hotels"},
            {START.isoformat(), END.isoformat()},
        )


if __name__ == "__main__":
    unittest.main()


class HotelDetailsTests(unittest.IsolatedAsyncioTestCase):
    def test_listing_photos_and_review_summary(self):
        hotel = normalize_hotel(
            {
                "hotel_id": "123",
                "name": "Отель",
                "photos": [
                    "https://img.test/one.jpg",
                    "javascript:bad",
                    "https://img.test/two.jpg",
                    "https://img.test/one.jpg",
                ],
                "review_summary": {"rating": 9.2, "review_count": 45},
                "best_offer": {"price": {"amount": 18000, "currency": "RUB"}, "room_size_sqm": 23},
            },
            {"nights": 3},
        )
        self.assertEqual(hotel["photos"], ["https://img.test/one.jpg", "https://img.test/two.jpg"])
        self.assertEqual(hotel["photo"], hotel["photos"][0])
        self.assertEqual(hotel["rating"], 9.2)
        self.assertEqual(hotel["review_count"], 45)
        self.assertEqual(hotel["room_size_sqm"], 23)
        self.assertEqual(hotel["price_total"], 18000)

    async def test_live_details_arguments_and_actual_room_rates(self):
        response = {
            "hotel": {
                "address": "Улица 1",
                "photos": ["https://img.test/hotel.jpg"],
                "review_summary": {"rating": 9.2, "review_count": 45},
            },
            "rooms": [
                {
                    "room_name": "Люкс",
                    "room_size_sqm": 45,
                    "photos": ["https://img.test/room.jpg"],
                    "rates": [
                        {
                            "price": {"amount": 30000, "currency": "RUB"},
                            "breakfast_included": False,
                            "meal": {"name": "Без питания"},
                            "offerpack_hash": "private",
                        },
                        {
                            "price": {"amount": 34000, "currency": "RUB"},
                            "breakfast_included": True,
                            "meal": {"name": "Завтрак включён"},
                            "free_cancellation": True,
                        },
                    ],
                }
            ],
        }
        with patch.object(tutu, "call_tool", return_value=response) as call:
            result = await fetch_hotel_details("123", START.isoformat(), END.isoformat(), 2)
        call.assert_awaited_once_with(
            "get_offer_details",
            {
                "product_type": "hotels",
                "offer_id": "123",
                "check_in": START.isoformat(),
                "check_out": END.isoformat(),
                "adults": 2,
                "view": "compact",
            },
        )
        self.assertEqual(result["review_count"], 45)
        room = result["rooms"][0]
        self.assertEqual(room["name"], "Люкс")
        self.assertEqual([rate["price_total"] for rate in room["rates"]], [30000, 34000])
        self.assertEqual([rate["breakfast"] for rate in room["rates"]], [False, True])
        self.assertNotIn("offerpack_hash", room["rates"][0])
        empty = normalize_hotel_details(
            {"hotel": {"photos": ["https://img.test/hotel.jpg"]}, "notices": [{"kind": "no_room_offers_for_dates"}]}
        )
        self.assertTrue(empty["no_inventory"])
        self.assertEqual(empty["rooms"], [])
