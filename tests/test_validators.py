"""Валидаторы качества V1–V8 (app/eval/validators.py, docs/design/llm-metrics-design.md §6.1)."""
import unittest
from datetime import time
from types import SimpleNamespace

from app.agent import AgentOutput, PlanDay, PlanItem, TripPlan
from app.eval.validators import Check, as_flags, check_agent_output, check_geo, check_plan, count_unknown_ids


def item(title, kind="place", start=None, **fields):
    return PlanItem(title=title, kind=kind, start_time=start, **fields)


def day(number, *items):
    return PlanDay(day=number, items=list(items))


def plan(*days):
    return TripPlan(title="Поездка", days=list(days))


def full_day(number, count=3, prefix=None):
    prefix = prefix or f"d{number}"
    return day(number, *(item(f"{prefix}-{i}") for i in range(count)))


def flags(checks):
    return as_flags(checks)


class PlanStructureTests(unittest.TestCase):
    def test_v1_days_match(self):
        p = plan(full_day(1), full_day(2), full_day(3))
        self.assertTrue(flags(check_plan(p, expected_days=3))["V1"])
        result = flags(check_plan(p, expected_days=4))
        self.assertFalse(result["V1"])
        self.assertTrue(result["V2"])

    def test_v1_unknown_expected_days_skipped(self):
        p = plan(full_day(1), full_day(2))
        for expected in (None, 0, "3"):
            ids = [c.id for c in check_plan(p, expected_days=expected)]
            self.assertEqual(ids, ["V2", "V3", "V4", "V5"])

    def test_v2_gap_in_day_numbers(self):
        self.assertFalse(flags(check_plan(plan(full_day(1), full_day(3)), expected_days=None))["V2"])
        # Повтор номера дня — тоже ошибка нумерации
        self.assertFalse(flags(check_plan(plan(full_day(1), full_day(1, prefix="x")), expected_days=None))["V2"])
        # Порядок в списке не важен — важен набор 1..N
        self.assertTrue(flags(check_plan(plan(full_day(2), full_day(1)), expected_days=None))["V2"])

    def test_v3_bounds_inclusive(self):
        self.assertTrue(flags(check_plan(plan(full_day(1, 2), full_day(2, 8)), expected_days=None))["V3"])
        self.assertFalse(flags(check_plan(plan(full_day(1, 1), full_day(2, 3)), expected_days=None))["V3"])
        self.assertFalse(flags(check_plan(plan(full_day(1, 3), full_day(2, 9)), expected_days=None))["V3"])
        bad = next(c for c in check_plan(plan(full_day(1, 3), full_day(2, 9)), expected_days=None) if c.id == "V3")
        self.assertEqual(bad.detail, "bad_days=2")

    def test_v4_non_monotonic_time_fails(self):
        p = plan(day(1, item("a", start=time(10)), item("b", start=time(9)), item("c", start=time(12))))
        self.assertFalse(flags(check_plan(p, expected_days=None))["V4"])
        ok = plan(day(1, item("a", start=time(9)), item("b", start=time(9)), item("c", start=time(12))))
        self.assertTrue(flags(check_plan(ok, expected_days=None))["V4"])

    def test_v4_none_times_ignored(self):
        p = plan(day(1, item("a", start=time(9)), item("b"), item("c", start=time(11)), item("d")))
        self.assertTrue(flags(check_plan(p, expected_days=None))["V4"])
        # Время по дням независимо: утро второго дня раньше вечера первого — это нормально
        p = plan(day(1, item("a", start=time(20)), item("b", start=time(21))),
                 day(2, item("c", start=time(8)), item("d", start=time(9))))
        self.assertTrue(flags(check_plan(p, expected_days=None))["V4"])

    def test_v5_duplicate_titles_casefold_across_days(self):
        p = plan(day(1, item("Эрмитаж"), item("Парк")), day(2, item("  эрмитаж "), item("Музей")))
        checks = check_plan(p, expected_days=None)
        self.assertFalse(flags(checks)["V5"])
        detail = next(c for c in checks if c.id == "V5").detail
        self.assertEqual(detail, "duplicates=1")
        self.assertNotIn("рмитаж", detail)   # в detail нет названий мест
        # Повтор внутри одного дня — не V5
        same_day = plan(day(1, item("Парк"), item("парк")), day(2, item("a"), item("b")))
        self.assertTrue(flags(check_plan(same_day, expected_days=None))["V5"])

    def test_v5_transport_and_stay_exempt(self):
        p = plan(day(1, item("Отель", kind="stay"), item("Такси", kind="transport"), item("a")),
                 day(2, item("Отель", kind="stay"), item("Такси", kind="transport"), item("b")))
        self.assertTrue(flags(check_plan(p, expected_days=2))["V5"])

    def test_v5_meal_slots_without_venue_are_not_duplicates(self):
        p = plan(day(1, item("Обед"), item("Ужин в центре"), item("a")),
                 day(2, item("Обед"), item("Ужин в центре"), item("b")))
        self.assertTrue(flags(check_plan(p, expected_days=None))["V5"])

    def test_v5_venue_meal_still_checked(self):
        # «Обед» — слот, «Обед в Пельменной» — место: повтор реального места ловится
        p = plan(day(1, item("Обед"), item("Обед в Пельменной"), item("a")),
                 day(2, item("Обед"), item("Обед в Пельменной"), item("b")))
        checks = check_plan(p, expected_days=None)
        self.assertFalse(flags(checks)["V5"])
        self.assertEqual(next(c for c in checks if c.id == "V5").detail, "duplicates=1")
        mixed = plan(day(1, item("Обед"), item("a")), day(2, item("Обед в Пельменной"), item("b")))
        self.assertTrue(flags(check_plan(mixed, expected_days=None))["V5"])

    def test_v5_same_place_or_located_meal_still_duplicate(self):
        p = plan(day(1, item("Кремль"), item("a")), day(2, item("Кремль"), item("b")))
        self.assertFalse(flags(check_plan(p, expected_days=None))["V5"])
        located = plan(day(1, item("Обед", location_name="Тюбетей"), item("a")),
                       day(2, item("Обед", location_name="Тюбетей"), item("b")))
        self.assertFalse(flags(check_plan(located, expected_days=None))["V5"])


class GeoTests(unittest.TestCase):
    def test_v6_excludes_notes_and_null_location(self):
        items = [
            {"kind": "place", "location_name": "A", "lat": 55.7, "lon": 37.6},
            {"kind": "activity", "location_name": "B", "lat": 55.8, "lon": 37.5},
            SimpleNamespace(kind="place", location_name="C", lat=59.9, lon=30.3),   # как ORM TripItem
            {"kind": "place", "location_name": None, "lat": 55.7, "lon": 37.6},     # без названия
            {"kind": "place", "location_name": "E", "lat": None, "lon": None},      # без координат
            {"kind": "note", "location_name": None, "lat": None, "lon": None},      # заметки не считаются
            {"kind": "transport", "location_name": None},
            {"kind": "stay", "location_name": "H"},
        ]
        check, share = check_geo(items)
        self.assertEqual(share, 0.6)
        self.assertFalse(check.passed)
        self.assertEqual(check.detail, "located=3/5")
        check, share = check_geo(items[:3] + items[5:])
        self.assertEqual((check.passed, share), (True, 1.0))
        # NaN и bool не считаются координатами
        check, share = check_geo([{"kind": "place", "location_name": "A", "lat": float("nan"), "lon": 1.0},
                                  {"kind": "place", "location_name": "B", "lat": True, "lon": 1.0}])
        self.assertEqual(share, 0.0)

    def test_v6_empty_plan_returns_none(self):
        for items in ([], None, [{"kind": "note"}, {"kind": "transport"}]):
            check, share = check_geo(items)
            self.assertIsNone(share)
            self.assertEqual(check.id, "V6")


class AgentOutputTests(unittest.TestCase):
    def out(self, **fields):
        return AgentOutput(**{"reply": "Ок?", **fields})

    def test_v7_stage_override_detected(self):
        before, after = self.out(stage="lodging"), self.out(stage="transport")
        result = flags(check_agent_output(before, after, stage_in="transport"))
        self.assertEqual(result, {"V7a": False, "V7b": True, "V7c": True})
        self.assertTrue(flags(check_agent_output(after, after, stage_in="transport"))["V7a"])

    def test_v7_one_question_trim_detected(self):
        before = self.out(reply="Куда едем? Когда?")
        after = before.model_copy(update={"reply": "Куда едем?"})
        self.assertFalse(flags(check_agent_output(before, after, stage_in="discovery"))["V7b"])

    def test_v7_buttons_dropped(self):
        before = self.out(quick_replies=["Да", "Нет", "Расскажи подробнее"])
        after = before.model_copy(update={"quick_replies": ["Да", "Нет"]})
        checks = check_agent_output(before, after, stage_in="ideas")
        self.assertFalse(flags(checks)["V7c"])
        self.assertEqual(next(c for c in checks if c.id == "V7c").detail, "in=3 out=2")


class UnknownIdsTests(unittest.TestCase):
    def test_v8_unknown_hotel_and_ticket_ids(self):
        output = AgentOutput(reply="x", hotel_ids=["h1", "h9", "h9"], ticket_ids=["t1", "tX"],
                             ticket_choice_ids=["old1", "t2", "ghost"])
        hotel_search = {"hotels": [{"id": "h1"}, {"id": "h2"}]}
        ticket_searches = {"outbound": {"items": [{"id": "t1"}, {"id": "t2"}]}}
        shown = {"return": {"items": [{"id": "old1"}]}}
        # h9 (один раз, хоть и дважды), tX, ghost
        self.assertEqual(count_unknown_ids(output, hotel_search, ticket_searches, shown), 3)
        # Числовые id из выдачи сравниваются как строки
        self.assertEqual(count_unknown_ids(AgentOutput(reply="x", hotel_ids=["7"]), {"hotels": [{"id": 7}]}, {}, {}), 0)
        # Отели без поиска применить некуда — они чужие
        self.assertEqual(count_unknown_ids(AgentOutput(reply="x", hotel_ids=["h1"]), None, {}, {}), 1)

    def test_v8_none_lists_ok(self):
        self.assertEqual(count_unknown_ids(AgentOutput(reply="x"), None, {}, {}), 0)
        self.assertEqual(count_unknown_ids(AgentOutput(reply="x", hotel_ids=[], ticket_ids=None),
                                           {"hotels": None}, {"outbound": {"items": None}}, None), 0)
        # Мусор на входе не роняет запрос
        self.assertEqual(count_unknown_ids(None, "bad", [], 5), 0)


class FlagsTests(unittest.TestCase):
    def test_as_flags_and_no_exceptions_on_garbage(self):
        self.assertEqual(as_flags([Check("V1", True, "days=3"), Check("V2", False)]), {"V1": True, "V2": False})
        self.assertEqual(as_flags(None), {})
        self.assertEqual([c.id for c in check_plan(None, expected_days=2)], ["V1", "V2", "V3", "V4", "V5"])
        self.assertEqual(len(check_agent_output(None, None, stage_in="x")), 3)
        garbage = {"days": [{"day": 1, "items": [{"title": "a", "start_time": "10:00"},
                                                 {"title": "b", "start_time": 5}]}]}
        self.assertFalse(flags(check_plan(garbage, expected_days=1))["V4"])


if __name__ == "__main__":
    unittest.main()
