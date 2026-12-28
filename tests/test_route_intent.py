import unittest

from app.route_intent import simple_request
from app.route_template_data import assemble_data


class IntentTests(unittest.TestCase):
    cities=["Москва","Казань","Санкт-Петербург","Тверь"]

    def test_simple_text(self):
        for text,city,days in [
            ("Москва, поездка на 3 дня","Москва",3),
            ("Москва, 3 дня.","Москва",3),
            ("Хочу в Москву на 5 дней","Москва",5),
            ("Хочу в Казань на выходные","Казань",2),
            ("Составь маршрут по Москве на 7 дней","Москва",7),
            ("Санкт-Петербург, 1 день","Санкт-Петербург",1)]:
            self.assertEqual(simple_request(text,self.cities),{"destination":city,"days":days})

    def test_ambiguous_and_constraints(self):
        for text in ["Москва, 3 дня без музеев","Москва и Казань на 4 дня","Москва","Москва, 61 день","Пермь, 3 дня"]:
            self.assertIsNone(simple_request(text,self.cities))

    def test_interests_and_pace(self):
        rows=[dict(id=str(i),title=str(i),category="Музей" if i==8 else "Храм",lat=55.7+i/1000,lon=37.6)
              for i in range(9)]
        plan=assemble_data(rows,1,city="Тверь",interests=["музеи"],pace="relaxed")
        self.assertEqual(plan["days"][0]["items"][0]["attraction_id"],"8")
        self.assertLessEqual(len(plan["days"][0]["items"]),3)

    def test_origin_and_duration_before_destination(self):
        expected={"destination":"Казань","days":2,"origin":"Москва"}
        for message in [
            "Привет, хочу съездить на выходные в Казань из Москвы, составь маршрут",
            "Хочу в Казань из Москвы на выходные",
            "Хочу из Москвы в Казань на выходные",
            "Хочу в Казань на выходные из Москвы",
        ]:
            self.assertEqual(simple_request(message,self.cities),expected)
        self.assertIsNone(simple_request("Хочу в Казань и Тверь на выходные из Москвы",self.cities))
        self.assertIsNone(simple_request("Хочу в Казань на выходные из Москвы, без музеев",self.cities))
