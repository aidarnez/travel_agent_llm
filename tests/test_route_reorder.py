import unittest
from datetime import time
from types import SimpleNamespace

from app.route_reorder import ReorderError, reorder_day


def row(i, slot, hour, duration=60, kind="place"):
    return SimpleNamespace(id=i, position=slot, start_time=time(hour), kind=kind,
                           data={"duration_min": duration, "locked": True, "estimated_travel_min": 20})


class ReorderTests(unittest.TestCase):
    def test_move_multiple_places_and_preserve_ids(self):
        rows = [row(1,0,10), row(2,1,11,120), row(3,2,13)]
        reorder_day(rows,[3,1,2],[1,2,3])
        self.assertEqual([x.id for x in sorted(rows,key=lambda x:x.position)],[3,1,2])
        self.assertEqual(rows[1].start_time,time(13))
        self.assertTrue(rows[1].data["locked"])
        self.assertNotIn("estimated_travel_min",rows[1].data)

    def test_duration_reflow(self):
        rows = [row(1,0,10), row(2,1,11,120), row(3,2,13)]
        reorder_day(rows,[2,1,3],[1,2,3])
        self.assertEqual(rows[0].start_time,time(12))
        self.assertEqual(rows[2].start_time,time(13))

    def test_reject_stale_duplicate_and_foreign(self):
        for order, original in [([1,1],[1,2]),([1,3],[1,2]),([2,1],[2,1])]:
            rows = [row(1,0,10),row(2,1,11)]
            with self.assertRaises(ReorderError):
                reorder_day(rows,order,original)
            self.assertEqual([x.position for x in rows],[0,1])

    def test_fixed_transport_stays(self):
        rows = [row(1,0,10),row(4,1,12,30,"transport"),row(2,2,13)]
        reorder_day(rows,[2,1],[1,2])
        self.assertEqual(rows[1].start_time,time(12))
        self.assertEqual(rows[1].position,1)

    def test_conflict_does_not_mutate(self):
        rows = [row(1,0,10),row(4,1,12,30,"transport"),row(2,2,13,180)]
        with self.assertRaises(ReorderError):
            reorder_day(rows,[2,1],[1,2])
        self.assertEqual([x.position for x in rows],[0,1,2])
        self.assertEqual(rows[2].start_time,time(13))

if __name__ == "__main__":
    unittest.main()
