import asyncio
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import booking_options, prefetch
from app.booking_filters import BookingFilters, effective_filters, filter_patch, hotel_match, qualified, ticket_match
from app.tutu import hotel_rate_items, normalize_hotel_details


def leg(key, mode, day, price, direction="outbound"):
    return {
        "id": key,
        "mode": mode,
        "currency": "RUB",
        "price_total": price,
        "price_estimate": mode == "rail",
        "departure_at": str(day) + "T09:00:00+03:00",
        "arrival_at": str(day) + "T11:45:00+03:00",
        "carrier": "РЖД" if mode == "rail" else "Победа",
        "from": "Москва" if direction == "outbound" else "Казань",
        "to": "Казань" if direction == "outbound" else "Москва",
        "duration_min": 165,
        "transfers": 0,
        "bags": True,
        "url": "https://www.tutu.ru/",
    }


class BookingFilterTests(unittest.TestCase):
    def test_budget_seed_partial_patch_and_unlimited(self):
        brief = {"budget": "до 50 000 ₽ на всю поездку", "transport": "самолёт"}
        self.assertIsNone(effective_filters(brief).tickets.budget)
        self.assertEqual(effective_filters(brief).tickets.mode, "avia")
        data = filter_patch(
            {"tickets": {"budget": 9000, "return": {"departure": {"period": "evening"}}}},
            BookingFilters.model_validate(
                {"tickets": {"budget": None, "outbound": {"arrival": {"period": "exact", "minutes": 780}}}}
            ),
        )
        self.assertIsNone(effective_filters({**brief, "booking_filters": data}).tickets.budget)
        self.assertEqual(data["tickets"]["return"]["departure"]["period"], "evening")
        self.assertEqual(data["tickets"]["outbound"]["arrival"]["minutes"], 780)

    def test_explicit_time_uses_local_clock_and_uncertain_facts_are_separate(self):
        basis = effective_filters({}).model_dump(by_alias=True)["tickets"]
        window = {"departure": {"period": "morning", "minutes": 0}, "arrival": {"period": "exact", "minutes": 840}}
        candidate = {**leg("rail", "rail", date.today(), 3200), "arrival_at": "2026-12-21T14:00:00+05:00"}
        self.assertEqual(ticket_match(candidate, basis, window), [])
        self.assertIsNone(ticket_match({**candidate, "arrival_at": "2026-12-21T14:01:00+05:00"}, basis, window))
        self.assertEqual(
            qualified(
                [{**candidate, "mode": "avia"}], lambda item: ticket_match(item, {**basis, "refundable": True}, window)
            )[1][0]["unverified"],
            ["возврат"],
        )

    def test_specific_hotel_rates_keep_privacy_and_checkout_reference_separate(self):
        details = normalize_hotel_details(
            {
                "rooms": [
                    {
                        "room_name": "Двухместный номер",
                        "room_amenities": [{"name": "Ванная комната"}],
                        "rates": [
                            {"price": {"amount": 8800}, "meal": {"name": "Без питания"}, "offerpack_hash": "secret1"},
                            {"price": {"amount": 9900}, "meal": {"name": "Завтрак"}, "offerpack_hash": "secret2"},
                        ],
                    },
                    {
                        "room_name": "Номер",
                        "room_amenities": [{"code": "private_bathroom"}],
                        "rates": [
                            {"price": {"amount": 12700}, "meal": {"name": "Без питания"}, "offerpack_hash": "secret3"},
                        ],
                    },
                ]
            },
            include_checkout=True,
        )
        stay = {"check_in": "2027-01-03", "check_out": "2027-01-05"}
        rates = hotel_rate_items(
            {"id": "h", "name": "Отель", "nights": 2, "url": "https://hotel.tutu.ru"}, details, stay, 2
        )
        self.assertEqual(len({rate["id"] for rate in rates}), 3)
        self.assertEqual([rate["breakfast"] for rate in rates], [False, True, False])
        prefs = BookingFilters.model_validate(
            {"hotel": {"budget": 5500, "budget_unit": "night", "private_room": True, "private_bath": True}}
        ).hotel.model_dump()
        exact, closest = qualified(rates, lambda rate: hotel_match(rate, prefs))
        self.assertFalse(exact)
        self.assertEqual([item["unverified"] for item in closest], [["свой санузел"], ["свой санузел"]])
        self.assertEqual(rates[0]["checkout_ref"]["offer_pack_hash"], "secret1")
        self.assertNotIn("checkout_ref", booking_options._public(rates[0]))


class BookingOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        prefetch._cache.clear()
        self.start = date.today() + timedelta(days=15)
        self.end = self.start + timedelta(days=2)
        self.brief = {
            "origin": "Москва",
            "destination": "Казань",
            "travelers": 2,
            "start_date": self.start,
            "end_date": self.end,
            "budget": "50 000",
            "booking_filters": {"tickets": {"itinerary": "roundtrip"}},
        }
        self.calls = []

        async def tickets(args):
            self.calls.append(args)
            day = date.fromisoformat(args["date"])
            shifted = day == (self.start if args["direction"] == "outbound" else self.end) + timedelta(days=1)
            identifier = args["mode"] + args["direction"] + str(day)
            if args.get("return_date"):
                first = leg(identifier, "avia", day, 16000)
                first["legs"] = [
                    first.copy(),
                    leg(identifier + "-return", "avia", args["return_date"], 16000, "return"),
                ]
                return {"items": [first]}
            return {"items": [leg(identifier, "rail", day, 5000 if shifted else 6500, args["direction"])]}

        self.search_patch = patch.dict(prefetch._SEARCHERS, {"tickets": tickets})
        self.search_patch.start()
        self.setting_patch = patch.object(prefetch, "get_settings", return_value=SimpleNamespace(tutu_enabled=True))
        self.setting_patch.start()
        self.option_patch = patch.object(
            booking_options, "get_settings", return_value=SimpleNamespace(tutu_enabled=True)
        )
        self.option_patch.start()

    async def asyncTearDown(self):
        await asyncio.gather(*(task for _, task in prefetch._cache.values()), return_exceptions=True)
        prefetch._cache.clear()
        self.search_patch.stop()
        self.setting_patch.stop()
        self.option_patch.stop()

    async def test_preview_and_save_both_choices_and_reject_changed_dates(self):
        await self.check_preview_choices(split=False)

    async def test_preview_two_independent_directions_and_hotel(self):
        await self.check_preview_choices(split=True)

    async def check_preview_choices(self, *, split):
        from unittest.mock import MagicMock

        from fastapi import HTTPException

        from app.routers.chat import PrepareTripRequest, PreviewRequest, prepare_trip, preview_offers

        user = SimpleNamespace(id=1, preferences={})
        session = MagicMock(commit=AsyncMock())
        brief = dict(destination="Казань", origin="Москва", days=3, travelers=2, start_date=str(self.start))
        filters = {
            "tickets": {"mode": "rail", "itinerary": "outbound" if split else "roundtrip"},
            "hotel": {"min_rating": 8},
        }

        async def hotels(args):
            return dict(
                **args, hotels=[dict(id="h", rating=9, price_total=8400, name="Отель", url="https://hotel.tutu.ru/")]
            )

        choices = []
        with (
            patch.dict(prefetch._SEARCHERS, {"hotels": hotels}),
            patch.object(prefetch, "after_form"),
            patch("app.routers.chat.present_trip", AsyncMock()) as present,
        ):
            for scope in ("tickets", "hotel"):
                payload = PreviewRequest(brief=brief, booking_filters=filters, scope=scope, split=split)
                await preview_offers(payload, user)
                await asyncio.sleep(0)
                result = await preview_offers(payload, user)
                for kind, row in result["sections"].items():
                    choices.append(dict(kind=kind, search_key=row["key"], item_id=row["result"]["items"][0]["id"]))
            self.assertEqual(
                [c["kind"] for c in choices], ["outbound", "return", "hotel"] if split else ["roundtrip", "hotel"]
            )
            if split:
                self.assertNotEqual(choices[0]["search_key"], choices[1]["search_key"])
                invalid = PrepareTripRequest(brief=brief, booking_filters=filters, choices=[choices[0], choices[0]])
                with self.assertRaises(HTTPException) as duplicate:
                    await prepare_trip(invalid, user, session)
                self.assertEqual(duplicate.exception.status_code, 422)
            stale = PrepareTripRequest(brief={**brief, "days": 4}, booking_filters=filters, choices=choices)
            with self.assertRaises(HTTPException) as error:
                await prepare_trip(stale, user, session)
            self.assertEqual(error.exception.status_code, 409)
            session.add.assert_not_called()
            await prepare_trip(PrepareTripRequest(brief=brief, booking_filters=filters, choices=choices), user, session)
            trip = present.await_args.args[1]
            self.assertEqual(set(trip.meta["ticket_choice"]), {"outbound", "return"})
            self.assertEqual(trip.meta["hotel_choice"]["id"], "h")
            self.assertEqual(trip.meta["hotel_choice"]["check_out"], str(self.end))
            session.commit.assert_awaited_once()

    async def test_overnight_hotel_from_old_tab_and_recovery(self):
        from fastapi import HTTPException

        from app.hybrid.api import Plan
        from app.routers.chat import PreviewRequest, preview_offers, resolve_draft

        user = SimpleNamespace(id=1, preferences={})
        brief = dict(origin="Москва", destination="Казань", days=3, travelers=2, start_date=str(self.start))
        arrival = str(self.start + timedelta(days=1))
        filters = {"tickets": {"mode": "avia"}, "hotel": {}}

        async def tickets(args):
            flight = leg("flight", "avia", self.start, 5000)
            flight.update(departure_at=f"{self.start}T23:15+03:00", arrival_at=f"{arrival}T01:10+03:00")
            return {"items": [flight]}

        searches = []

        async def hotels(args):
            searches.append(args["check_in"])
            price = 5400 if args["check_in"] == arrival else 9800
            return dict(**args, hotels=[dict(id="h", name="Отель", price_total=price, url="https://hotel.tutu.ru/")])

        async def pick(kind, transport=()):
            req = PreviewRequest(
                brief=brief,
                booking_filters=filters,
                transport=transport,
                split=True,
                scope="hotel" if kind == "hotel" else "tickets",
            )
            await preview_offers(req, user)
            await asyncio.sleep(0)
            row = (await preview_offers(req, user))["sections"][kind]
            return dict(kind=kind, search_key=row["key"], item_id=row["result"]["items"][0]["id"])

        with patch.dict(prefetch._SEARCHERS, {"hotels": hotels, "tickets": tickets}):
            ticket = await pick("outbound")
            old = await pick("hotel")
            request = Plan(brief=brief, booking_filters=filters, choices=[old, ticket])
            with self.assertRaises(HTTPException) as error:
                await resolve_draft(request, user)
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(error.exception.detail["code"], "hotel_dates_changed")
            self.assertEqual(error.exception.detail["check_in"], arrival)
            self.assertEqual(searches, [str(self.start)])
            valid = await pick("hotel", [ticket])
            self.assertNotEqual(valid["search_key"], old["search_key"])
            plan = Plan(brief=brief, booking_filters=filters, choices=[valid, ticket])
            trip = await resolve_draft(plan, user)
            hotel = trip.meta["hotel_choice"]
            self.assertEqual(
                (hotel["check_in"], hotel["check_out"], hotel["price_total"]), (arrival, str(self.end), 5400)
            )
            self.assertEqual(trip.start_date, self.start)
            self.assertEqual(searches, [str(self.start), arrival])
            plan.choices[0].item_id = "missing"
            with self.assertRaises(HTTPException) as gone:
                await resolve_draft(plan, user)
            self.assertEqual(gone.exception.detail["code"], "hotel_offer_unavailable")

    async def test_roundtrip_selection_preserves_trip_dates_and_saved_hotel(self):
        self.assertEqual(
            booking_options.snapshot(self.brief, scope="tickets")["sections"]["roundtrip"]["status"], "loading"
        )
        await asyncio.sleep(0)
        row = booking_options.snapshot(self.brief, scope="tickets")["sections"]["roundtrip"]
        offers = row["result"]["items"]
        self.assertEqual([item["mode"] for item in offers], ["rail", "avia"])
        self.assertTrue(offers[0]["separate_tickets"])
        self.assertEqual(offers[0]["price_total"], 13000)
        self.assertEqual(len(self.calls), 5)
        with patch.object(booking_options, "checkout_link", AsyncMock(return_value="https://avia.tutu.ru/")):
            selected = await booking_options.select_offer(self.brief, "roundtrip", offers[0]["id"], row["key"])
        trip = SimpleNamespace(
            meta={"hotel_choice": {"id": "booked-hotel", "booked": True}}, start_date=self.start, end_date=self.end
        )
        booking_options.apply_selection(trip, selected)
        self.assertEqual(set(trip.meta["ticket_choice"]), {"outbound", "return"})
        self.assertEqual(trip.start_date, self.start)
        self.assertTrue(trip.meta["hotel_choice"]["booked"])

    def test_changing_a_linked_fare_and_checking_connection_times(self):
        trip = SimpleNamespace(
            meta={
                "ticket_choice": {
                    "outbound": {"id": "a", "roundtrip_id": "combined"},
                    "return": {"id": "b", "roundtrip_id": "combined"},
                }
            }
        )
        outbound = leg("new", "rail", self.start, 2500)
        booking_options.apply_selection(trip, {"tickets": {"outbound": outbound}})
        self.assertEqual(trip.meta["ticket_choice"], {"outbound": outbound})
        legs = {"outbound": outbound, "return": leg("other", "rail", self.start, 2100, "return")}
        self.assertFalse(booking_options.compatible_legs(legs))
        legs["return"]["departure_at"] = outbound["arrival_at"]
        self.assertFalse(booking_options.compatible_legs(legs))
        legs["return"] = leg("later", "rail", self.end, 2100, "return")
        self.assertTrue(booking_options.compatible_legs(legs))

    async def test_one_way_and_fixed_dates_stay_in_requested_direction(self):
        brief = {
            **self.brief,
            "booking_filters": {"tickets": {"itinerary": "return", "mode": "rail", "flexible_dates": False}},
        }
        booking_options.snapshot(brief, scope="tickets")
        await asyncio.sleep(0)
        sections = booking_options.snapshot(brief, scope="tickets")["sections"]
        self.assertEqual(list(sections), ["return"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["date"], str(self.end))

    async def test_train_arrives_on_first_morning_and_returns_following_night(self):
        prev = self.start - timedelta(days=1)
        after = self.end + timedelta(days=1)

        def train(identifier, day, start, finish, arrival, direction="outbound", price=3250):
            return {
                **leg(identifier, "rail", day, price, direction),
                "departure_at": f"{day}T{start}+03:00",
                "arrival_at": f"{finish}T{arrival}+03:00",
            }

        trains = {
            str(prev): [
                train("late", prev, "22:45", self.start, "07:10"),
                train("too_early", prev, "17:59", self.start, "09:00"),
                train("late_arrival", prev, "23:45", self.start, "12:00"),
            ],
            str(self.start): [
                train("normal", self.start, "06:00", self.start, "10:00"),
                train("wrong_morning", self.start, "22:45", self.start + timedelta(days=1), "07:00"),
            ],
            str(self.end): [train("normal_back", self.end, "18:05", self.end, "22:30", "return")],
            str(after): [
                train("next", after, "00:00", after, "07:30", "return"),
                train("last", after, "05:59", after, "10:50", "return"),
                train("too_late", after, "06:00", after, "10:00", "return"),
            ],
        }

        async def search(args):
            self.calls.append(args)
            return {"items": trains[args["date"]]}

        criteria = {"mode": "rail", "outbound": {"arrival": {"period": "morning"}}}
        brief = {**self.brief, "destination": "Санкт-Петербург", "booking_filters": {"tickets": criteria}}

        def find():
            return booking_options.snapshot(brief, scope="tickets", split=True)["sections"]

        def ids(row):
            return {x["id"] for x in row["result"]["items"]}

        with patch.dict(prefetch._SEARCHERS, {"tickets": search}):
            find()
            await asyncio.sleep(0)
            rows = find()
            self.assertEqual({q["date"] for q in self.calls}, set(trains))
            self.assertEqual(ids(rows["outbound"]), {"late", "normal"})
            self.assertEqual(ids(rows["return"]), {"normal_back", "next", "last"})
            trip = SimpleNamespace(meta={}, start_date=self.start, end_date=self.end)
            for direction, identifier in (("outbound", "late"), ("return", "next")):
                selected = await booking_options.select_offer(brief, direction, identifier, rows[direction]["key"])
                booking_options.apply_selection(trip, selected)
            self.assertEqual(len(self.calls), 4)
            self.assertTrue(booking_options.compatible_legs(trip.meta["ticket_choice"]))
            self.assertEqual(trip.meta["ticket_choice"]["return"]["overnight"], "next_night")
            self.assertEqual((trip.start_date, trip.end_date), (self.start, self.end))
            criteria["outbound"]["departure"] = {"period": "evening"}
            criteria["return"] = {"departure": {"period": "night"}}
            self.assertEqual(ids(find()["outbound"]), {"late"})
            self.assertEqual(ids(find()["return"]), {"next", "last"})
            criteria["return"]["include_overnight"] = False
            self.assertEqual(ids(find()["return"]), set())
            self.assertIsNone(booking_options.lookup(brief, "return", "next", rows["return"]["key"]))

    async def test_adjacent_search_is_rail_only_and_failure_keeps_day_offers(self):
        async def search(args):
            self.calls.append(args)
            if args["date"] != str(self.start):
                raise ValueError("night search failed")
            return {"items": [leg("normal", "avia", self.start, 4000)]}

        brief = {**self.brief, "booking_filters": {"tickets": {"mode": "both", "itinerary": "outbound"}}}
        with patch.dict(prefetch._SEARCHERS, {"tickets": search}):
            booking_options.snapshot(brief, scope="tickets")
            await asyncio.sleep(0)
            row = booking_options.snapshot(brief, scope="tickets")["sections"]["outbound"]
            self.assertEqual(row["status"], "partial")
            self.assertEqual([x["id"] for x in row["result"]["items"]], ["normal"])
            self.assertEqual([q["mode"] for q in self.calls], ["both", "rail"])


def test_sort_prefers_arrival_on_start_date_and_keeps_later_trips():
    day = "2027-01-04"
    late = dict(leg("late", "rail", day, 50), arrival_at="2027-01-05T07:50+03:00")
    same = leg("same", "avia", day, 90)
    night = dict(leg("night", "rail", day, 60), departure_at="2027-01-03T19:16+03:00")
    utc = dict(leg("utc", "avia", day, 10), arrival_at="2027-01-04T23:50Z", to={"timezone": "Europe/Moscow"})
    evening = dict(leg("evening", "rail", day, 5), arrival_at="2027-01-04T23:25+03:00")
    assert booking_options._sort_tickets([late, evening, same], "price", day) == [same, evening, late]
    items = [late, same, night, utc]
    assert booking_options._sort_tickets(items, "price", day) == [night, same, utc, late]
    assert booking_options._sort_tickets(items, "price") == [utc, late, night, same]
    pairs = [dict(legs=[x, late], price_total=x["price_total"]) for x in items]
    assert booking_options._sort_tickets(pairs, "price", day)[0]["legs"][0] == night
