"""No provider calls or downloaded data required."""

import unittest

from fastapi import HTTPException

from app.hybrid import api, personal
from app.hybrid.stream import Journal
from app.hybrid.tickets import options

B = dict(
    days=3,
    pace="moderate",
    travelers=2,
    children=0,
    start_date="2027-01-02",
    end_date="2027-01-04",
    calendar=["2027-01-02 суббота", "2027-01-03 воскресенье", "2027-01-04 понедельник"],
)
class HybridTest(unittest.TestCase):
    def test_timing(self):
        form = personal.parse(
            "M",
            {
                "tickets": {
                    "outbound": dict(time=705, buffer=45, mode="rail"),
                    "return": dict(time=1065, buffer=45, mode="rail"),
                }
            },
            [55.75, 37.62],
        )
        points = {
            str(i): dict(
                id=str(i),
                title=str(i),
                role="walk",
                coordinates=[55.75, 37.62],
                uid=str(i),
                source="remanso",
            )
            for i in range(8)
        }
        db = dict(
            points=points,
            ix={str(i): i for i in range(8)},
            matrix=[[200] * 8 for _ in range(8)],
        )
        opts, rows = personal.proposals(db, B, form)
        for _, seq in rows:
            days = personal.assemble(db, B, opts, seq, {}, {})
            for j, d in enumerate(days):
                lo, hi = form["bounds"][j]
                self.assertTrue(
                    all(lo <= p["start"] < p["end"] <= hi for p in d["route"])
                )
                self.assertEqual(
                    [p["role"] for p in d["route"] if p["source"] == "pause"],
                    [["meal"], ["breakfast", "meal", "dinner"], ["breakfast", "meal"]][j],
                )

    def test_late_arrival(self):
        t = {"outbound": dict(time=1430, buffer=90, mode="avia")}
        self.assertEqual(personal.trip_bounds(t), [(1440, 1440), (80, 1440), (0, 1440)])
        with self.assertRaises(personal.InvalidPlan):
            personal.parse(
                "M",
                dict(
                    tickets=t,
                    extras=[
                        dict(title="Event", role="event", day=0, start=700, end=780)
                    ],
                ),
                [55, 37],
            )

    def test_offers(self):
        item = dict(
            mode="avia",
            arrival_at="2027-01-02T07:15:00+04:00",
            departure_at="2027-01-01T23:10:00+03:00",
        )
        section = dict(result=dict(items=[item]))
        offers = options({"outbound": section, "return": section})
        self.assertEqual(offers["outbound"][0]["time"], "07:15")
        self.assertFalse(offers["return"])

    def test_privacy(self):
        j = Journal("M", {"required": [dict(uid="own-1", title="Meeting")]})
        self.assertEqual(j.set_pin("own-1", False), "required")
        api.jobs[1, "draft"] = j
        self.addCleanup(api.jobs.pop, (1, "draft"))
        with self.assertRaises(HTTPException):
            api.owned(2, "draft")
        self.assertIs(api.owned(1, "draft"), j)

    def test_stream(self):
        j = Journal("M")
        j.publish("search")
        j.publish("failed", reason="test")
        self.assertEqual(len(list(j.read(1))), 1)
