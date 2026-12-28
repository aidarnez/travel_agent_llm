import unittest
from datetime import date

from app.multicity_chat import _arrow_proposal, _explicit_add
from app.multicity_geo import _local_search, suggest_order
from app.multicity_schedule import build_timeline, instant, intervals, leg_times, lodging_dates


def city(key, name, zone, lat, lon):
    return {"key": key, "name": name, "tz": zone, "lat": lat, "lon": lon}


VIENNA = city("vie", "Вена", "Europe/Vienna", 48.21, 16.37)
ISTANBUL = city("ist", "Стамбул", "Europe/Istanbul", 41.0, 29.0)
PRAGUE = city("prg", "Прага", "Europe/Prague", 50.07, 14.43)
STOPS = [{"id": "a", "city": VIENNA, "days": 1}, {"id": "b", "city": ISTANBUL, "days": 2}]
LEG = {"id": "transfer", "from_stop_id": "a", "to_stop_id": "b", "origin": VIENNA, "destination": ISTANBUL}
START = date(2026, 12, 14)
POI = {"id": "sight", "title": "Музей", "lat": 41.01, "lon": 29.0}


class MulticityTests(unittest.TestCase):
    def test_localities_support_country_namesakes_and_timezone(self):
        istanbul = _local_search("Istanbul, Turkey")[0]
        self.assertEqual(istanbul["tz"], "Europe/Istanbul")
        self.assertEqual(istanbul["country_code"], "TR")
        self.assertTrue(all(c["country_code"] == "TR" for c in _local_search("Turkey")))
        self.assertTrue(all(c["country_code"] == "RU" for c in _local_search("Москва, Russia")))

    def test_unknown_leg_keeps_day_available_without_asserting_times(self):
        days, conflicts = build_timeline(STOPS, [LEG], [], START, {"ist": [POI]})
        self.assertEqual(len(days), 3)
        self.assertEqual(conflicts, [])
        self.assertTrue(any("Время уточняется" in item["title"] for item in days[1]["items"]))
        sight = next(x for x in days[1]["items"] if x["kind"] == "place")
        self.assertIsNone(sight["time"])

    def test_overnight_changes_only_dependent_days(self):
        ticket = {"source": "ticket", "mode": "avia", "departure_at": "2026-12-15T21:40:00+01:00",
                  "arrival_at": "2026-12-16T02:05:00+03:00"}
        leg = {**LEG, "travel": ticket}
        self.assertEqual((leg_times(leg)[1] - leg_times(leg)[0]).total_seconds(), 8700)
        old, _ = build_timeline(STOPS, [LEG], [], START, {"ist": [POI]})
        new, conflicts = build_timeline(STOPS, [leg], [], START, {"ist": [POI]})
        self.assertEqual(old[0], new[0])
        self.assertTrue(any(x["title"].startswith("Прибытие") for x in new[2]["items"]))
        self.assertFalse(any(x["kind"] == "place" for x in new[1]["items"]))
        self.assertEqual(conflicts, [])

    def test_late_arrival_conflicts_with_pinned_event(self):
        ticket = {"source": "manual", "mode": "rail", "departure_at": "2026-12-15T11:00",
                  "arrival_at": "2026-12-15T19:00"}
        pinned = {"id": 42, "stop_id": "b", "day": 1, "time": "17:00", "title": "Концерт", "manual": True}
        days, conflicts = build_timeline(STOPS, [{**LEG, "travel": ticket}], [pinned], START, {})
        self.assertEqual(conflicts[0]["pin_id"], 42)
        self.assertTrue(any(x["id"] == 42 and x["time"] == "17:00" for x in days[1]["items"]))

    def test_suggest_order_and_repeat_visit_ids(self):
        stops = [STOPS[0], STOPS[1], {"id": "c", "city": PRAGUE, "days": 1},
                 {"id": "d", "city": VIENNA, "days": 1}]
        result = suggest_order(stops)
        self.assertEqual([s["id"] for s in result], ["a", "d", "c", "b"])

    def test_chat_recognizes_explicit_order_and_addition(self):
        proposal = _arrow_proposal("Собери маршрут Вена → Прага → Берлин на 7 дней")
        self.assertEqual([s.city for s in proposal.stops], ["Вена", "Прага", "Берлин"])
        self.assertEqual(sum(s.days for s in proposal.stops), 7)
        add = _explicit_add("Добавь город Прага на 3 дня", [{"city": "Вена", "days": 2}])
        self.assertEqual((add.stops[-1].city, add.stops[-1].days), ("Прага", 3))
        self.assertIsNone(_arrow_proposal("Как добраться Вена → Прага?"))

    def test_intermediate_checkout_can_fall_on_transfer_day(self):
        spans = intervals(STOPS, START)
        self.assertEqual(lodging_dates(STOPS[0], spans, [LEG], STOPS),
                         (date(2026, 12, 14), date(2026, 12, 15)))
        with_hotel = [{**STOPS[0], "stay": {"name": "Отель", "check_in": "2026-12-14",
                      "check_out": "2026-12-15"}}, STOPS[1]]
        route, conflicts = build_timeline(with_hotel, [LEG], [], START, {})
        self.assertFalse(conflicts)
        self.assertTrue(any(x["title"].startswith("Выезд") for x in route[1]["items"]))

    def test_dst_nonexistent_local_time_rejected(self):
        with self.assertRaises(ValueError):
            instant("2026-03-29T02:10", "Europe/Vienna")


if __name__ == "__main__":
    unittest.main()
