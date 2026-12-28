import unittest
from datetime import date
from types import SimpleNamespace

from app.hybrid.account import materialize
from app.hybrid.calendar_route import dates
from app.hybrid.personal import InvalidPlan, assemble, parse, proposals, trip_bounds
from app.hybrid.stream import Journal
from app.hybrid.world import tickets_for


class PrimaryPlanner(unittest.TestCase):
    def test_calendar(self):
        self.assertEqual(dates(dict(start_date="2028-02-28", days=3)), ["2028-02-28", "2028-02-29", "2028-03-01"])
        self.assertEqual(dates(dict(days=2)), ["day-1", "day-2"])

    def test_one_day(self):
        t = dict(outbound=dict(mode="rail", time=600, buffer=30), **{"return": dict(mode="rail", time=1140, buffer=60)})
        self.assertEqual(trip_bounds(t, 1), [(630, 1080)])
        t["return"]["time"] = 650
        with self.assertRaises(InvalidPlan):
            trip_bounds(t, 1)

    def test_ticket_dates_over_manual(self):
        trip = SimpleNamespace(
            meta={"ticket_choice": {"outbound": dict(mode="avia", arrival_at="2028-03-02T03:00:00+05:00")}},
            start_date=date(2028, 3, 1),
        )
        t = tickets_for(trip, dict(outbound=dict(time=123, buffer=45)))
        self.assertEqual(trip_bounds(t, 4)[:2], [(1440, 1440), (225, 1440)])

    def test_variable_days_and_persistence(self):
        for n in [1, 2, 7, 60]:
            b = dict(days=n, travelers=22, children=3)
            pts = {
                str(i): dict(
                    id=str(i),
                    title="Park " + str(i),
                    uid="site" + str(i),
                    source="remanso",
                    role="walk",
                    coordinates=[48, 2],
                )
                for i in range(n)
            }
            f = parse(
                "world",
                dict(picks=["site0"], extras=[dict(role="event", day=n - 1, start=900, end=960, title="Meet")]),
                [48, 2],
                days=n,
                catalog=list(pts.values()),
            )
            f["brief"] = b
            pts[str(n)] = dict(f["required"][1], id=str(n))
            db = dict(points=pts, ix={str(i): i for i in range(n)}, matrix=[[0] * n for _ in range(n)])
            opts, rows = proposals(db, b, f)
            days = assemble(db, b, opts, rows[0][1], {}, {})
            self.assertEqual(len(days), n)
            self.assertTrue(all(any(p["role"] == "walk" for p in day["route"]) for day in days))
            trip = SimpleNamespace(items=[], meta=dict(brief=b, _route_pending=True))
            job = Journal("world", f)
            job.job_id = "example"
            materialize(trip, job, dict(days=days, decisions=[], warnings=[]))
            self.assertNotIn("_route_pending", trip.meta)
            self.assertEqual(trip.meta["brief"]["travelers"], 22)
            self.assertEqual(trip.meta["brief"]["children"], 3)
            item = next(row for row in trip.items if row.title == "Meet")
            self.assertEqual((item.day, item.data["locked_time"]), (n, "15:00"))
            self.assertTrue(
                any(row.data.get("attraction_id") == "site0" and row.data["locked_day"] for row in trip.items)
            )
