from dataclasses import dataclass, field
from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

from .config import CHECK_IN_MINUTES, CHECK_OUT_MINUTES, LUGGAGE_MINUTES
from .schemas import Event, Point, Warning
from .timeline import day_clock, trip_clock


@dataclass(slots=True)
class Window:
    start: int
    end: int
    anchors: list[Event] = field(default_factory=list)
    warnings: list[Warning] = field(default_factory=list)
    day_length: int = 1440
    end_booking: str | None = None
    start_point: Point | None = None
    end_point: Point | None = None
    latest_end: int = 1440
    registration_limit: int | None = None


def local_ticket(ticket, trip, *, before=False):
    if ticket is None:
        return None
    zone = ZoneInfo(trip.timezone)
    value = ticket.at if ticket.at.tzinfo else ticket.at.replace(tzinfo=zone)
    value = value.astimezone(UTC)
    buffered = value + timedelta(minutes=-ticket.buffer if before else ticket.buffer)

    def stamp(local):
        return local.date(), day_clock(local.date(), trip.timezone).position(local)

    return stamp(value.astimezone(zone)), stamp(buffered.astimezone(zone))


def windows(trip, pace, matrix):
    hotel = trip.hotel
    arrival, arrival_buffer = local_ticket(trip.arrival, trip) or (None, None)
    departure, departure_buffer = local_ticket(trip.departure, trip, before=True) or (None, None)
    result = []
    for day in range(1, trip.days + 1):
        when = trip.start + timedelta(days=day - 1) if trip.start else None
        clock = trip_clock(trip, day)
        window = Window(
            clock.elapsed(pace.start), clock.elapsed(pace.end), day_length=clock.length, latest_end=clock.length
        )
        if trip.manual_bounds:
            lo, hi = trip.manual_bounds[day - 1]
            window.start = max(window.start, clock.elapsed(lo))
            window.latest_end = min(window.latest_end, clock.elapsed(hi))
            window.end = min(window.end, window.latest_end)
        result.append(window)

        def anchor(kind, start, end, title, booking, point=None, estimated=False, day=day, window=window):
            window.anchors.append(
                Event(f"{day}:{kind}", kind, day, start, end, title, point, booking_id=booking.key, estimated=estimated)
            )

        def warn(code, message, hard=True, day=day, window=window):
            window.warnings.append(Warning(code, day, message, hard=hard))

        # A night train belongs to the last evening, without adding a sightseeing day.
        overnight = (
            day == trip.days
            and when
            and departure
            and trip.departure.rail
            and departure[0] == when + timedelta(days=1)
            and day_clock(departure[0], trip.timezone).instant(departure[1]).hour < 6
        )
        for info, boundary in ((arrival, 1), (None if overnight else departure, trip.days)):
            if (
                info
                and boundary == 1
                and info is arrival
                and trip.start
                and (trip.start <= info[0] < trip.start + timedelta(days=trip.days))
            ):
                continue  # A flight departing on day one may arrive on day two.
            if info and day == boundary and (not trip.start or info[0] != trip.start + timedelta(days=boundary - 1)):
                warn("BOOKING_DATE_MISMATCH", "Дата билета отличается от границы поездки.")

        arrival_ready = None
        if arrival and when:
            if when < arrival[0]:
                window.start = clock.length
            elif arrival[0] <= when <= arrival_buffer[0]:
                ticket = trip.arrival
                arrival_ready = arrival_buffer[1] if when == arrival_buffer[0] else clock.length
                begin = arrival[1] if when == arrival[0] else 0
                anchor(
                    "arrival",
                    begin,
                    arrival_ready,
                    f"Прибытие · {ticket.title}",
                    ticket,
                    ticket.point,
                    ticket.estimated,
                )
                window.start = max(window.start, arrival_ready)

        terminal_ready = None
        if departure and when:
            terminal_date, terminal_clock = departure_buffer
            if when > terminal_date:
                window.end = 0
                window.latest_end = 0
            if overnight or terminal_date <= when <= departure[0]:
                terminal_ready = terminal_clock if when == terminal_date else 0
                if overnight and terminal_date > when:
                    terminal_ready = clock.length + terminal_clock
                window.end = min(window.end, terminal_ready)
                window.latest_end = min(clock.length, terminal_ready)
                window.end_point, window.end_booking = trip.departure.point, trip.departure.key
                end = departure[1] if when == departure[0] else clock.length
                if overnight:
                    end = clock.length + departure[1]
                ticket = trip.departure
                anchor(
                    "departure",
                    terminal_ready,
                    max(terminal_ready, end),
                    f"Перед отправлением · {ticket.title}",
                    ticket,
                    ticket.point,
                    ticket.estimated,
                )

        if not hotel:
            continue
        check_in_day = (hotel.check_in - trip.start).days + 1 if hotel.check_in and trip.start else 1
        check_out_day = (hotel.check_out - trip.start).days + 1 if hotel.check_out and trip.start else trip.days
        if check_out_day < check_in_day:
            if day == 1:
                warn("BOOKING_DATE_MISMATCH", "Дата выезда из отеля раньше даты заезда.")
            continue
        if day == 1 and (
            check_in_day < 1 or check_out_day > trip.days or check_in_day > trip.days or check_out_day < 1
        ):
            warn("BOOKING_DATE_MISMATCH", "Границы проживания выходят за даты поездки.", False)
        if not check_in_day <= day <= check_out_day:
            continue
        if day > check_in_day:
            window.start_point = hotel.point
        if day < check_out_day and not window.end_booking:
            window.end_point = hotel.point

        route_to_hotel = matrix(trip.arrival.point, hotel.point).minutes if arrival_ready is not None else 0
        available = arrival_ready + route_to_hotel if arrival_ready is not None else 0
        route_to_terminal = matrix(hotel.point, trip.departure.point).minutes if terminal_ready is not None else 0
        leave_hotel = terminal_ready - route_to_terminal if terminal_ready is not None else clock.length
        if overnight:
            # Do not assume the hotel's luggage desk is open after midnight.
            leave_hotel = min(leave_hotel, window.end)
        hotel_label = hotel.title

        registration_end = None
        if day == check_in_day:
            window.registration_limit = min(clock.elapsed(hotel.latest), leave_hotel)
            start = max(clock.elapsed(hotel.earliest), available)
            fixed = sorted(
                (visit for visit in trip.visits if visit.day == day and visit.locked_time is not None),
                key=lambda visit: (visit.locked_time, visit.position, visit.id),
            )
            for visit in fixed:
                there = matrix(hotel.point, visit.point).minutes
                back = matrix(visit.point, hotel.point).minutes
                locked = clock.elapsed(visit.locked_time, fold=visit.fixed_fold, strict=True)
                if (
                    locked is not None
                    and start + CHECK_IN_MINUTES + there > locked
                    and start < locked + visit.duration + back
                ):
                    start = locked + visit.duration + back
            end = start + CHECK_IN_MINUTES
            if end > window.registration_limit or (arrival and when and when < arrival[0]):
                reason = (
                    f"Прибытие {arrival[0]:%d.%m}, а заезд {when:%d.%m}. Подберите отель с даты прибытия."
                    if arrival and when and when < arrival[0]
                    else "Не хватает времени на дорогу и заселение. Нужен отель с более поздним заездом."
                )
                warn("HOTEL_CHECK_IN_CONFLICT", reason)
            else:
                registration_end = end
                anchor("check_in", start, end, f"Заселение · {hotel_label}", hotel, hotel.point, hotel.estimated)
                if (
                    arrival_ready is not None
                    and trip.luggage
                    and hotel.luggage is not False
                    and start - available >= 90
                ):
                    anchor(
                        "luggage_drop",
                        available,
                        available + LUGGAGE_MINUTES,
                        "Сдать багаж",
                        hotel,
                        hotel.point,
                        hotel.luggage is None,
                    )
                    if hotel.luggage is None:
                        warn("LUGGAGE_UNCONFIRMED", "Уточните возможность хранения багажа в отеле.", False)
        if day == check_out_day:
            same_day = day == check_in_day
            earliest = max(window.start, registration_end or 0) if same_day else window.start
            end = min(clock.elapsed(hotel.checkout), leave_hotel, earliest + CHECK_OUT_MINUTES)
            if end < CHECK_OUT_MINUTES or (
                same_day and (registration_end is None or end - CHECK_OUT_MINUTES < registration_end)
            ):
                warn("HOTEL_CHECK_OUT_CONFLICT", "Выезд из отеля не помещается до отправления или конца окна.")
            else:
                anchor(
                    "check_out",
                    end - CHECK_OUT_MINUTES,
                    end,
                    f"Выселение · {hotel_label}",
                    hotel,
                    hotel.point,
                    hotel.estimated,
                )
                if (
                    not same_day
                    and terminal_ready is not None
                    and trip.luggage
                    and hotel.luggage is not False
                    and leave_hotel - end >= 120
                ):
                    anchor(
                        "luggage_drop",
                        end,
                        end + LUGGAGE_MINUTES,
                        "Сдать багаж",
                        hotel,
                        hotel.point,
                        hotel.luggage is None,
                    )
                    anchor(
                        "luggage_pickup",
                        leave_hotel - LUGGAGE_MINUTES,
                        leave_hotel,
                        "Забрать багаж",
                        hotel,
                        hotel.point,
                        hotel.luggage is None,
                    )
                    if hotel.luggage is None:
                        warn("LUGGAGE_UNCONFIRMED", "Уточните возможность хранения багажа в отеле.", False)
    if arrival and not trip.start:
        result[0].warnings.append(
            Warning("BOOKING_DATE_MISMATCH", 1, "Укажите даты поездки, чтобы учесть прибытие.", hard=True)
        )
    if departure and not trip.start:
        result[-1].warnings.append(
            Warning("BOOKING_DATE_MISMATCH", trip.days, "Укажите даты поездки, чтобы учесть отправление.", hard=True)
        )
    return result
