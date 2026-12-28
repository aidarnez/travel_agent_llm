import unittest

from pydantic import ValidationError

from app.multicity_geo import local_city_country
from app.schemas import TripAppearanceUpdate
from app.trip_appearance import automatic_icon_for_stops, stop_country_codes


class TripAppearanceTests(unittest.TestCase):
    def test_existing_city_names_and_saved_country_hints(self):
        self.assertEqual(local_city_country("Рим"), "IT")
        self.assertEqual(local_city_country("Rome"), "IT")
        self.assertEqual(local_city_country("Флоренция"), "IT")
        self.assertEqual(local_city_country("Париж"), "FR")
        self.assertEqual(local_city_country("Бали, Индонезия"), "ID")
        self.assertEqual(local_city_country("Los Angeles", "США"), "US")
        self.assertIsNone(local_city_country("Бали"))
        self.assertIsNone(local_city_country(""))

    def test_automatic_icon_considers_every_destination(self):
        italy = {"country_code": "it"}
        france = {"country_code": "FR"}
        self.assertEqual(automatic_icon_for_stops([italy, italy]), "IT")
        self.assertEqual(automatic_icon_for_stops([italy, france, {}]), "globe")
        self.assertEqual(automatic_icon_for_stops([italy, {}]), "planning")
        self.assertEqual(automatic_icon_for_stops([]), "planning")
        self.assertEqual(stop_country_codes([italy, france, italy, {}]), ["FR", "IT"])

    def test_tags_are_trimmed_and_deduplicated(self):
        update = TripAppearanceUpdate(tags=["  Море ", "море", "С друзьями"])
        self.assertEqual(update.model_dump(exclude_unset=True), {"tags": ["Море", "С друзьями"]})
        self.assertEqual(TripAppearanceUpdate(tags=[]).model_dump(exclude_unset=True), {"tags": []})
        for tags in (None, ["   "], ["x" * 41], [str(i) for i in range(21)]):
            with self.subTest(tags=tags), self.assertRaises(ValidationError):
                TripAppearanceUpdate(tags=tags)

    def test_rename_and_emoji_validation_support_independent_changes(self):
        self.assertEqual(TripAppearanceUpdate(display_title="  Италия  ").model_dump(exclude_unset=True),
                         {"display_title": "Италия"})
        self.assertEqual(TripAppearanceUpdate(icon="🧑‍🚀").model_dump(exclude_unset=True), {"icon": "🧑‍🚀"})
        self.assertEqual(TripAppearanceUpdate(icon=None).model_dump(exclude_unset=True), {"icon": None})
        for body in ({"display_title": "  "}, {"display_title": "a\x00b"}, {"icon": "abc"},
                     {"icon": "🚆🏖️"}, {"deleted_at": None}):
            with self.subTest(body=body), self.assertRaises(ValidationError):
                TripAppearanceUpdate(**body)
