"""End-to-end planner contract with deterministic external providers."""

import json
import threading
from datetime import date
from itertools import pairwise
from types import SimpleNamespace

import pytest

from app.hybrid import guide, personal, planner, world
from app.hybrid.account import materialize
from app.hybrid.connections import booking_windows, publish_schedule
from app.hybrid.stream import Journal


def fixture(days=3):
    points = {
        str(n): dict(
            id=str(n),
            title=f"Парк {n}",
            uid=f"site{n}",
            role="walk",
            coordinates=[55.75, 37.62 + n * 0.001],
            source="remanso",
        )
        for n in range(15)
    }
    brief = dict(
        destination="Москва",
        days=days,
        travelers=2,
        children=0,
        calendar=[f"day-{i + 1}" for i in range(days)],
    )
    form = personal.parse(
        "world", dict(picks=["site0"]), [55.75, 37.62], days=days, catalog=points.values()
    )
    form.update(brief=brief, notices=[], catalog=list(points.values()))
    db = dict(
        points=points,
        ix={i: int(i) for i in points},
        matrix=[[100 * abs(i - j) for j in range(15)] for i in range(15)],
    )
    return db, form


def generate(monkeypatch, db, form, answer):
    job = Journal("world", form)
    job.job_id = "test"

    def geo(*args, get_profile, **kwargs):
        get_profile()
        return db

    def request(self, stage, task, payload, web, cap, **kwargs):
        data = answer(stage.split("-", 1)[1], payload)
        return dict(
            seconds=0.1,
            id=stage,
            model="fake",
            usage=dict(cost_rub=0.1),
            finish="stop",
            citations=[],
            content=json.dumps(data),
        )

    monkeypatch.setattr(planner, "geography", geo)
    monkeypatch.setattr(planner.Client, "request", request)
    stats = planner.run("world", "test", job.publish, job)
    assert stats["status"] == "done", stats.get("reason")
    assert job.events[-1]["stage"] == "done"
    return stats, job


def test_parallel_days_follow_shared_concept_and_save(monkeypatch):
    db, form = fixture()
    barrier = threading.Barrier(3, timeout=3)
    calls = []

    def answer(stage, data):
        calls.append(stage)
        if stage == "concept":
            assert data["brief"]["destination"] == "Москва"
            return {
                "title": "Парки",
                "days": [
                    {
                        "day": j,
                        "theme": "Вдоль реки" if j == 1 else f"Сад {j}",
                        "anchors": [str(j)],
                    }
                    for j in (1, 2, 3)
                ],
            }
        if stage.startswith("days_"):
            assert len(data["concept"]["days"]) == 3
            (j,) = data["requested"]
            barrier.wait()
            return {
                "days": [
                    {
                        "day": j,
                        "tips": {str(j): "Рассмотрите фасад."},
                        "visits": [
                            [str(j), 55, "any"],
                            ["9", 20, "any"],
                            ["fiction", 10, "any"],
                        ],
                    }
                ]
            }
        return {"issues": []}

    stats, job = generate(monkeypatch, db, form, answer)
    assert calls[0] == "concept" and "copy" not in calls and "profile" not in calls
    assert stats["guided_candidates"] == 4
    for j, day in enumerate(stats["days"], 1):
        stop = next(p for p in day["route"] if p["id"] == str(j))
        assert stop["end"] - stop["start"] == 55
    ids = [p["uid"] for day in stats["days"] for p in day["route"]]
    assert len(ids) == len(set(ids)) and "site0" in ids and "site9" in ids
    trip = SimpleNamespace(items=[], meta=dict(brief=form["brief"]))
    materialize(trip, job, dict(stats, warnings=[]))
    assert trip.meta["day_titles"]["1"] == "Вдоль реки"
    assert trip.meta["hybrid"]["concept"] == "Парки"
    assert (
        next(p for p in trip.items if p.title == "Парк 1").description == "Рассмотрите фасад."
    )


def test_one_failed_day_does_not_discard_other_days(monkeypatch):
    db, form = fixture()

    def answer(stage, data):
        if stage in ("days_2", "web", "review", "copy"):
            raise TimeoutError()
        if stage.startswith("days_"):
            (j,) = data["requested"]
            return {"days": [{"day": j, "visits": [[str(j), 77, "any"]]}]}
        return {}

    stats, _ = generate(monkeypatch, db, form, answer)
    assert "days_2" in stats["unavailable"] and form["notices"]
    assert len(stats["days"]) == 3
    for j in (1, 3):
        assert any(
            p["id"] == str(j) and p["end"] - p["start"] == 77
            for p in stats["days"][j - 1]["route"]
        )


def test_one_repair_for_unreachable_center(monkeypatch):
    db, form = fixture(1)
    for j in range(15):
        if j != 1:
            db["matrix"][j][1] = db["matrix"][1][j] = 4500
    form["brief"]["notes"] = "Только пешком"
    calls = []

    def answer(stage, data):
        calls.append(stage)
        if stage == "concept":
            return {"days": [{"day": 1, "anchors": ["1"], "theme": "Вдоль реки"}]}
        if stage == "repair":
            assert data["missing"] == {1: ["1"]}
            return {"days": [{"day": 1, "visits": [["12", 50, "any"]]}]}
        return {"issues": []}

    stats, _ = generate(monkeypatch, db, form, answer)
    assert calls.count("repair") == 1
    assert "12" in {p["id"] for p in stats["days"][0]["route"]}


def test_constraints_on_model_input_and_output():
    db, _ = fixture()
    points = db["points"]
    points["15"] = dict(
        source="personal",
        title="Секрет",
        address="Адрес",
        role="event",
        coordinates=[10, 11],
        fixed=900,
        duration=90,
        day=0,
    )
    catalog = guide.catalog(points)
    assert "Секрет" not in str(catalog) and "Адрес" not in str(catalog)
    plan = guide.concept({"days": [{"day": 2, "anchors": ["2", "fiction"]}]}, 3, catalog)
    data = {
        "days": [
            {"day": 1, "visits": [["2", 200], ["1", 300], ["15", 90]]},
            {"day": 3, "visits": [["3", 5]]},
        ]
    }
    picks = guide.choices([([1], data)], plan, points)
    assert set(picks) == {"1", "2"} and picks["2"]["day"] == 1
    assert picks["1"]["duration"] == 100
    assert len(guide.batches(list(range(60)))) <= guide.MAX_BATCHES


def test_hotel_transfers_and_fixed_events_survive_persistence():
    db, form = fixture(2)
    b = form["brief"]
    b.update(
        start_date="2027-01-02", timezone="Europe/Moscow", calendar=["2027-01-02", "2027-01-03"]
    )
    trip = SimpleNamespace(
        items=[],
        destination="Москва",
        start_date=date(2027, 1, 2),
        end_date=date(2027, 1, 3),
        meta=dict(
            brief=b,
            hotel_choice=dict(
                name="Отель",
                lat=55.75,
                lon=37.61,
                check_in_time="14:00",
                check_out_time="12:00",
            ),
            ticket_choice={
                "outbound": dict(mode="rail", arrival_at="2027-01-02T10:00:00+03:00"),
                "return": dict(mode="rail", departure_at="2027-01-03T19:00:00+03:00"),
            },
        ),
    )
    form["tickets"] = world.tickets_for(trip, {})
    form["bounds"] = personal.trip_bounds(form["tickets"], 2)
    event = dict(
        id="15",
        uid="mine",
        role="event",
        source="personal",
        coordinates=None,
        day=0,
        title="Встреча",
        fixed=840,
        duration=60,
    )
    db["points"]["15"] = event
    form["required"].append(event)
    booking_windows(trip, form)
    opts, rows = personal.proposals(db, b, form)
    days = personal.assemble(db, b, opts, rows[0][1], {}, {})
    job = Journal("world", form)
    job.job_id = "hotel"
    materialize(trip, job, dict(days=days, decisions=[], warnings=[]))
    for n, row in enumerate(trip.items, 1):
        row.id = n
    publish_schedule(trip, form, days)
    first, last = [d["events"] for d in trip.meta["schedule"]["days"]]
    assert next(e for e in first if e["title"] == "Встреча")["start"] == 840
    assert next(e for e in first if e["kind"] == "check_in")["start"] >= 900
    assert {"check_out", "transfer", "departure"} <= {e["kind"] for e in last}
    for events in [first, last]:
        assert all(a["end"] <= z["start"] for a, z in pairwise(events))


@pytest.mark.parametrize("hits, expected", [([1], 1), ([1, 2], 0), ([], 0)])
def test_lookup_only_promotes_unique_nearby_exact_matches(hits, expected):
    net = SimpleNamespace(
        get=lambda *a, **kw: net,
        raise_for_status=lambda: net,
        json=lambda: dict(
            features=[
                dict(
                    properties=dict(name="Сад", osm_type="N", osm_id=i, osm_value="park"),
                    geometry=dict(coordinates=[37.62, 55.75]),
                )
                for i in hits
            ]
        ),
    )
    assert len(list(world.named_places(net, [55.75, 37.62], ["Сад"], []))) == expected


def test_quiet_day_does_not_get_padded_with_arbitrary_places(monkeypatch):
    db, form = fixture(1)
    form["brief"]["pace"] = "relaxed"

    def answer(stage, data):
        if stage == "concept":
            return {"days": [{"day": 1, "theme": "Один сад", "anchors": ["0"]}]}
        if stage == "days_1":
            return {"days": [{"day": 1, "visits": [["0", 40, "any"]], "alternatives": ["2"]}]}
        return {"issues": []}

    stats, _ = generate(monkeypatch, db, form, answer)
    assert [p["id"] for p in stats["days"][0]["route"] if p["source"] != "pause"] == ["0"]


def test_primary_beats_another_days_backup():
    db, _ = fixture(2)
    picks = guide.choices(
        [
            ([1], {"days": [{"day": 1, "alternatives": ["2"]}]}),
            ([2], {"days": [{"day": 2, "visits": [["2", 60, "evening"]]}]}),
        ],
        {"days": {}},
        db["points"],
    )
    assert picks["2"]["day"] == 1 and picks["2"]["slot"] == "evening"


def test_known_closures_and_duration_are_enforced():
    points = {
        "0": dict(
            role="museum",
            id="0",
            uid="site0",
            title="Музей",
            source="remanso",
            coordinates=[55, 37],
            duration=120,
            venue=dict(windows={"day-1": [], "day-2": [(600, 690)]}),
        )
    }
    assert guide.unavailable(points, ["day-1", "day-2"]) == {"0": [1]}
    assert personal.visit(points["0"], "day-2", 600, {}) is None
    assert personal.visit(dict(points["0"], duration=90), "day-2", 600, {}) == (600, 690)


def test_replan_after_verified_closure_keeps_required_museum(monkeypatch):
    from app.hybrid.museum_hours import RULES, Hours

    db, form = fixture(2)
    form["brief"].update(start_date="2027-01-05")
    db["points"]["0"].update(role="museum", rule="test")
    monkeypatch.setitem(RULES, "test", Hours("test", "https://example.com"))
    monkeypatch.setattr(planner, "web_blocks", lambda *args: {("test", "2027-01-05"): "source"})

    def answer(stage, data):
        if stage == "concept":
            return {"days": [{"day": 1, "theme": "Музей", "anchors": ["0"]}]}
        if stage == "review":
            return {"issues": [{"id": "0", "action": "replace", "why": "Иная тема"}]}
        return {}

    stats, _ = generate(monkeypatch, db, form, answer)
    assert not any(p["id"] == "0" for p in stats["days"][0]["route"])
    assert any(p["id"] == "0" for p in stats["days"][1]["route"])
    assert stats["pins"] == ["site0"]


def test_explicit_constraints_survive_bad_guide_and_meals(monkeypatch):
    db, form = fixture(2)
    form["brief"]["notes"] = "Музеи только утром. Не больше одного музея в день."
    form["bounds"] = [(740, 1200), (540, 1200)]
    for n in ("0", "1"):
        db["points"][n].update(role="museum", unverified=True)

    def answer(stage, data):
        if stage.startswith("days_"):
            assert 1 in data["unavailable"]["0"]
            return {
                "days": [
                    {"day": 1, "visits": [["0", 60, "afternoon"], ["2", 30, "any"]]},
                    {
                        "day": 2,
                        "visits": [["1", 70, "morning"], ["0", 60, "any"]],
                        "tips": {"0": "Выберите любимую картину."},
                    },
                ]
            }
        return {}

    stats, _ = generate(monkeypatch, db, form, answer)
    first, second = stats["days"]
    assert not any(p["role"] == "museum" for p in first["route"])
    (museum,) = [p for p in second["route"] if p["role"] == "museum"]
    assert museum["id"] == "0" and museum["start"] < 720
    assert any(p["role"] == "meal" for p in second["route"])


def test_family_restrictions_and_minimum_visit(monkeypatch):
    db, form = fixture(1)
    form["brief"].update(
        notes="Без музеев и торговых центров. До двух прогулок в день.", pace="relaxed"
    )
    db["points"]["1"].update(title="Зоопарк")
    db["points"]["2"].update(role="museum", unverified=True)
    db["points"]["3"].update(title="Торговый центр")

    def answer(stage, data):
        if stage == "days_1":
            assert not {"2", "3"}.intersection(data["places"])
            return {
                "days": [
                    {
                        "day": 1,
                        "visits": [["1", 40, "any"], ["2", 80, "morning"], ["3", 50, "any"]],
                    }
                ]
            }
        return {}

    stats, _ = generate(monkeypatch, db, form, answer)
    stops = stats["days"][0]["route"]
    zoo = next(p for p in stops if p["id"] == "1")
    assert zoo["end"] - zoo["start"] >= 120
    assert sum(p["role"] == "walk" for p in stops) == 2
    assert not any(p["id"] in ("2", "3") for p in stops)
    assert stats["web_status"] == "skipped" and "web" not in stats["calls"]


def test_web_cache_requires_evidence_and_same_visit(monkeypatch):
    from app.hybrid import web_policy

    monkeypatch.setattr(web_policy, "_cache", {})
    monkeypatch.setattr(web_policy, "monotonic", lambda: 0)
    venue = dict(id="1", day="2027-05-18", kind="meal")
    points = {"1": dict(uid="abc", unverified=True)}
    assert web_policy.select([venue], points, set(), {}) == []
    assert web_policy.select([venue], points, {"abc"}, {}) == [venue]
    key = web_policy.key(venue)
    web_policy.put(key, dict(content="x"))
    assert web_policy.get(key) is None
    web_policy.put(key, dict(content="x", citations=["source"], id="private"))
    assert web_policy.get(key) == dict(content="x", citations=["source"])
    assert web_policy.get(web_policy.key(dict(venue, day="2027-05-19"))) is None
    monkeypatch.setattr(web_policy, "monotonic", lambda: 3601)
    assert web_policy.get(key) is None


def test_late_cost_is_counted_and_unknown_is_not_zero():
    from app.hybrid.usage import Usage

    stats = {}
    ledger = Usage(stats, "trial")
    ledger.start("days_1")
    ledger.start("days_2")
    ledger.finish("days_1", dict(usage=dict(cost_rub=0.2)))
    assert ledger.snapshot() == (0.2, False)
    assert not ledger.start("too_late")
    ledger.finish("days_2", dict(usage=dict(cost_rub=0.3)))
    assert stats["rub"] == 0.5 and stats["billing"]["complete"]
    failed = Usage({}, "timeout")
    failed.start("web")
    failed.finish("web", None)
    assert failed.snapshot() == (0, False)
    assert failed.stats["billing"]["unknown"] == ["web"]


def test_evening_and_missing_tips_when_last_nomination_is_lost(monkeypatch):
    db, form = fixture(1)
    form["brief"]["notes"] = "Хочу прогулку вечером"
    form["brief"]["pace"] = "relaxed"

    def answer(stage, data):
        if stage == "days_1":
            return {
                "days": [{"day": 1, "visits": [["1", 45, "afternoon"], ["2", 40, "evening"]]}]
            }
        if stage == "review":
            return {
                "issues": [],
                "tips": {i: "Обратите внимание на аллеи." for i in data["missing_tips"]},
            }
        return {}

    stats, _ = generate(monkeypatch, db, form, answer)
    walks = [p for p in stats["days"][0]["route"] if p["role"] == "walk"]
    assert walks[-1]["start"] >= 1080
    assert all(p["tip_source"] == "model" for p in walks)


def test_evening_never_overrides_departure():
    db, form = fixture(1)
    db.update(rules={"evening_walk": True}, bounds={"day-1": (600, 1100)})
    d = personal.layout(db, "day-1", ["1"], {})
    assert not personal.evening_walk(db, [d], {}, set())
    assert not db["points"]["1"].get("not_before")


@pytest.mark.parametrize(
    ("pace", "bounds"),
    [("moderate", (540, 1260)), ("relaxed", (600, 1200)), ("active", (480, 1320))],
)
def test_pace_windows_clipped_to_connections(pace, bounds):
    from app.hybrid.day_window import preferred

    _, form = fixture(2)
    form["brief"]["pace"] = pace
    form.update(
        bounds=[(0, 1440), (730, 1120)],
        sections={"day-2": [(800, 980, None, None), (1030, 1210, None, None)]},
    )
    assert preferred(form["brief"], form) == [bounds, (800, 1120)]


def test_evening_uses_spare_time_beyond_three_stops_and_persists_dinner(monkeypatch):
    db, form = fixture(1)
    form["brief"]["pace"] = "moderate"
    db["points"]["5"].update(role="meal", unverified=True, title="Ресторан")

    def answer(stage, data):
        if stage == "days_1":
            assert data["brief"]["target_hours"] == [["09:00", "21:00"]]
            return {
                "days": [
                    {
                        "day": 1,
                        "visits": [
                            ["0", 45, "morning"],
                            ["1", 90, "morning"],
                            ["2", 90, "afternoon"],
                            ["3", 70, "afternoon"],
                            ["4", 60, "evening"],
                            ["5", 60, "evening"],
                        ],
                    }
                ]
            }
        return {}

    stats, job = generate(monkeypatch, db, form, answer)
    route = stats["days"][0]["route"]
    assert sum(p["role"] == "walk" for p in route) > 3
    (dinner,) = [p for p in route if p["role"] == "dinner"]
    assert dinner["id"] == "5" and 1080 <= dinner["start"] < dinner["end"] <= 1260
    assert any(p["role"] == "walk" and p["start"] >= 1080 for p in route)
    assert all(a["end"] + b["travel_min"] <= b["start"] for a, b in pairwise(route))
    trip = SimpleNamespace(items=[], meta=dict(brief=form["brief"]))
    materialize(trip, job, dict(stats, warnings=[]))
    assert next(x for x in trip.items if x.title == "Ресторан").data["meal"] == "dinner"


def test_closed_kitchen_and_explicit_limit():
    from app.hybrid.preferences import limits

    assert limits({"notes": "На день достаточно трёх мест. Без ужина."}) == {
        "visits": 3,
        "no_dinner": True,
    }
    point = dict(
        role="dinner",
        source="osm",
        venue=dict(windows={"day-1": [(540, 1350)]}, kitchen={"day-1": [(600, 1100)]}),
    )
    assert personal.visit(point, "day-1", 1080, {}) is None


def test_early_departure_leaves_no_room_for_dinner(monkeypatch):
    db, form = fixture(1)
    form["bounds"] = [(540, 975)]
    form["brief"]["pace"] = "active"
    stats, _ = generate(monkeypatch, db, form, lambda *_: {})
    route = stats["days"][0]["route"]
    assert route and all(p["end"] <= 975 and p["role"] != "dinner" for p in route)


def test_day_prompt_does_not_require_unavailable_museum():
    context = dict(places={"1": "museum", "2": "walk"}, unavailable={"1": [1]}, required=["1"])
    first = guide.day_input(context, [1])
    assert first["places"] == {"2": "walk"} and not first["required"]
    assert guide.day_input(context, [1, 2])["required"] == ["1"]


def test_free_backup_can_help_another_day_without_duplicates():
    db, form = fixture(2)
    db["points"] = {k: p for k, p in db["points"].items() if int(k) < 3}
    form.update(guided={0, 1}, bounds=[(540, 670), (540, 1260)])
    db["points"]["2"]["not_before"] = 780
    picks = {
        "0": dict(day=0, priority=10),
        "1": dict(day=1, priority=10),
        "2": dict(day=0, priority=1),
    }
    opts, rows = personal.proposals(db, form["brief"], form, picks=picks)
    ds = personal.assemble(db, form["brief"], opts, rows[0][1], {}, {})
    assert [p["id"] for p in ds[0]["route"] if p["role"] == "walk"] == ["0"]
    assert {p["id"] for p in ds[1]["route"] if p["role"] == "walk"} == {"1", "2"}


def test_transit_is_timed_saved_and_never_assumed_for_missing_distance():
    from app.hybrid import mobility

    db, form = fixture(1)
    db.update(bounds={"day-1": (540, 1260)}, transit=True)
    for i in range(3):
        db["matrix"][i][i + 1] = 4500
    db["points"]["1"]["duration"] = 70
    db["points"]["2"]["duration"] = 70
    d = personal.layout(db, "day-1", ["0", "1", "2"], {})
    assert d["rides"] == 2 and d["km"] == 0.7 and d["transit_km"] == 9
    first, second, third = d["route"]
    assert first["end"] + 30 == second["start"] and second["travel_min"] == 30
    assert second["leg_mode"] == "transit" and second["leg_from"] == first["uid"]
    assert personal.layout(db, "day-1", ["0", "1", "2", "3"], {}) is None
    assert not mobility.allowed(dict(notes="Хочу только пешком"))
    assert not mobility.allowed(dict(notes="Без общественного транспорта"))
    assert not personal.layout(dict(db, transit=False), "day-1", ["0", "1"], {})
    db["matrix"][0][1] = None
    assert not personal.layout(db, "day-1", ["0", "1"], {})
    db["matrix"][0][1] = 4500
    db["bounds"]["day-1"] = (540, 660)
    assert not personal.layout(db, "day-1", ["0", "1"], {})
    job = Journal("world", form)
    job.job_id = "sample"
    trip = SimpleNamespace(items=[], meta=dict(brief=form["brief"]))
    materialize(trip, job, dict(days=[d], warnings=[], decisions=[]))
    assert trip.items[1].data["hybrid_leg"] == dict(
        mode="transit", origin="site0", km=4.5, minutes=30
    )


def test_planned_evening_and_nearest_dinner(monkeypatch):
    db, form = fixture(1)
    for i in ("4", "5", "6"):
        db["points"][i].update(role="meal", unverified=True, title="Ресторан " + i)
    db["points"]["6"].update(unverified=False, venue={"windows": {"day-1": [(540, 1000)]}})
    for j in range(15):
        db["matrix"][j][5] = db["matrix"][5][j] = 3200

    def answer(stage, data):
        if stage == "concept":
            return {"days": [{"day": 1, "anchors": ["1"], "evening": "Сады у воды"}]}
        if stage == "days_1":
            assert data["concept"]["days"][1]["evening"] == "Сады у воды"
            return {
                "days": [
                    {
                        "day": 1,
                        "visits": [["1", 75, "morning"], ["2", 90, "afternoon"]],
                        "evening": {"walks": [["3", 60], ["bad", 50]], "dinner": "5"},
                    }
                ]
            }
        return {}

    # Reserve lunch at a separate venue.
    db["points"]["7"].update(role="meal", title="Обед", unverified=True)
    form["required"].append(db["points"]["7"])
    stats, _ = generate(monkeypatch, db, form, answer)
    stops = stats["days"][0]["route"]
    assert any(p["id"] == "3" and p["start"] >= 1080 for p in stops)
    (dinner,) = [p for p in stops if p["role"] == "dinner"]
    assert dinner["id"] == "4" and dinner["leg_km"] <= 1.5
    assert len({p["uid"] for p in stops}) == len(stops)


def test_no_transfer_just_for_a_restaurant_or_short_detour():
    db, _ = fixture(1)
    db.update(bounds={"day-1": (540, 1260)}, transit=True)
    db["matrix"][0][1] = db["matrix"][1][2] = 4200
    assert personal.layout(db, "day-1", ["0", "1", "2"], {}) is None
    db["points"]["1"].update(role="meal", unverified=True)
    assert personal.layout(db, "day-1", ["0", "1"], {}) is None


def test_move_dinner_next_to_evening_walk_if_restaurant_is_on_other_side():
    db, form = fixture(1)
    db.update(bounds={"day-1": (540, 1260)}, transit=True)
    db["points"]["0"].update(not_before=990, duration=80)
    db["points"]["1"].update(not_before=1080, duration=60)
    db["points"]["2"].update(role="dinner", source="pause", coordinates=None)
    db["points"]["3"].update(role="meal", unverified=True, title="Кухня")
    db["matrix"][0][1] = 2500
    db["matrix"][0][3] = 3000
    db["matrix"][1][3] = 300
    opts = {"test": [["0", "2", "1"], 0]}
    personal.match_meals(db, form["brief"], opts, ["test"], {}, {})
    assert opts["test"][0] == ["0", "1", "3"]
    assert db["points"]["3"]["role"] == "dinner"


def test_morning_reserve_before_lunch_even_when_evening_is_full():
    db, form = fixture(1)
    form.update(guided={0}, required=[])
    form["brief"].update(notes="До трёх мест в день")
    db["points"]["1"].update(not_before=780, duration=100)
    db["points"]["2"].update(not_before=1080, duration=90)
    picks = {
        "1": dict(day=0, priority=10),
        "2": dict(day=0, priority=9),
        "3": dict(day=0, priority=1),
    }
    opts, rows = personal.proposals(db, form["brief"], form, picks=picks)
    day = personal.assemble(db, form["brief"], opts, rows[0][1], {}, {})[0]
    visits = [p for p in day["route"] if p["role"] == "walk"]
    assert [p["id"] for p in visits] == ["3", "1", "2"]
    assert visits[0]["start"] < 720 and visits[2]["start"] >= 1080


def test_no_morning_penalty_before_arrival_or_credit_for_meals():
    from app.hybrid.day_window import coverage_gaps

    route = [
        dict(role="breakfast", start=540, end=585),
        dict(role="walk", start=780, end=840),
        dict(role="walk", start=1080, end=1170),
    ]
    assert coverage_gaps(route, (540, 1260)) == (1, 120, 0)
    assert coverage_gaps(route[1:], (735, 1260)) == (0, 0, 0)


def test_no_remote_reserve_or_breakfast_ride_but_keep_required_stop():
    db, form = fixture(1)
    form.update(guided={0})
    db["points"] = {i: p for i, p in db["points"].items() if int(i) < 4}
    db["points"]["1"].update(duration=30)
    db["points"]["2"].update(role="meal", unverified=True)
    db["points"]["3"].update(role="breakfast", unverified=True)
    for n in range(1, 4):
        db["matrix"][0][n] = db["matrix"][n][0] = 9000
    picks = {"0": dict(day=0, priority=12), "1": dict(day=0, priority=1)}
    opts, rows = personal.proposals(db, form["brief"], form, picks=picks)
    ids = opts[rows[0][1][0]][0]
    assert "0" in ids and set(ids).isdisjoint(("1", "2", "3"))
    form["required"].append(db["points"]["1"])
    opts, rows = personal.proposals(db, form["brief"], form, picks=picks)
    assert {"0", "1"} <= set(opts[rows[0][1][0]][0])


def test_reserve_inside_gap_respects_fixed_event_and_coordinates():
    db, form = fixture(1)
    form.update(guided={0}, required=[])
    db["points"] = {i: p for i, p in db["points"].items() if int(i) < 5}
    db["points"]["0"].update(duration=90)
    db["points"]["1"].update(role="event", fixed=990, day=0, duration=60)
    db["points"]["2"].update(not_before=1080, duration=80)
    db["points"]["3"].update(not_before=830, duration=75)
    db["points"]["4"].update(coordinates=None)
    form["required"].append(db["points"]["1"])
    picks = {i: dict(day=0, priority=1 if i in ("3", "4") else 10) for i in db["points"]}
    opts, rows = personal.proposals(db, form["brief"], form, picks=picks)
    day = personal.assemble(db, form["brief"], opts, rows[0][1], {}, {})[0]
    times = {p["id"]: p["start"] for p in day["route"]}
    assert "4" not in times and 830 <= times["3"] < times["1"] == 990
    assert times["2"] >= 1080


@pytest.mark.parametrize(
    "pace,expected",
    [("relaxed", [240, 300]), ("moderate", [300, 360]), ("active", [360, 480])],
)
def test_visit_targets_by_pace(pace, expected):
    from app.hybrid.day_window import visit_targets

    _, form = fixture(1)
    form["brief"]["pace"] = pace
    assert visit_targets(form["brief"], form) == [expected]


def test_visit_targets_exclude_bookings_and_personal_events():
    from app.hybrid.day_window import visit_targets

    _, form = fixture(2)
    form["bounds"] = [(720, 1200), (0, 480)]
    form["sections"] = {"day-1": [(720, 900), (960, 1200)]}
    form["required"].append(dict(role="event", day=0, fixed=1020, duration=60))
    assert visit_targets(form["brief"], form) == [[150, 180], [0, 0]]


def test_shared_enrichment_rechecks_places_and_preserves_pins(monkeypatch):
    db, form = fixture(2)
    for i, p in db["points"].items():
        p["title"] = "Объект " + i
    form["interests"] = []
    calls = []

    def answer(stage, data):
        if stage == "concept":
            assert data["brief"]["visit_minutes"] == [[300, 360], [300, 360]]
            return {"days": [{"day": j, "theme": "Знакомство"} for j in [1, 2]]}
        if stage.startswith("days_"):
            j = data["requested"][0]
            return {"days": [{"day": j, "visits": [[str(j), 60, "morning"]]}]}
        if stage == "enrich":
            calls.append(data)
            return {"days": [
                {"day": d["day"], "ids": ["bad", d["options"][0][0], d["options"][0][0]]}
                for d in data["days"]
            ]}
        return {}

    stats, _ = generate(monkeypatch, db, form, answer)
    assert len(calls) == 1 and stats["enrich_days"] == [1, 2]
    assert stats["enrich_added"]
    stops = [p for d in stats["days"] for p in d["route"]]
    assert "site0" in {p["uid"] for p in stops}
    assert len({p["uid"] for p in stops}) == len(stops)


def test_enrichment_obeys_visit_cap_and_verified_closures():
    from app.hybrid import enrichment

    db, form = fixture(1)
    db["points"] = {i: p for i, p in db["points"].items() if int(i) <= 1}
    db["points"]["1"].update(role="museum", rule="blocked", unverified=True, duration=75)
    db.update(bounds={"day-1": (540, 1260)}, preferred={"day-1": (540, 1260)},
              rules={"visits": 1})
    days = [personal.layout(db, "day-1", ["0"], {})]
    brief = dict(form["brief"], visit_minutes=[[300, 360]])
    assert not enrichment.opportunities(db, brief, days, {})
    db["rules"] = {}
    options = enrichment.opportunities(db, brief, days, {})
    assert options[1]["options"][0][0] == "1"
    added = enrichment.apply(db, brief, days, options, {"days": [{"day": 1, "ids": ["1"]}]},
                             {("blocked", "day-1"): True}, {}, ["day-1"], {})
    assert not added and len(days[0]["route"]) == 1


def test_lunch_after_hotel_allows_short_walk_and_checks_kitchen():
    from app.scheduling.schemas import Point
    db, form = fixture(1)
    hotel = Point("hotel", (55.75, 37.62))
    db.update(bounds={"day-1": (860, 1170)}, sections={"day-1": [(860, 1170, hotel, None)]})
    pts = db["points"]
    pts["0"].update(role="meal", source="pause", coordinates=None)
    for i in ("1","2"):
        pts[i].update(role="dinner", dinner_only=True, title="Кухня "+i,
                      venue={"windows":{"day-1":[(600,1200)]}, "kitchen":{"day-1":[(600,900)]}})
    opts = {"test":[["0","3"],0]}
    personal.match_meals(db, form["brief"], opts, ["test"], {}, {})
    assert opts["test"][0] == ["0","3"]
    pts["2"]["venue"]["kitchen"]["day-1"] = [(600,1000)]
    personal.match_meals(db, form["brief"], opts, ["test"], {}, {})
    assert opts["test"][0] == ["2","3"]
    first = personal.layout(db,"day-1",opts["test"][0],{})["route"][0]
    assert first["role"] == "meal" and 860 < first["start"] <= 870 and first["travel_min"] > 0


def test_meal_variants_protect_user_and_guide_choices():
    db, _ = fixture(1)
    db["required"] = {"site0"}
    db["points"]["1"].update(source="personal")
    db["points"]["2"].update(not_before=1080)
    db["points"]["3"].update(duration=60)
    db["points"]["4"].update(duration=20)
    picks = {"4":{"priority":12}}
    order = list("012345")
    variants = list(personal._meal_variants(db, order, picks, allow_trade=True))
    assert variants == [(0, order), (40, list("01234"))]
    assert list(personal._meal_variants(db, order, picks, allow_trade=False)) == [(0, order)]


def test_replace_dinner_pause_without_exceeding_walking_budget():
    db, form = fixture(1)
    db.update(bounds={"day-1": (840, 1260)}, preferred={"day-1":(840,1260)})
    pts = db["points"]
    for i in ("0","1","2","3"):
        pts[i].update(duration=45)
    pts["4"].update(role="dinner", source="pause", coordinates=None)
    pts["5"].update(role="meal", title="Ужин", unverified=True)
    for i in range(3):
        db["matrix"][i][i+1] = 1000
    for i in range(4):
        db["matrix"][i][5] = db["matrix"][5][i] = 900
    order = ["0","1","2","3","4"]
    opts = {"test":[order,0]}
    db["required"] = {pts[i]["uid"] for i in ("0","1","2")}
    personal.match_meals(db,form["brief"],opts,["test"],{},{})
    assert opts["test"][0] == ["0","1","2","5"]
    assert pts["5"]["role"] == "dinner"
