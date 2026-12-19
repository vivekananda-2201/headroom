"""Hot-reloading runtime policy (schedule, days-off, holidays, scaling, pacing, force mode)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Config
from .leases import parse_iso, utc_now
from .pacing import GlobalPacer
from .schedule import DAY_MINUTES, DAY_NAMES, Schedule, parse_clock
from .store import StateStore

POLICY_KV_KEY = "runtime_policy"
IST = ZoneInfo("Asia/Kolkata")
VALID_MODES = frozenset({"off_hours", "full_shutdown"})
VALID_FORCE_MODES = frozenset({"force_in_service", "force_off_hours", "force_full_shutdown"})


def _fmt_clock(minutes: int) -> str:
    if minutes >= DAY_MINUTES:
        return "24:00"
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _require_clock_str(raw: Any, field: str, *, allow_24: bool = False) -> str:
    text = str(raw if raw is not None else "").strip()
    mins = parse_clock(text)
    if not allow_24 and mins >= DAY_MINUTES:
        raise ValueError(f"'{field}' must be before 24:00")
    return _fmt_clock(mins)


@dataclass(frozen=True)
class HolidayEntry:
    date: str
    name: str
    mode: str  # "off_hours" | "full_shutdown"

    def to_dict(self) -> dict[str, str]:
        return {"date": self.date, "name": self.name, "mode": self.mode}


@dataclass(frozen=True)
class ScalingOverride:
    manage_power: bool
    min_warm_nodes: int
    off_hours_min_warm_nodes: int
    reserved_inbound_slots: int
    idle_minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "manage_power": self.manage_power,
            "min_warm_nodes": self.min_warm_nodes,
            "off_hours_min_warm_nodes": self.off_hours_min_warm_nodes,
            "reserved_inbound_slots": self.reserved_inbound_slots,
            "idle_minutes": self.idle_minutes,
        }


@dataclass(frozen=True)
class PacingOverride:
    vobiz_max_cps: float
    vobiz_max_concurrent_calls: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "vobiz_max_cps": self.vobiz_max_cps,
            "vobiz_max_concurrent_calls": self.vobiz_max_concurrent_calls,
        }


@dataclass(frozen=True)
class RuntimePolicy:
    timezone: str
    service_start: str
    service_end: str
    warmup_minutes_before: int
    days_off: tuple[str, ...]
    days_off_mode: str
    block_outbound_on_holiday: bool
    holidays: tuple[HolidayEntry, ...]
    scaling: ScalingOverride
    pacing: PacingOverride
    force_mode: str | None
    force_mode_expires_at: str | None

    @classmethod
    def defaults_from_config(cls, config: Config) -> "RuntimePolicy":
        """Derive defaults strictly from config.yaml (Guard 1: days_off=[] if all 7 weekdays open)."""
        sched = config.schedule
        days_off = tuple(DAY_NAMES[d] for d in range(7) if d not in sched.days)
        return cls(
            timezone=sched.tz.key,
            service_start=_fmt_clock(sched.opens),
            service_end=_fmt_clock(sched.closes),
            warmup_minutes_before=max(0, sched.opens - sched.warm),
            days_off=days_off,
            days_off_mode="off_hours",
            block_outbound_on_holiday=True,
            holidays=(),
            scaling=ScalingOverride(
                manage_power=bool(config.server.manage_power),
                min_warm_nodes=int(config.scaling.min_warm_nodes),
                off_hours_min_warm_nodes=int(config.scaling.off_hours_min_warm_nodes),
                reserved_inbound_slots=int(config.scaling.reserved_inbound_slots),
                idle_minutes=int(config.scaling.idle_minutes),
            ),
            pacing=PacingOverride(
                vobiz_max_cps=float(config.telephony.vobiz_max_cps),
                vobiz_max_concurrent_calls=int(config.telephony.vobiz_max_concurrent_calls),
            ),
            force_mode=None,
            force_mode_expires_at=None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "timezone": self.timezone,
            "service_start": self.service_start,
            "service_end": self.service_end,
            "warmup_minutes_before": self.warmup_minutes_before,
            "days_off": list(self.days_off),
            "days_off_mode": self.days_off_mode,
            "block_outbound_on_holiday": self.block_outbound_on_holiday,
            "holidays": [h.to_dict() for h in self.holidays],
            "scaling": self.scaling.to_dict(),
            "pacing": self.pacing.to_dict(),
            "force_mode": self.force_mode,
            "force_mode_expires_at": self.force_mode_expires_at,
        }

    def schedule_label(self) -> str:
        return f"{self.service_start}-{self.service_end} {self.timezone}"

    def to_schedule(self, *, base_maintenance: tuple[Any, ...] = ()) -> Schedule:
        return Schedule.from_policy(
            tz_name=self.timezone,
            service_start=self.service_start,
            service_end=self.service_end,
            warmup_minutes_before=self.warmup_minutes_before,
            days_off=self.days_off,
            maintenance=base_maintenance,
        )


@dataclass(frozen=True)
class PolicyState:
    current_mode: str  # "in_service" | "warmup" | "off_hours" | "full_shutdown"
    reason: str  # "schedule" | "day_off" | "holiday" | "force_mode"
    active_holiday_name: str
    effective_min_warm_nodes: int
    manage_power: bool
    reserved_inbound_slots: int
    idle_minutes: int
    outbound_allowed: bool
    outbound_block_reason: str
    next_transition_at_ist: str | None
    schedule_label: str

    @property
    def in_service(self) -> bool:
        return self.current_mode in ("in_service", "warmup")

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_mode": self.current_mode,
            "in_service": self.in_service,
            "reason": self.reason,
            "active_holiday_name": self.active_holiday_name or None,
            "effective_min_warm_nodes": self.effective_min_warm_nodes,
            "manage_power": self.manage_power,
            "reserved_inbound_slots": self.reserved_inbound_slots,
            "idle_minutes": self.idle_minutes,
            "outbound_allowed": self.outbound_allowed,
            "outbound_block_reason": self.outbound_block_reason or None,
            "next_transition_at_ist": self.next_transition_at_ist,
            "schedule_label": self.schedule_label,
        }


def validate_policy_payload(
    raw: dict[str, Any],
    *,
    defaults: RuntimePolicy,
    total_capacity: int = 0,
) -> RuntimePolicy:
    """Merge and strictly validate a runtime_policy override payload."""
    if not isinstance(raw, dict):
        raise ValueError("Policy payload must be a JSON object")

    tz_name = str(raw.get("timezone", defaults.timezone)).strip()
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid timezone: {tz_name!r}") from exc

    service_start = _require_clock_str(raw.get("service_start", defaults.service_start), "service_start", allow_24=False)
    service_end = _require_clock_str(raw.get("service_end", defaults.service_end), "service_end", allow_24=True)
    if parse_clock(service_start) == parse_clock(service_end):
        raise ValueError("'service_start' and 'service_end' must differ")

    warmup_raw = raw.get("warmup_minutes_before", defaults.warmup_minutes_before)
    if type(warmup_raw) is not int or not 0 <= warmup_raw <= 180:
        raise ValueError("'warmup_minutes_before' must be an integer between 0 and 180")

    raw_days_off = raw.get("days_off", list(defaults.days_off))
    if not isinstance(raw_days_off, list):
        raise ValueError("'days_off' must be a list of weekday names")
    seen_days: list[str] = []
    for item in raw_days_off:
        d = str(item or "").strip().lower()[:3]
        if d not in DAY_NAMES:
            raise ValueError(f"Invalid weekday in 'days_off': {item!r}")
        if d not in seen_days:
            seen_days.append(d)

    days_off_mode = str(raw.get("days_off_mode", defaults.days_off_mode)).strip().lower()
    if days_off_mode not in VALID_MODES:
        raise ValueError("'days_off_mode' must be 'off_hours' or 'full_shutdown'")

    block_out = raw.get("block_outbound_on_holiday", defaults.block_outbound_on_holiday)
    if type(block_out) is not bool:
        raise ValueError("'block_outbound_on_holiday' must be a boolean")

    raw_holidays = raw.get("holidays", [h.to_dict() for h in defaults.holidays])
    if not isinstance(raw_holidays, list):
        raise ValueError("'holidays' must be a list")
    holidays_by_date: dict[str, HolidayEntry] = {}
    for entry in raw_holidays:
        if not isinstance(entry, dict):
            raise ValueError("Each holiday entry must be an object")
        d_str = str(entry.get("date") or "").strip()
        try:
            date.fromisoformat(d_str)
        except ValueError as exc:
            raise ValueError(f"Holiday date must use YYYY-MM-DD: {d_str!r}") from exc
        if len(d_str) != 10:
            raise ValueError(f"Holiday date must use YYYY-MM-DD: {d_str!r}")
        name = str(entry.get("name") or "").strip()
        if not name or len(name) > 80:
            raise ValueError("Holiday name must be 1..80 characters")
        mode = str(entry.get("mode") or "off_hours").strip().lower()
        if mode not in VALID_MODES:
            raise ValueError("Holiday mode must be 'off_hours' or 'full_shutdown'")
        holidays_by_date[d_str] = HolidayEntry(date=d_str, name=name, mode=mode)
    holidays = tuple(sorted(holidays_by_date.values(), key=lambda h: h.date))

    raw_scaling = raw.get("scaling") if isinstance(raw.get("scaling"), dict) else {}
    manage_power = raw_scaling.get("manage_power", defaults.scaling.manage_power)
    if type(manage_power) is not bool:
        raise ValueError("'scaling.manage_power' must be a boolean")
    min_warm = raw_scaling.get("min_warm_nodes", defaults.scaling.min_warm_nodes)
    off_warm = raw_scaling.get("off_hours_min_warm_nodes", defaults.scaling.off_hours_min_warm_nodes)
    reserved_in = raw_scaling.get("reserved_inbound_slots", defaults.scaling.reserved_inbound_slots)
    idle_min = raw_scaling.get("idle_minutes", defaults.scaling.idle_minutes)
    for field, val in (
        ("scaling.min_warm_nodes", min_warm),
        ("scaling.off_hours_min_warm_nodes", off_warm),
        ("scaling.reserved_inbound_slots", reserved_in),
        ("scaling.idle_minutes", idle_min),
    ):
        if type(val) is not int or val < 0:
            raise ValueError(f"'{field}' must be a non-negative integer")
    if total_capacity > 0 and reserved_in > total_capacity:
        raise ValueError(f"'scaling.reserved_inbound_slots' ({reserved_in}) cannot exceed total capacity ({total_capacity})")

    raw_pacing = raw.get("pacing") if isinstance(raw.get("pacing"), dict) else {}
    raw_cps = raw_pacing.get("vobiz_max_cps", defaults.pacing.vobiz_max_cps)
    if type(raw_cps) not in (int, float) or type(raw_cps) is bool or not (0.1 <= float(raw_cps) <= 50.0):
        raise ValueError("'pacing.vobiz_max_cps' must be between 0.1 and 50.0")
    raw_conc = raw_pacing.get("vobiz_max_concurrent_calls", defaults.pacing.vobiz_max_concurrent_calls)
    if type(raw_conc) is not int or not (1 <= raw_conc <= 500):
        raise ValueError("'pacing.vobiz_max_concurrent_calls' must be an integer between 1 and 500")

    raw_force = raw.get("force_mode", defaults.force_mode)
    if raw_force in ("", None, "auto"):
        force_mode: str | None = None
    else:
        force_mode = str(raw_force).strip().lower()
        if force_mode not in VALID_FORCE_MODES:
            raise ValueError("'force_mode' must be null, 'force_in_service', 'force_off_hours', or 'force_full_shutdown'")

    raw_exp = raw.get("force_mode_expires_at", defaults.force_mode_expires_at)
    force_exp: str | None = None
    if force_mode is not None and raw_exp not in (None, ""):
        parsed_exp = parse_iso(str(raw_exp))
        if parsed_exp is None:
            raise ValueError("'force_mode_expires_at' must be a valid ISO-8601 timestamp")
        force_exp = parsed_exp.astimezone(timezone.utc).isoformat()

    return RuntimePolicy(
        timezone=tz_name,
        service_start=service_start,
        service_end=service_end,
        warmup_minutes_before=warmup_raw,
        days_off=tuple(seen_days),
        days_off_mode=days_off_mode,
        block_outbound_on_holiday=block_out,
        holidays=holidays,
        scaling=ScalingOverride(
            manage_power=manage_power,
            min_warm_nodes=min_warm,
            off_hours_min_warm_nodes=off_warm,
            reserved_inbound_slots=reserved_in,
            idle_minutes=idle_min,
        ),
        pacing=PacingOverride(
            vobiz_max_cps=float(raw_cps),
            vobiz_max_concurrent_calls=raw_conc,
        ),
        force_mode=force_mode,
        force_mode_expires_at=force_exp,
    )


def _evaluate_core(
    policy: RuntimePolicy,
    now: datetime,
    *,
    base_maintenance: tuple[Any, ...] = (),
) -> tuple[str, str, str, int, bool, str]:
    """Return (current_mode, reason, holiday_name, min_warm, outbound_allowed, outbound_block_reason)."""
    if policy.force_mode is not None:
        exp_dt = parse_iso(policy.force_mode_expires_at)
        if exp_dt is None or now < exp_dt:
            if policy.force_mode == "force_in_service":
                return "in_service", "force_mode", "", policy.scaling.min_warm_nodes, True, ""
            if policy.force_mode == "force_full_shutdown":
                return "full_shutdown", "force_mode", "", 0, False, "holiday_shutdown"
            allow_out = not policy.block_outbound_on_holiday
            return (
                "off_hours",
                "force_mode",
                "",
                policy.scaling.off_hours_min_warm_nodes,
                allow_out,
                "" if allow_out else "holiday_off_hours",
            )

    tz = ZoneInfo(policy.timezone)
    local = now.astimezone(tz)
    date_str = local.date().isoformat()

    holiday_map = {h.date: h for h in policy.holidays}
    holiday = holiday_map.get(date_str)
    if holiday is not None:
        if holiday.mode == "full_shutdown":
            return "full_shutdown", "holiday", holiday.name, 0, False, "holiday_shutdown"
        allow_out = not policy.block_outbound_on_holiday
        return (
            "off_hours",
            "holiday",
            holiday.name,
            policy.scaling.off_hours_min_warm_nodes,
            allow_out,
            "" if allow_out else "holiday_off_hours",
        )

    day_key = DAY_NAMES[local.weekday()]
    if day_key in policy.days_off:
        if policy.days_off_mode == "full_shutdown":
            return "full_shutdown", "day_off", "", 0, False, "holiday_shutdown"
        allow_out = not policy.block_outbound_on_holiday
        return (
            "off_hours",
            "day_off",
            "",
            policy.scaling.off_hours_min_warm_nodes,
            allow_out,
            "" if allow_out else "holiday_off_hours",
        )

    sched = policy.to_schedule(base_maintenance=base_maintenance)
    if sched.allows(now, warmup=False):
        return "in_service", "schedule", "", policy.scaling.min_warm_nodes, True, ""
    if sched.allows(now, warmup=True):
        return "warmup", "schedule", "", policy.scaling.min_warm_nodes, False, "trai_window_closed"
    return "off_hours", "schedule", "", policy.scaling.off_hours_min_warm_nodes, False, "trai_window_closed"


def _compute_next_transition(
    policy: RuntimePolicy,
    now: datetime,
    current_mode: str,
    *,
    base_maintenance: tuple[Any, ...] = (),
) -> str | None:
    tz = ZoneInfo(policy.timezone)
    local_now = now.astimezone(tz)
    opens_m = parse_clock(policy.service_start)
    closes_m = parse_clock(policy.service_end)
    warm_m = max(0, opens_m - policy.warmup_minutes_before)

    candidates: set[datetime] = set()
    exp_dt = parse_iso(policy.force_mode_expires_at)
    if policy.force_mode is not None and exp_dt is not None and exp_dt > now:
        candidates.add(exp_dt)

    for offset in range(9):
        day = local_now.date() + timedelta(days=offset)
        for minute in {0, warm_m, opens_m, closes_m % DAY_MINUTES}:
            dt = datetime.combine(day, time(minute // 60, minute % 60), tzinfo=tz)
            if dt > now:
                candidates.add(dt)

    for cand in sorted(candidates):
        next_mode, *_ = _evaluate_core(policy, cand, base_maintenance=base_maintenance)
        if next_mode != current_mode:
            return cand.astimezone(IST).isoformat()
    return None


def evaluate_policy(
    policy: RuntimePolicy,
    now: datetime,
    *,
    base_maintenance: tuple[Any, ...] = (),
) -> PolicyState:
    current_mode, reason, holiday_name, min_warm, out_ok, out_reason = _evaluate_core(
        policy, now, base_maintenance=base_maintenance
    )
    next_tr = _compute_next_transition(policy, now, current_mode, base_maintenance=base_maintenance)
    return PolicyState(
        current_mode=current_mode,
        reason=reason,
        active_holiday_name=holiday_name,
        effective_min_warm_nodes=min_warm,
        manage_power=policy.scaling.manage_power,
        reserved_inbound_slots=policy.scaling.reserved_inbound_slots,
        idle_minutes=policy.scaling.idle_minutes,
        outbound_allowed=out_ok,
        outbound_block_reason=out_reason,
        next_transition_at_ist=next_tr,
        schedule_label=policy.schedule_label(),
    )


class RuntimePolicyManager:
    """SQLite-backed hot-reloading policy layered cleanly over config.yaml defaults."""

    def __init__(
        self,
        config: Config,
        store: StateStore,
        *,
        pacer: GlobalPacer | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.pacer = pacer
        self.defaults = RuntimePolicy.defaults_from_config(config)
        self._current: RuntimePolicy = self.defaults

    @property
    def current(self) -> RuntimePolicy:
        return self._current

    def attach_pacer(self, pacer: GlobalPacer) -> None:
        self.pacer = pacer
        pacer.update_limits(
            max_cps=self._current.pacing.vobiz_max_cps,
            max_concurrent=self._current.pacing.vobiz_max_concurrent_calls,
        )

    def refresh(self) -> RuntimePolicy:
        """Reload persisted override from headroom_kv without restarting headroom.service."""
        stored = self.store.get_kv(POLICY_KV_KEY)
        if isinstance(stored, dict):
            try:
                self._current = validate_policy_payload(stored, defaults=self.defaults, total_capacity=0)
            except ValueError:
                self._current = self.defaults
        else:
            self._current = self.defaults
        if self.pacer is not None:
            self.pacer.update_limits(
                max_cps=self._current.pacing.vobiz_max_cps,
                max_concurrent=self._current.pacing.vobiz_max_concurrent_calls,
            )
        return self._current

    def update(self, payload: dict[str, Any], *, total_capacity: int = 0, now: datetime | None = None) -> tuple[RuntimePolicy, PolicyState]:
        """Validate, persist into headroom_kv['runtime_policy'], and hot-apply live pacer limits."""
        current_now = now or utc_now()
        merged = validate_policy_payload(payload, defaults=self.defaults, total_capacity=total_capacity)
        self.store.set_kv(POLICY_KV_KEY, merged.to_dict(), current_now)
        self._current = merged
        if self.pacer is not None:
            self.pacer.update_limits(
                max_cps=merged.pacing.vobiz_max_cps,
                max_concurrent=merged.pacing.vobiz_max_concurrent_calls,
            )
        return merged, self.evaluate(current_now)

    def evaluate(self, now: datetime | None = None) -> PolicyState:
        return evaluate_policy(
            self._current,
            now or utc_now(),
            base_maintenance=self.config.schedule.maintenance,
        )
