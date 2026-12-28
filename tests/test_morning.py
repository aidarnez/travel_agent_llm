from datetime import date

from app.hybrid.personal import assemble, layout, proposals, rhythm
from app.scheduling.optimizer import build_schedule
from app.scheduling.schemas import Point, TripScheduleInput, Visit


def sample(roles):
    labels = {
        "breakfast": "Кафе",
        "meal": "БМ4",
        "walk": "Дом Зингера",
        "museum": "Русский музей",
    }
    pts = {
        str(n): dict(
            id=str(n),
            uid="N" + str(n),
            role=role,
            source="photon",
            coordinates=[59.937, 30.315 + n * 0.002],
            title=labels.get(role, role),
            unverified=True,
        )
        for n, role in enumerate(roles)
    }
    return dict(
        points=pts,
        ix={i: int(i) for i in pts},
        matrix=[[abs(int(i) - int(j)) * 260 for i in pts] for j in pts],
    )


def test_petersburg_every_variant_including_critic_input():
    db = sample(["breakfast", "meal", "walk", "museum"])
    b = dict(days=1, start_date="2027-05-08")
    form = dict(required=[], interests=["Музеи", "Прогулки"])
    opts, rows = proposals(db, b, form)
    assert rows
    for _, codes in rows:
        day = assemble(db, b, opts, codes, {}, {})[0]
        route = day["route"]
        roles = [p["role"] for p in route]
        assert roles[0] == "breakfast" and roles.index("meal") >= 2
        assert "museum" in roles and "walk" in roles
        assert route[roles.index("meal")]["start"] >= 720
        assert rhythm(day)[1] <= 45


def test_forced_evening_event_does_not_create_two_stops_for_food():
    db = sample(["breakfast", "meal", "event"])
    event = db["points"]["2"]
    event.update(day=0, source="personal", fixed=1080, duration=60)
    b = dict(days=1)
    opts, rows = proposals(db, b, dict(required=[event], interests=[]))
    for _, codes in rows:
        day = assemble(db, b, opts, codes, {}, {})[0]
        assert rhythm(day)[0] == 0
        assert day["route"][-1]["start"] == 1080


def test_closed_museum_and_late_arrival():
    db = sample(["breakfast", "meal", "museum"])
    db["bounds"] = {"day-1": (680, 1250)}
    assert layout(db, "day-1", ["0", "2", "1"], {}) is None
    db["points"]["2"].update(rule="closed")
    assert layout(db, "day-1", ["1", "2"], {("closed", "day-1"): True}) is None


def test_optimizer_recovers_morning_without_moving_meals_between_days():
    visits = tuple(
        Visit(
            n,
            name,
            1,
            n,
            Point(str(n), (59.937, 30.315 + n * 0.002)),
            duration,
            kind="restaurant" if meal else "place",
            preferred_time=start,
            meal=meal,
            agent_meal=bool(meal),
            agent_museum=n == 4,
            not_before=600,
        )
        for n, (name, meal, start, duration) in enumerate(
            [
                ("Кафе", "breakfast", 480, 45),
                ("БМ4", "lunch", 720, 75),
                ("Дом Зингера", None, 810, 40),
                ("Русский музей", None, 870, 135),
            ],
            1,
        )
    )
    for mode in ("optimize_day", "optimize_trip"):
        result = build_schedule(
            TripScheduleInput(1, visits, start=date(2027, 5, 8)), mode=mode, day=1
        )
        assert result.improved
        events = [e for e in result.days[0].events if e.visit_id]
        ids = [e.visit_id for e in events]
        assert ids[0] == 1 and ids.index(2) > 1 and len(ids) == 4
        assert events[ids.index(2)].start >= 720


def test_free_afternoon_keeps_a_visit_after_lunch():
    from app.hybrid.personal import improve_morning

    db = sample(["breakfast", "walk", "walk", "museum", "meal"])
    db["points"]["2"]["title"] = "Михайловский сад"
    db["bounds"] = {"day-1": (0, 1440)}

    def evaluate(ids):
        return layout(db, "day-1", ids, {})

    order = improve_morning(list(db["points"]), db["points"], evaluate, set())
    assert order.index("4") in (2, 3)
    assert set(order) == set(db["points"])
