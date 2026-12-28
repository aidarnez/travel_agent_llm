import unittest

from app.route_template_data import (
    DAY_END,
    DAY_START,
    assemble_data,
    attraction_id,
    eligible,
    travel_estimate,
    visit_minutes,
)


def rows():
    return [dict(id=attraction_id(n),title=str(n),description=None,lat=55.7+n/1000,lon=37.6,url=None)
            for n in range(1,49)]


class TemplateTests(unittest.TestCase):
    def test_eligibility(self):
        for days, word in [(1,"день"),(2,"дня"),(3,"дня"),(4,"дня"),(5,"дней"),(21,"день"),(60,"дней")]:
            self.assertTrue(eligible({"destination":"Москва","days":days},f"Москва, {days} {word}."))
        self.assertFalse(eligible({"destination":"Москва","days":3},"Москва, 3 дня. Не хочу музеи"))
        self.assertTrue(eligible({"destination":"Казань","days":3},"Казань, 3 дня."))
        self.assertFalse(eligible({"destination":"Москва","days":61},"Москва, 61 день."))

    def test_classic(self):
        result = assemble_data(rows())
        self.assertEqual(len(result["days"]),3)
        self.assertEqual(result["days"][0]["items"][0]["attraction_id"],"moscow_002")

    def test_all_days_no_duplicates(self):
        for days in range(1,61):
            plan = assemble_data(rows(),days)
            self.assertEqual(len(plan["days"]),days)
            ids = [i["attraction_id"] for d in plan["days"] for i in d["items"] if i.get("attraction_id")]
            self.assertEqual(len(ids),len(set(ids)))
            self.assertTrue(all(d["items"] for d in plan["days"]))

    def test_favorites_priority(self):
        favs=[{"city":"Москва","place_key":"catalog:moscow_041","title":"41"},
              {"city":"Москва","place_key":"osm:external","title":"Моё место","data":{"lat":55.8,"lon":37.6}},
              {"city":"Казань","place_key":"catalog:moscow_048","title":"48"},
              {"city":"Москва","place_key":"catalog:moscow_041","title":"41"}]
        plan=assemble_data(rows(),1,favs)
        items=plan["days"][0]["items"]
        self.assertIn("moscow_041",[i["attraction_id"] for i in items])
        self.assertIn("Моё место",[i["title"] for i in items])
        self.assertNotIn("moscow_048",[i["attraction_id"] for i in items])
        self.assertEqual(sum(i["attraction_id"]=="moscow_041" for i in items),1)

    def test_empty(self):
        self.assertIsNone(assemble_data([],3))

    def test_other_city(self):
        local = [{"id": f"kazan_{n:03d}", "title": f"Место {n}", "lat":55.7+n/1000,"lon":49.1,
                  "description":None,"url":None} for n in range(1,25)]
        favs = [{"city":"Казань","place_key":"catalog:kazan_024","title":"Место 24"},
                {"city":"Москва","place_key":"catalog:moscow_001","title":"Кремль"}]
        for days in (1,2,3,7,60):
            plan=assemble_data(local,days,favs,city="Казань")
            self.assertEqual(plan["destination"],"Казань")
            self.assertEqual(len(plan["days"]),days)
            ids=[i["attraction_id"] for d in plan["days"] for i in d["items"] if i.get("attraction_id")]
            self.assertIn("kazan_024",ids)
            self.assertEqual(len(set(ids)),len(ids))
            self.assertTrue(all(k.startswith("kazan_") for k in ids))

    def test_time_budget_and_transfers(self):
        local = rows()
        for n,row in enumerate(local):
            row["category"] = "Музей" if n % 2 else "Парк и сад"
            row["lon"] += (n % 4) * .05
        for days in (1,3,7,60):
            plan = assemble_data(local,days)
            for day in plan["days"]:
                last_end=DAY_START
                for item in day["items"]:
                    if not item.get("start_time"):
                        continue
                    h,m=map(int,item["start_time"].split(":"))
                    start=h*60+m
                    end=start+item["duration_minutes"]
                    self.assertGreaterEqual(start,last_end+item["estimated_travel_min"])
                    self.assertLessEqual(end,DAY_END)
                    self.assertNotIn(item["title"].casefold(), {"обед", "перерыв на обед"})
                    last_end=end

    def test_category_and_distance(self):
        self.assertGreater(visit_minutes({"category":"Музей"}),visit_minutes({"category":"Храм"}))
        a={"lat":55.75,"lon":37.62}
        self.assertGreater(travel_estimate(a,{"lat":55.85,"lon":37.62})[0],travel_estimate(a,{"lat":55.751,"lon":37.62})[0])

    def test_moscow_geographic_day_clusters(self):
        # Representative coordinates from the Moscow catalog. Core central places
        # must share a day instead of consuming multiple days of a short visit.
        points=[
            (1,55.75167,37.61778,"Архитектура"),
            (2,55.754167,37.62,"Улица и площадь"),
            (3,55.752667,37.623222,"Храм"),
            (4,55.76028,37.61861,"Театр и культура"),
            (6,55.825833,37.638056,"Театр и культура"),
            (7,55.747286,37.605086,"Музей"),
            (8,55.7513,37.629,"Парк и сад"),
            (9,55.74917,37.59056,"Улица и площадь"),
            (14,55.81972,37.61167,"Смотровая площадка"),
            (18,55.75528,37.617722,"Музей"),
            (19,55.822694,37.639622,"Музей"),
            (20,55.752345,37.613701,"Парк и сад"),
            (21,55.7547,37.6216,"Архитектура"),
            (39,55.7563,37.618597,"Музей"),
        ]
        local=[dict(id=attraction_id(n),title=str(n),lat=lat,lon=lon,category=cat) for n,lat,lon,cat in points]
        plan=assemble_data(local,3)
        groups=[{i.get("attraction_id") for i in d["items"]} for d in plan["days"]]
        self.assertTrue({attraction_id(2),attraction_id(21),attraction_id(39)} <= groups[0])
        self.assertIn(attraction_id(9),groups[1])
        self.assertIn(attraction_id(6),groups[2])
