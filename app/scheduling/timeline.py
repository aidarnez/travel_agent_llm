"""Schedule in elapsed minutes and translate local clocks at the boundaries."""
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class DayClock:
    midnight: datetime | None
    zone: ZoneInfo | None
    length: int

    def instant(self, minute):
        if self.midnight is None:
            return None
        return (self.midnight + timedelta(minutes=minute)).astimezone(self.zone)

    def local_minute(self, minute):
        if minute == self.length:
            return 1440
        instant = self.instant(minute)
        return instant.hour * 60 + instant.minute if instant else minute

    def elapsed(self, clock, *, fold=0, strict=False):
        if clock is None or self.midnight is None:
            return clock
        if clock == 1440:
            return self.length
        day = self.midnight.astimezone(self.zone).date()
        local = datetime.combine(day, time(*divmod(clock, 60)), self.zone).replace(fold=fold)
        utc = local.astimezone(UTC)
        restored = utc.astimezone(self.zone)
        if strict and restored.replace(tzinfo=None) != local.replace(tzinfo=None):
            return None
        return int((utc - self.midnight).total_seconds() // 60)

    def position(self, instant):
        return int((instant.astimezone(UTC) - self.midnight).total_seconds() // 60)


@lru_cache(maxsize=1024)
def day_clock(when: date | None, timezone: str):
    if when is None:
        return DayClock(None, None, 1440)
    zone = ZoneInfo(timezone)
    start = datetime.combine(when, time(), zone).astimezone(UTC)
    end = datetime.combine(when + timedelta(days=1), time(), zone).astimezone(UTC)
    return DayClock(start, zone, int((end - start).total_seconds() // 60))


def trip_clock(trip, day):
    return day_clock(trip.start + timedelta(days=day - 1) if trip.start else None, trip.timezone)
