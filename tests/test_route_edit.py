import unittest
from copy import deepcopy

from app.route_edit_data import EditError, apply_edits


def row(i,title,lat=55.75,lon=37.61,minutes=60,kind="place"):
    return dict(id=i,title=title,kind=kind,lat=lat,lon=lon,start_time="09:30",
                data={"duration_min":minutes,"custom":"keep"},description="desc",url=None,location_name=title)

def candidate(i,title,lat=55.75,lon=37.61):
    return dict(id=i,title=title,lat=lat,lon=lon,category="Музей")

class EditTests(unittest.TestCase):
    def setUp(self):
        self.days={1:[row(1,"ГУМ"),row(2,"Красная площадь",lon=37.62)],2:[row(3,"Арбат",lon=37.59)]}

    def test_remove_preserves_other_day(self):
        new,touched,summary=apply_edits(self.days,[{"action":"remove","item_id":1}])
        self.assertEqual(new[2],self.days[2])
        self.assertEqual(new[1][0]["id"],2)
        self.assertEqual(new[1][0]["data"]["custom"],"keep")
        self.assertEqual(touched,{1})
        self.assertEqual(len(self.days[1]),2)

    def test_replacement_preserves_slot_and_protects_pinned_visits(self):
        ops = [dict(action="replace", item_id=1, name="Музей")]
        places = [candidate("museum", "Музей")]
        data = self.days[1][0]["data"]
        data.update(locked_time="10:30", attraction_id="old")
        result, touched, _ = apply_edits(self.days, ops, places, server_schedule=True)
        self.assertEqual(touched, {1})
        self.assertEqual(result[1][0]["data"]["attraction_id"], "museum")
        self.assertEqual(result[1][0]["data"]["locked_time"], "10:30")
        self.assertEqual(result[1][1], self.days[1][1])
        data.update(locked_day=True)
        for action in ("replace", "move", "remove"):
            with self.assertRaises(EditError):
                apply_edits(self.days, [dict(ops[0], action=action, day=2)], places, server_schedule=True)

    def test_first_edit_preserves_generated_day_and_manual_departure(self):
        from datetime import time
        from types import SimpleNamespace

        from app.scheduling import service
        visits = [SimpleNamespace(**dict(row(i, "Музей"), day=i, position=0, start_time=time(12, 5)))
                  for i in (1, 2)]
        visits[0].data.update(hybrid_role="museum", hybrid_leg=dict(mode="walk", minutes=7, km=.5))
        trip = SimpleNamespace(
            start_date=None, end_date=None, destination="Москва", items=visits,
            meta=dict(brief=dict(days=2), hybrid=dict(timezone="Europe/Moscow",
                      tickets={"return": dict(mode="rail", time=900, buffer=45)})))
        source, warnings = service.input_for(trip)
        self.assertEqual(source.manual_bounds[1], (0, 855))
        result = service.build_schedule(source, mode="reschedule")
        service.apply_result(trip, source, result, warnings, only_day={2})
        first, last = trip.meta["schedule"]["days"]
        self.assertEqual([(e["kind"], e["start"]) for e in first["events"]],
                         [("transfer", 718), ("place", 725)])
        self.assertEqual(visits[0].start_time, time(12, 5))
        self.assertTrue(all(e["end"] <= 855 for e in last["events"]))

    def test_move(self):
        new,touched,_=apply_edits(self.days,[{"action":"move","item_id":2,"day":2,"before_id":3}])
        self.assertEqual([r["id"] for r in new[2]],[2,3])
        self.assertEqual(touched,{1,2})
        self.assertGreater(new[2][1]["data"]["estimated_travel_min"],0)

    def test_add_duration_and_resize(self):
        new,_,_=apply_edits(self.days,[{"action":"add","name":"Музей","day":2},{"action":"duration","item_id":3,"minutes":90}],
                            [candidate("museum","Музей")])
        self.assertEqual(new[2][1]["data"]["attraction_id"],"museum")
        self.assertEqual(new[2][0]["data"]["duration_min"],90)
        grown,_,_=apply_edits(self.days,[{"action":"resize","days":3}],[candidate("museum","Музей")])
        self.assertEqual(grown[1],self.days[1])
        self.assertEqual(grown[3][0]["title"],"Музей")
        shrunk,_,_=apply_edits(self.days,[{"action":"resize","days":1}])
        self.assertEqual(shrunk,{1:self.days[1]})

    def test_atomic_invalid_and_duplicate(self):
        old=deepcopy(self.days)
        for ops,candidates in [
            ([{"action":"remove","item_id":1},{"action":"remove","item_id":999}],[]),
            ([{"action":"add","name":"ГУМ"}],[candidate("gum","ГУМ")]),
            ([{"action":"duration","item_id":2,"minutes":540}],[]),
            ([{"action":"add","name":"Музей"}],[candidate("a","Музей"),candidate("b","Музей")]),
        ]:
            with self.assertRaises(EditError):
                apply_edits(self.days,ops,candidates)
            self.assertEqual(self.days,old)

    def test_transport_protected(self):
        self.days[1].append(row(4,"Поезд",kind="transport"))
        with self.assertRaises(EditError):
            apply_edits(self.days,[{"action":"remove","item_id":1}])
        with self.assertRaises(EditError):
            apply_edits(self.days,[{"action":"remove","item_id":4}])

    def test_empty_day_add(self):
        self.days[2]=[dict(row(3,"Свободное время",kind="note"),
                           description="День для отдыха или дополнительных мест по твоему выбору.")]
        new,_,_=apply_edits(self.days,[{"action":"add","name":"Музей","day":2}],[candidate("museum","Музей")])
        self.assertEqual([x["title"] for x in new[2]],["Музей"])

    def test_locked_stop_cannot_be_removed_or_moved(self):
        self.days[1][0]["data"]["locked"] = True
        for action in ("remove", "move", "duration"):
            with self.assertRaises(EditError):
                apply_edits(self.days, [{"action":action,"item_id":1,"day":2,"minutes":90}])

    def test_resize_protects_manual_stop(self):
        self.days[2][0]["data"]["manual"] = True
        with self.assertRaises(EditError):
            apply_edits(self.days, [{"action":"resize","days":1}])

    def test_locked_time_not_changed(self):
        self.days[1][1]["data"]["locked"] = True
        self.days[1][1]["start_time"] = "11:30"
        updated, _, _ = apply_edits(self.days, [{"action":"remove","item_id":1}])
        self.assertEqual(updated[1][0]["start_time"][:5], "11:30")

if __name__=="__main__":
    unittest.main()
