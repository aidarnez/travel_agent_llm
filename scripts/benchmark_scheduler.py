"""Run from the repository root: python -m scripts.benchmark_scheduler."""
from math import ceil
from platform import platform, python_version
from random import Random
from statistics import median
from time import perf_counter

from app.scheduling import build_schedule
from app.scheduling.schemas import Hotel, Point, TripScheduleInput, Visit


def fixture(days, count):
    rng = Random(7090)
    hotel = Hotel("hotel", "Отель", Point("hotel", (55.79, 49.12)))
    visits = tuple(Visit(i, str(i), i % days + 1, i,
                         Point(str(i), (55.79 + rng.uniform(-.08,.08), 49.12 + rng.uniform(-.12,.12))),
                         35 + (i % 4) * 10, locked_day=i % 11 == 0) for i in range(count))
    return TripScheduleInput(days, visits, hotel=hotel)


def main():
    print(platform(), "Python", python_version())
    for mode, days, count in (("reschedule",7,50), ("optimize_day",1,10), ("optimize_trip",3,15),
                              ("optimize_trip",5,30), ("optimize_trip",7,50)):
        source = fixture(days, count)
        kwargs = {"mode": mode, "day": 1 if mode == "optimize_day" else None}
        build_schedule(source, **kwargs)
        runs = []
        for _ in range(25):
            start = perf_counter()
            result = build_schedule(source, **kwargs)
            runs.append((perf_counter()-start)*1000)
        print(f"{mode:14} {days}d/{count:2} n={len(runs)} median={median(runs):.1f}ms "
              f"p95={sorted(runs)[ceil(.95*len(runs))-1]:.1f}ms"
              f" travel={result.before.travel_minutes}->{result.after.travel_minutes}"
              f" unscheduled={result.before.unscheduled_places}->{result.after.unscheduled_places}")


if __name__ == "__main__":
    main()
