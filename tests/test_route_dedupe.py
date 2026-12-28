"""Нормализация плана: одно место — один день (app/route_dedupe.py, V5)."""
import unittest
from datetime import time

from app.agent import AgentOutput, PlanDay, PlanItem, TripPlan, enforce_stages
from app.eval.validators import as_flags, check_plan, is_slot_title, repeatable_slot
from app.route_dedupe import dedupe_plan_days, idea_refill_candidates


def item(title, kind="place", start=None, **fields):
    return PlanItem(title=title, kind=kind, start_time=start, **fields)


def day(number, *items):
    return PlanDay(day=number, items=list(items))


def plan(*days):
    return TripPlan(title="Поездка", destination="Казань", days=list(days))


def titles(p):
    return [[i.title for i in d.items] for d in p.days]


def v5(p):
    return as_flags(check_plan(p, expected_days=None))["V5"]


class DedupeTest(unittest.TestCase):
    def test_duplicate_kept_in_first_day_only(self):
        p = plan(day(1, item("Кремль"), item("Кул-Шариф"), item("Баумана")),
                 day(2, item("  кремль "), item("Старо-Татарская слобода"), item("Набережная")))
        out = dedupe_plan_days(p)
        self.assertEqual(titles(out), [["Кремль", "Кул-Шариф", "Баумана"],
                                       ["Старо-Татарская слобода", "Набережная"]])
        self.assertFalse(v5(p))
        self.assertTrue(v5(out))

    def test_input_not_mutated(self):
        p = plan(day(1, item("A"), item("B")), day(2, item("A"), item("C"), item("D")))
        dedupe_plan_days(p)
        self.assertEqual(titles(p)[1], ["A", "C", "D"])

    def test_transport_and_stay_repeat_legally(self):
        p = plan(day(1, item("Отель Ривьера", "stay"), item("Поезд", "transport"), item("Кремль")),
                 day(2, item("Отель Ривьера", "stay"), item("Поезд", "transport"), item("Слобода")))
        out = dedupe_plan_days(p)
        self.assertEqual(titles(out), titles(p))
        self.assertTrue(v5(out))

    def test_same_attraction_id_with_different_titles(self):
        p = plan(day(1, item("Казанский кремль", attraction_id="42"), item("Баумана")),
                 day(2, item("Кремль", attraction_id="42"), item("Слобода"), item("Набережная")))
        out = dedupe_plan_days(p)
        self.assertEqual(titles(out)[1], ["Слобода", "Набережная"])

    def test_different_attraction_ids_same_title_is_still_duplicate(self):
        p = plan(day(1, item("Церковь", attraction_id="1"), item("X")),
                 day(2, item("Церковь", attraction_id="2"), item("Y"), item("Z")))
        self.assertTrue(v5(dedupe_plan_days(p)))

    def test_repeat_within_one_day_untouched(self):
        p = plan(day(1, item("Кремль", start=time(10)), item("Баумана"), item("Кремль", start=time(20))))
        self.assertEqual(titles(dedupe_plan_days(p)), titles(p))

    def test_short_day_refilled_from_unused_candidates(self):
        p = plan(day(1, item("Кремль", start=time(10), duration_minutes=120), item("Баумана")),
                 day(2, item("Кремль", start=time(10), duration_minutes=90),
                     item("Слобода", start=time(12), duration_minutes=60)))
        candidates = [{"title": "Баумана"}, {"title": "Кремль"},
                      {"title": "Дворец земледельцев", "lat": 55.8, "lon": 49.1}]
        out = dedupe_plan_days(p, candidates)
        self.assertEqual(titles(out)[1], ["Слобода", "Дворец земледельцев"])
        added = out.days[1].items[1]
        self.assertEqual(added.start_time, time(13))     # после последнего пункта дня
        self.assertEqual((added.lat, added.lon), (55.8, 49.1))
        self.assertEqual(added.location_name, "Дворец земледельцев")
        self.assertTrue(v5(out))

    def test_short_day_left_as_is_without_candidates(self):
        p = plan(day(1, item("Кремль"), item("Баумана")), day(2, item("Кремль"), item("Слобода")))
        out = dedupe_plan_days(p)
        self.assertEqual(titles(out)[1], ["Слобода"])      # ≥1 пункт, места не выдумываем

    def test_day_of_only_duplicates_never_invented(self):
        p = plan(day(1, item("Кремль"), item("Баумана")), day(2, item("Кремль")))
        out = dedupe_plan_days(p, [{"title": "Слобода"}])
        self.assertEqual(titles(out)[1], ["Слобода"])

    def test_untouched_days_not_refilled(self):
        p = plan(day(1, item("Кремль")), day(2, item("Слобода"), item("Баумана")))
        self.assertEqual(titles(dedupe_plan_days(p, [{"title": "X"}])), titles(p))

    def test_generic_meal_slots_are_not_places(self):
        p = plan(day(1, item("Обед", "activity"), item("Ужин в центре"), item("Кремль")),
                 day(2, item("Обед", "activity"), item("Ужин в центре"), item("Слобода")))
        self.assertEqual(titles(dedupe_plan_days(p)), titles(p))
        self.assertTrue(repeatable_slot(item("Свободное время", "note")))
        # Обед в конкретном заведении — это место
        self.assertFalse(repeatable_slot(item("Обед", location_name="Ресторан Тюбетей")))

    def test_slot_title_rule(self):
        for title in ("Обед", "ужин", "Завтрак в отеле", "Ужин в центре", "Обед в Суздале", "Свободное время",
                      "Свободный вечер", "Свободный перерыв", "Переезд", "Кофе-брейк", "  обед  "):
            self.assertTrue(is_slot_title(title), title)
        for title in ("Обед в ресторане Тюбетей", "Ужин в «Пельменной»", "Ужин в „Пельменной“",
                      "Обед в Пельменной", "Обед в кафе", "Обед: Тюбетей", "Ужин с видом на Волгу",
                      "Обедня в соборе", "Кремль", "Прогулка по набережной", "", None):
            self.assertFalse(is_slot_title(title), title)

    def test_repeatable_slot_kinds_and_fields(self):
        for kind in ("transport", "stay", "note"):
            self.assertTrue(repeatable_slot(item("Отель Казань", kind, location_name="Отель")), kind)
        self.assertTrue(repeatable_slot(item("Обед")))
        self.assertFalse(repeatable_slot(item("Обед", attraction_id="a1")))
        self.assertFalse(repeatable_slot(item("Кремль")))
        # pause-слот гибридного планировщика (materialize: source="pause", без заведения и координат)
        # — слот, а не место; заведение с тем же названием (есть location_name) остаётся местом.
        self.assertTrue(repeatable_slot(item("Свободный перерыв")))
        self.assertFalse(repeatable_slot(item("Свободный перерыв", location_name="Улица Перерывная 1")))
        self.assertFalse(repeatable_slot(item("Свободный перерыв", attraction_id="kazan_001")))

    def test_venue_meal_is_deduplicated(self):
        p = plan(day(1, item("Обед в «Пельменной»"), item("Кремль")),
                 day(2, item("Обед в «Пельменной»"), item("Слобода"), item("Баумана")))
        out = dedupe_plan_days(p)
        self.assertEqual(titles(out)[1], ["Слобода", "Баумана"])
        self.assertFalse(v5(p))
        self.assertTrue(v5(out))

    def test_dedupe_and_v5_share_rule(self):
        """Что нормализация оставила, V5 дублем не считает: среди не-слотов (repeatable_slot) нет повторов."""
        p = plan(day(1, item("Обед", "activity"), item("Ужин в центре"), item("Обед в Суздале"),
                        item("Свободный вечер", "note"), item("Кремль"), item("Ужин в ресторане Тюбетей")),
                 day(2, item("Обед", "activity"), item("Ужин в центре"), item("Обед в Суздале"),
                     item("Свободный вечер", "note"), item("кремль"), item("Ужин в ресторане Тюбетей"),
                     item("Обед", location_name="Кафе Х"), item("Обед", location_name="Кафе Х")),
                 day(3, item("Обед", location_name="Кафе Х"), item("Слобода")))
        out = dedupe_plan_days(p)
        self.assertTrue(v5(out))
        self.assertEqual(titles(out)[2], ["Слобода"])
        self.assertEqual(titles(out)[1][:4], titles(p)[1][:4])   # слоты не тронуты
        places = [(i.title.casefold(), d.day) for d in out.days for i in d.items if not repeatable_slot(i)]
        days_of = {}
        for title, number in places:
            days_of.setdefault(title, set()).add(number)
        self.assertTrue(all(len(v) == 1 for v in days_of.values()), days_of)

    def test_idea_candidates_order_and_rejected(self):
        ideas = [{"title": "A", "status": "proposed"}, {"title": "B", "status": "rejected"},
                 {"title": "C", "status": "liked"}]
        self.assertEqual([c["title"] for c in idea_refill_candidates(ideas)], ["C", "A"])

    def test_empty_plan(self):
        self.assertIsNone(dedupe_plan_days(None))
        p = plan()
        self.assertEqual(dedupe_plan_days(p).days, [])


class IntegrationTest(unittest.TestCase):
    """Встраивание: выход агента (enforce_stages), apply_plan, шаблонная сборка."""

    def duplicated(self):
        return plan(day(1, item("Кремль"), item("Баумана")),
                    day(2, item("Кремль"), item("Слобода"), item("Набережная")))

    def test_agent_output_plan_is_deduplicated(self):
        out = AgentOutput(reply="Готово", stage="planned", trip=self.duplicated())
        result = enforce_stages(out, None, "ideas", "Собери маршрут сейчас")
        self.assertIsNotNone(result.trip)
        self.assertTrue(v5(result.trip))

    def test_agent_output_short_day_refilled_from_liked_ideas(self):
        p = plan(day(1, item("Кремль"), item("Баумана")), day(2, item("Кремль"), item("Слобода")))
        out = AgentOutput(reply="Готово", stage="planned", trip=p, ideas=[
            {"id": "i1", "title": "Баумана", "status": "liked"},
            {"id": "i2", "title": "Чак-чак музей", "status": "liked"},
            {"id": "i3", "title": "Отвергнутое", "status": "rejected"}])
        result = enforce_stages(out, None, "ideas", "Собери маршрут сейчас")
        self.assertEqual(titles(result.trip)[1], ["Слобода", "Чак-чак музей"])

    def test_apply_plan_stores_no_duplicates(self):
        import asyncio

        from app.agent import apply_plan
        from app.models import Trip, TripItem, User

        class Session:
            def __init__(self):
                self.added = []
            def add(self, obj):
                self.added.append(obj)
            async def flush(self):
                pass

        session = Session()
        trip = asyncio.run(apply_plan(session, User(id=1), None, self.duplicated()))
        rows = [x for x in session.added if isinstance(x, TripItem)]
        self.assertIsInstance(session.added[0], Trip)
        self.assertEqual(sorted((r.day, r.title) for r in rows),
                         [(1, "Баумана"), (1, "Кремль"), (2, "Набережная"), (2, "Слобода")])
        self.assertTrue(v5({"days": [{"day": d, "items": [{"title": r.title, "kind": r.kind}
                                                          for r in rows if r.day == d]} for d in (1, 2)]}))
        self.assertIs(trip, session.added[0])

    def test_template_assembly_deduplicated(self):
        import asyncio
        from unittest import mock

        from app import route_templates
        rows = [{"id": f"osm_{n}", "title": t, "lat": 55.75 + n * 0.03, "lon": 37.6, "category": "sight"}
                for n, t in enumerate(["Собор", "Парк", "Собор", "Музей", "Сквер", "Мост"])]
        # Источник: два OSM-объекта с одним названием попадают в разные дни
        from app.route_template_data import assemble_data
        self.assertFalse(v5(assemble_data(rows, 3, (), "Город")))
        with mock.patch.object(route_templates, "load_template", mock.AsyncMock(return_value=None)), \
             mock.patch.object(route_templates, "load_osm_places", mock.AsyncMock(return_value=rows)), \
             mock.patch.object(route_templates, "plan_reply", mock.Mock(return_value="ok")):
            result = asyncio.run(route_templates.initial_template(
                None, {"destination": "Город", "days": 3}, "маршрут на 3 дня"))
        self.assertTrue(v5(result.output.trip))


if __name__ == "__main__":
    unittest.main()
