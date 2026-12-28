"""Run with python -m unittest discover -s tests -p test_map_locations.py."""
import unittest

from app.map_locations import mappable, match_location


def poi(title, lat=55.754, lon=37.62, **extra):
    return dict(title=title, lat=lat, lon=lon, **extra)


class MapLocationTests(unittest.TestCase):
    def test_catalog_id_and_exact_title(self):
        rows = [poi('Красная площадь', id='moscow_020'), poi('Арбат', lat=55.75)]
        self.assertEqual(match_location({'title':'Прогулка', 'data':{'attraction_id':'moscow_020'}}, rows, 'Москва'),
                         rows[0])
        self.assertEqual(match_location({'title':'  КРАСНАЯ «ПЛОЩАДЬ»  '}, rows, 'Москва'), rows[0])
        self.assertEqual(match_location({'title':'Посетить Арбат'}, rows, 'Москва'), rows[1])

    def test_location_name_and_alias(self):
        rows = [poi('Государственный Эрмитаж', aliases=['Эрмитаж'])]
        self.assertEqual(match_location({'title':'Экскурсия', 'location_name':'Эрмитаж'}, rows, 'Санкт-Петербург'),
                         rows[0])

    def test_no_fuzzy_city_or_note_fallback(self):
        rows = [poi('Москва'), poi('Кафе'), poi('Музей Пушкина')]
        for item in ({'title':'Москва'}, {'title':'Кафе'}, {'title':'Музей'}, {'title':'Музей Пушкина','kind':'note'}):
            self.assertIsNone(match_location(item, rows, 'Москва'))

    def test_ambiguous_name_does_not_create_wrong_pin(self):
        rows = [poi('Музей истории', lat=55.75), poi('Музей истории', lat=55.85)]
        self.assertIsNone(match_location({'title':'Музей истории'}, rows, 'Москва'))
        rows[1]['lat'] = 55.75001
        self.assertEqual(match_location({'title':'Музей истории'}, rows, 'Москва'), rows[0])

    def test_invalid_coordinates_never_used(self):
        for lat, lon in [(None, 30), (0, 0), (91, 20), (float('nan'), 40), (20, 181)]:
            self.assertFalse(mappable(poi('Место', lat, lon)))
        self.assertTrue(mappable(poi('Место', 59.94, 30.31)))

if __name__ == '__main__':
    unittest.main()
