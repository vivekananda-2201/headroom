"""Standalone infrastructure uptime schedule (warm floor and sleep windows)."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

DAY_MINUTES = 24 * 60
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def weekday_names_to_ints(days_off: tuple[str, ...] | list[str]) -> frozenset[int]:
    """Return allowed weekday integers (0=Mon..6=Sun) excluding named days off."""
    excluded = {DAY_NAMES.index(str(d).strip().lower()[:3]) for d in days_off if str(d).strip().lower()[:3] in DAY_NAMES}
    return frozenset(d for d in range(7) if d not in excluded)


def parse_clock(value: Any) -> int:
    """Parse HH:MM (or '24:00') into minutes since midnight."""
    text = str(value).strip()
    if text == "24:00":
        return DAY_MINUTES
    parsed = time.fromisoformat(text)
    if parsed.second or parsed.microsecond or parsed.tzinfo:
        raise ValueError("Schedule times must use HH:MM format")
    return parsed.hour * 60 + parsed.minute


@dataclass(frozen=True)
class MaintenanceWindow:
    """Scheduled maintenance exclusion by calendar date or weekday."""

    day: date | None
    weekday: int | None
    start: int
    end: int


@dataclass(frozen=True)
class Schedule:
    """Infrastructure warm/active window evaluated in configured local timezone."""

    enabled: bool
    tz: ZoneInfo
    warm: int
    opens: int
    closes: int
    days: frozenset[int]
    maintenance: tuple[MaintenanceWindow, ...]

    @classmethod
    def from_config(cls, raw: dict[str, Any] | None) -> "Schedule":
        data = raw or {}
        enabled = data.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("schedule.enabled must be true or false")

        warm = parse_clock(data.get("warm_at", "07:50"))
        opens = parse_clock(data.get("open_at", "08:00"))
        closes = parse_clock(data.get("close_at", "20:00"))
        if not warm <= opens < DAY_MINUTES or opens == closes:
            raise ValueError("Require warm_at <= open_at before 24:00 and a different close_at")

        raw_days = data.get("weekdays", list(range(7)))
        if not isinstance(raw_days, list) or not raw_days or any(type(d) is not int or not 0 <= d <= 6 for d in raw_days):
            raise ValueError("schedule.weekdays must list integers 0 (Monday) through 6 (Sunday)")
        days = frozenset(raw_days)

        blocked: list[MaintenanceWindow] = []
        for entry in data.get("maintenance", []):
            if not isinstance(entry, dict):
                raise ValueError("Each schedule.maintenance entry must be a mapping")
            day = date.fromisoformat(str(entry["date"])) if "date" in entry else None
            weekday = entry.get("weekday")
            if (day is None) == (weekday is None) or (weekday is not None and (type(weekday) is not int or not 0 <= weekday <= 6)):
                raise ValueError("Each maintenance window requires either date or weekday (0..6)")
            start = parse_clock(entry.get("start", "00:00"))
            end = parse_clock(entry.get("end", "24:00"))
            if start == DAY_MINUTES or start == end:
                raise ValueError("Maintenance start must be before 24:00 and differ from end")
            if end < start:
                end += DAY_MINUTES
            blocked.append(MaintenanceWindow(day=day, weekday=weekday, start=start, end=end))

        tz_name = str(data.get("timezone", "UTC"))
        return cls(enabled=enabled, tz=ZoneInfo(tz_name), warm=warm, opens=opens, closes=closes, days=days, maintenance=tuple(blocked))

    @classmethod
    def from_policy(
        cls,
        *,
        tz_name: str,
        service_start: str,
        service_end: str,
        warmup_minutes_before: int = 10,
        days_off: tuple[str, ...] | list[str] = (),
        maintenance: tuple[MaintenanceWindow, ...] = (),
    ) -> "Schedule":
        opens = parse_clock(service_start)
        closes = parse_clock(service_end)
        warm = max(0, opens - max(0, int(warmup_minutes_before)))
        days = weekday_names_to_ints(days_off) or frozenset(range(7))
        return cls(
            enabled=True,
            tz=ZoneInfo(tz_name),
            warm=warm,
            opens=opens,
            closes=closes,
            days=days,
            maintenance=maintenance,
        )

    @property
    def label(self) -> str:
        if not self.enabled:
            return f"24/7 ({self.tz.key})"
        return f"{self.opens // 60:02d}:{self.opens % 60:02d}-{self.closes // 60:02d}:{self.closes % 60:02d} {self.tz.key}"

    def allows(self, now: datetime, *, warmup: bool = False, margin_seconds: int = 0) -> bool:
        """Return True when the infrastructure window is active (or warming) at 'now'."""
        local = now.astimezone(self.tz)
        today = local.date()
        minute = local.hour * 60 + local.minute + (local.second + local.microsecond / 1_000_000) / 60
        until = minute + margin_seconds / 60

        if self.enabled:
            start = self.warm if warmup else self.opens
            close = self.closes + (DAY_MINUTES if self.closes < self.opens else 0)
            weekday = today.weekday()
            in_span = any(
                (weekday + offset) % 7 in self.days
                and start + offset * DAY_MINUTES <= minute < close + offset * DAY_MINUTES
                and until <= close + offset * DAY_MINUTES
                for offset in (-1, 0)
            )
            if not in_span:
                return False

        for offset in (-1, 0, 1):
            day = today + timedelta(days=offset)
            shift = offset * DAY_MINUTES
            for window in self.maintenance:
                matches = (window.day is not None and day == window.day) or (
                    window.weekday is not None and day.weekday() == window.weekday
                )
                if matches and minute < window.end + shift and (minute >= window.start + shift or until > window.start + shift):
                    return False

        return True
