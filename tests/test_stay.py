from datetime import date
from types import SimpleNamespace

from app import booking_options, booking_search, prefetch, stay
from app.scheduling import build_schedule, service


def trip():
    return SimpleNamespace(
        destination="Казань",
        start_date=date(2032, 5, 1),
        end_date=date(2032, 5, 5),
        items=[],
        meta={
            "brief": {"origin": "Москва", "timezone": "Europe/Moscow"},
            "ticket_choice": {"outbound": {"mode": "avia", "arrival_at": "2032-05-01T23:40:00Z"}},
        },
    )


def test_arrival_local_date_changes_only_hotel_query():
    t = trip()
    b = booking_search.trip_brief(t)
    from app.hybrid.world import tickets_for

    leg = tickets_for(t, {})["outbound"]
    assert (leg["offset"], leg["time"]) == (1, 160)
    q = booking_search.queries(b)
    assert q["outbound"][1]["date"] == "2032-05-01"
    assert q["return"][1]["date"] == "2032-05-05"
    stay_args = q["hotel"][1]
    assert (stay_args["check_in"], stay_args["check_out"]) == ("2032-05-02", "2032-05-05")
    filters = booking_options.effective_filters(b).hotel.model_dump()
    filters["budget"] = 15000
    assert booking_options._hotel_query(b, filters)["price_max_per_night"] == 5000
    assert not stay.fits(b, {"check_in": "2032-05-01"})
    assert stay.fits(b, stay_args)
    t.meta["hotel_choice"] = {**stay_args, "name": "Тест"}
    source, _ = service.input_for(t)
    result = build_schedule(source)
    assert not [w for w in result.warnings if w.code in ("HOTEL_CHECK_IN_CONFLICT", "BOOKING_DATE_MISMATCH")]
    assert any(e.kind == "check_in" for e in result.days[1].events)
    t.meta.pop("ticket_choice")
    old = booking_search.trip_brief(t)
    assert booking_options._identifier("hotel", old, filters) != booking_options._identifier(
        "hotel", b, filters
    )


def test_no_night_and_late_flight():
    t = trip()
    t.end_date = date(2032, 5, 2)
    b = booking_search.trip_brief(t)
    assert not prefetch.hotel_args(b)
    assert "ночёвки" in booking_search._unavailable(b, "hotel")
    t.end_date = date(2032, 5, 5)
    t.meta["ticket_choice"]["outbound"].update(arrival_at="2032-05-02T20:20+03:00")
    b = booking_search.trip_brief(t)
    assert not stay.fits(b, {"check_in_latest": "21:30"})
    assert stay.fits(b, {"check_in_latest": "22:00"})
    t.meta["hotel_choice"] = {"check_in": "2032-05-01", "check_out": "2032-05-05", "booked": True}
    warnings = build_schedule(service.input_for(t)[0]).warnings
    assert any(w.code == "HOTEL_CHECK_IN_CONFLICT" and "02.05" in w.message for w in warnings)
    assert t.meta["hotel_choice"]["check_in"] == "2032-05-01"
    t.meta["ticket_choice"]["outbound"]["arrival_at"] = "?"
    assert not prefetch.hotel_args(booking_search.trip_brief(t))
