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
VALID_MAINT_MODES = frozenset({"drain_only", "off_hours", "full_shutdown"})
VALID_FORCE_MODES = frozenset({"force_in_service", "force_off_hours", "force_full_shutdown"})
VALID_CALLER_ID_STRATEGIES = frozenset({"least_used", "round_robin", "sticky_tenant"})
VALID_BUDGET_MODES = frozenset({"warn", "block"})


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
class MaintenanceWindow:
    id: str
    label: str
    start_iso: str
    end_iso: str
    mode: str  # "drain_only" | "off_hours" | "full_shutdown"

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "label": self.label,
            "start_iso": self.start_iso,
            "end_iso": self.end_iso,
            "mode": self.mode,
        }


@dataclass(frozen=True)
class KillSwitches:
    pause_outbound: bool = False
    pause_inbound: bool = False
    maintenance_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pause_outbound": self.pause_outbound,
            "pause_inbound": self.pause_inbound,
            "maintenance_message": self.maintenance_message,
        }


@dataclass(frozen=True)
class VobizXmlConfig:
    language: str = "en-IN"
    off_hours_message: str = "Thank you for calling. We are currently outside calling hours. Please call back shortly."
    full_capacity_message: str = "All our lines are currently busy. We will call you back shortly."
    unconfigured_message: str = "This number is currently not accepting incoming calls."
    maintenance_message: str = "Our voice service is undergoing brief maintenance. Please call back shortly."

    def to_dict(self) -> dict[str, str]:
        return {
            "language": self.language,
            "off_hours_message": self.off_hours_message,
            "full_capacity_message": self.full_capacity_message,
            "unconfigured_message": self.unconfigured_message,
            "maintenance_message": self.maintenance_message,
        }


@dataclass(frozen=True)
class GovernanceConfig:
    read_only_safe_lock: bool = False
    global_daily_budget_inr: float | None = None
    global_monthly_budget_inr: float | None = None
    budget_mode: str = "warn"

    def to_dict(self) -> dict[str, Any]:
        return {
            "read_only_safe_lock": self.read_only_safe_lock,
            "global_daily_budget_inr": self.global_daily_budget_inr,
            "global_monthly_budget_inr": self.global_monthly_budget_inr,
            "budget_mode": self.budget_mode,
        }


@dataclass(frozen=True)
class ScalingOverride:
    manage_power: bool
    min_warm_nodes: int
    off_hours_min_warm_nodes: int
    reserved_inbound_slots: int
    idle_minutes: int
    allow_off_hours_wake: bool = True
    cooldown_minutes: int = 10
    boot_timeout_seconds: int = 150
    tick_seconds: float = 2.0
    request_timeout_seconds: float = 5.0
    default_lease_ttl_seconds: int = 600
    default_provisional_ttl_seconds: int = 25
    max_lease_lifetime_seconds: int = 3600
    retry_after_seconds: int = 15

    def to_dict(self) -> dict[str, Any]:
        return {
            "manage_power": self.manage_power,
            "min_warm_nodes": self.min_warm_nodes,
            "off_hours_min_warm_nodes": self.off_hours_min_warm_nodes,
            "reserved_inbound_slots": self.reserved_inbound_slots,
            "idle_minutes": self.idle_minutes,
            "allow_off_hours_wake": self.allow_off_hours_wake,
            "cooldown_minutes": self.cooldown_minutes,
            "boot_timeout_seconds": self.boot_timeout_seconds,
            "tick_seconds": self.tick_seconds,
            "request_timeout_seconds": self.request_timeout_seconds,
            "default_lease_ttl_seconds": self.default_lease_ttl_seconds,
            "default_provisional_ttl_seconds": self.default_provisional_ttl_seconds,
            "max_lease_lifetime_seconds": self.max_lease_lifetime_seconds,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass(frozen=True)
class PacingOverride:
    vobiz_max_cps: float
    vobiz_max_concurrent_calls: int
    default_max_call_seconds: int = 600
    outbound_ringing_timeout_seconds: int = 45
    inbound_reserved_cps: float = 0.0
    caller_id_strategy: str = "least_used"

    def to_dict(self) -> dict[str, Any]:
        return {
            "vobiz_max_cps": self.vobiz_max_cps,
            "vobiz_max_concurrent_calls": self.vobiz_max_concurrent_calls,
            "default_max_call_seconds": self.default_max_call_seconds,
            "outbound_ringing_timeout_seconds": self.outbound_ringing_timeout_seconds,
            "inbound_reserved_cps": self.inbound_reserved_cps,
            "caller_id_strategy": self.caller_id_strategy,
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
    maintenance_windows: tuple[MaintenanceWindow, ...] = ()
    kill_switches: KillSwitches = KillSwitches()
    vobiz_xml: VobizXmlConfig = VobizXmlConfig()
    governance: GovernanceConfig = GovernanceConfig()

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
                allow_off_hours_wake=bool(config.scaling.allow_off_hours_wake),
                cooldown_minutes=int(config.scaling.cooldown_minutes),
                boot_timeout_seconds=int(config.scaling.boot_timeout_seconds),
                tick_seconds=float(config.server.tick_seconds),
                request_timeout_seconds=float(config.server.request_timeout_seconds),
                default_lease_ttl_seconds=int(config.scaling.default_lease_ttl_seconds),
                default_provisional_ttl_seconds=int(config.scaling.default_provisional_ttl_seconds),
                max_lease_lifetime_seconds=int(config.scaling.max_lease_lifetime_seconds),
                retry_after_seconds=int(config.scaling.retry_after_seconds),
            ),
            pacing=PacingOverride(
                vobiz_max_cps=float(config.telephony.vobiz_max_cps),
                vobiz_max_concurrent_calls=int(config.telephony.vobiz_max_concurrent_calls),
                default_max_call_seconds=int(config.platform.default_max_call_seconds),
                outbound_ringing_timeout_seconds=45,
                inbound_reserved_cps=0.0,
                caller_id_strategy="least_used",
            ),
            force_mode=None,
            force_mode_expires_at=None,
            maintenance_windows=(),
            kill_switches=KillSwitches(),
            vobiz_xml=VobizXmlConfig(),
            governance=GovernanceConfig(),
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
            "maintenance_windows": [m.to_dict() for m in self.maintenance_windows],
            "kill_switches": self.kill_switches.to_dict(),
            "vobiz_xml": self.vobiz_xml.to_dict(),
            "governance": self.governance.to_dict(),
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
    allow_off_wake = raw_scaling.get("allow_off_hours_wake", defaults.scaling.allow_off_hours_wake)
    if type(allow_off_wake) is not bool:
        raise ValueError("'scaling.allow_off_hours_wake' must be a boolean")
    min_warm = raw_scaling.get("min_warm_nodes", defaults.scaling.min_warm_nodes)
    off_warm = raw_scaling.get("off_hours_min_warm_nodes", defaults.scaling.off_hours_min_warm_nodes)
    reserved_in = raw_scaling.get("reserved_inbound_slots", defaults.scaling.reserved_inbound_slots)
    idle_min = raw_scaling.get("idle_minutes", defaults.scaling.idle_minutes)
    cooldown_min = raw_scaling.get("cooldown_minutes", defaults.scaling.cooldown_minutes)
    boot_timeout = raw_scaling.get("boot_timeout_seconds", defaults.scaling.boot_timeout_seconds)
    def_lease_ttl = raw_scaling.get("default_lease_ttl_seconds", defaults.scaling.default_lease_ttl_seconds)
    def_prov_ttl = raw_scaling.get("default_provisional_ttl_seconds", defaults.scaling.default_provisional_ttl_seconds)
    max_lease_life = raw_scaling.get("max_lease_lifetime_seconds", defaults.scaling.max_lease_lifetime_seconds)
    retry_after_s = raw_scaling.get("retry_after_seconds", defaults.scaling.retry_after_seconds)
    for field, val in (
        ("scaling.min_warm_nodes", min_warm),
        ("scaling.off_hours_min_warm_nodes", off_warm),
        ("scaling.reserved_inbound_slots", reserved_in),
        ("scaling.idle_minutes", idle_min),
        ("scaling.cooldown_minutes", cooldown_min),
        ("scaling.boot_timeout_seconds", boot_timeout),
        ("scaling.default_lease_ttl_seconds", def_lease_ttl),
        ("scaling.default_provisional_ttl_seconds", def_prov_ttl),
        ("scaling.max_lease_lifetime_seconds", max_lease_life),
        ("scaling.retry_after_seconds", retry_after_s),
    ):
        if type(val) is not int or val < 0:
            raise ValueError(f"'{field}' must be a non-negative integer")
    if boot_timeout < 10 or def_lease_ttl < 10 or def_prov_ttl < 5 or max_lease_life < def_lease_ttl or retry_after_s < 1:
        raise ValueError("Invalid lease/boot timing bounds in 'scaling'")
    raw_tick = raw_scaling.get("tick_seconds", defaults.scaling.tick_seconds)
    if type(raw_tick) not in (int, float) or type(raw_tick) is bool or not (0.5 <= float(raw_tick) <= 30.0):
        raise ValueError("'scaling.tick_seconds' must be between 0.5 and 30.0")
    raw_req_to = raw_scaling.get("request_timeout_seconds", defaults.scaling.request_timeout_seconds)
    if type(raw_req_to) not in (int, float) or type(raw_req_to) is bool or not (1.0 <= float(raw_req_to) <= 60.0):
        raise ValueError("'scaling.request_timeout_seconds' must be between 1.0 and 60.0")
    if total_capacity > 0 and reserved_in > total_capacity:
        raise ValueError(f"'scaling.reserved_inbound_slots' ({reserved_in}) cannot exceed total capacity ({total_capacity})")

    raw_pacing = raw.get("pacing") if isinstance(raw.get("pacing"), dict) else {}
    raw_cps = raw_pacing.get("vobiz_max_cps", defaults.pacing.vobiz_max_cps)
    if type(raw_cps) not in (int, float) or type(raw_cps) is bool or not (0.1 <= float(raw_cps) <= 50.0):
        raise ValueError("'pacing.vobiz_max_cps' must be between 0.1 and 50.0")
    raw_conc = raw_pacing.get("vobiz_max_concurrent_calls", defaults.pacing.vobiz_max_concurrent_calls)
    if type(raw_conc) is not int or not (1 <= raw_conc <= 500):
        raise ValueError("'pacing.vobiz_max_concurrent_calls' must be an integer between 1 and 500")
    def_max_call = raw_pacing.get("default_max_call_seconds", defaults.pacing.default_max_call_seconds)
    if type(def_max_call) is not int or not (30 <= def_max_call <= 7200):
        raise ValueError("'pacing.default_max_call_seconds' must be between 30 and 7200")
    ring_timeout = raw_pacing.get("outbound_ringing_timeout_seconds", defaults.pacing.outbound_ringing_timeout_seconds)
    if type(ring_timeout) is not int or not (10 <= ring_timeout <= 120):
        raise ValueError("'pacing.outbound_ringing_timeout_seconds' must be between 10 and 120")
    raw_in_cps = raw_pacing.get("inbound_reserved_cps", defaults.pacing.inbound_reserved_cps)
    if type(raw_in_cps) not in (int, float) or type(raw_in_cps) is bool or not (0.0 <= float(raw_in_cps) <= float(raw_cps)):
        raise ValueError("'pacing.inbound_reserved_cps' must be between 0 and vobiz_max_cps")
    cid_strategy = str(raw_pacing.get("caller_id_strategy", defaults.pacing.caller_id_strategy)).strip().lower()
    if cid_strategy not in VALID_CALLER_ID_STRATEGIES:
        raise ValueError("'pacing.caller_id_strategy' must be 'least_used', 'round_robin', or 'sticky_tenant'")

    raw_maint = raw.get("maintenance_windows", [m.to_dict() for m in defaults.maintenance_windows])
    if not isinstance(raw_maint, list):
        raise ValueError("'maintenance_windows' must be a list")
    maint_list: list[MaintenanceWindow] = []
    for entry in raw_maint:
        if not isinstance(entry, dict):
            raise ValueError("Each maintenance window must be an object")
        mid = str(entry.get("id") or "").strip()[:64]
        label = str(entry.get("label") or "").strip()[:80]
        if not mid or not label:
            raise ValueError("Maintenance window requires non-empty 'id' and 'label'")
        s_dt = parse_iso(str(entry.get("start_iso") or ""))
        e_dt = parse_iso(str(entry.get("end_iso") or ""))
        if s_dt is None or e_dt is None or e_dt <= s_dt:
            raise ValueError(f"Maintenance window {mid!r} requires valid start_iso < end_iso")
        mode = str(entry.get("mode") or "off_hours").strip().lower()
        if mode not in VALID_MAINT_MODES:
            raise ValueError("Maintenance mode must be 'drain_only', 'off_hours', or 'full_shutdown'")
        maint_list.append(
            MaintenanceWindow(
                id=mid,
                label=label,
                start_iso=s_dt.astimezone(timezone.utc).isoformat(),
                end_iso=e_dt.astimezone(timezone.utc).isoformat(),
                mode=mode,
            )
        )
    maint_windows = tuple(sorted(maint_list, key=lambda m: m.start_iso))

    raw_ks = raw.get("kill_switches") if isinstance(raw.get("kill_switches"), dict) else {}
    pause_out = raw_ks.get("pause_outbound", defaults.kill_switches.pause_outbound)
    pause_in = raw_ks.get("pause_inbound", defaults.kill_switches.pause_inbound)
    if type(pause_out) is not bool or type(pause_in) is not bool:
        raise ValueError("'kill_switches.pause_outbound' and 'pause_inbound' must be booleans")
    ks_msg = str(raw_ks.get("maintenance_message", defaults.kill_switches.maintenance_message) or "").strip()[:240]
    kill_switches = KillSwitches(pause_outbound=pause_out, pause_inbound=pause_in, maintenance_message=ks_msg)

    raw_xml = raw.get("vobiz_xml") if isinstance(raw.get("vobiz_xml"), dict) else {}
    vobiz_xml = VobizXmlConfig(
        language=str(raw_xml.get("language", defaults.vobiz_xml.language) or "en-IN").strip()[:16],
        off_hours_message=str(raw_xml.get("off_hours_message", defaults.vobiz_xml.off_hours_message) or "").strip()[:240]
        or defaults.vobiz_xml.off_hours_message,
        full_capacity_message=str(raw_xml.get("full_capacity_message", defaults.vobiz_xml.full_capacity_message) or "").strip()[:240]
        or defaults.vobiz_xml.full_capacity_message,
        unconfigured_message=str(raw_xml.get("unconfigured_message", defaults.vobiz_xml.unconfigured_message) or "").strip()[:240]
        or defaults.vobiz_xml.unconfigured_message,
        maintenance_message=str(raw_xml.get("maintenance_message", defaults.vobiz_xml.maintenance_message) or "").strip()[:240]
        or defaults.vobiz_xml.maintenance_message,
    )

    raw_gov = raw.get("governance") if isinstance(raw.get("governance"), dict) else {}
    safe_lock = raw_gov.get("read_only_safe_lock", defaults.governance.read_only_safe_lock)
    if type(safe_lock) is not bool:
        raise ValueError("'governance.read_only_safe_lock' must be a boolean")
    g_daily = raw_gov.get("global_daily_budget_inr", defaults.governance.global_daily_budget_inr)
    if g_daily not in (None, ""):
        if type(g_daily) not in (int, float) or type(g_daily) is bool or float(g_daily) < 0:
            raise ValueError("'governance.global_daily_budget_inr' must be a non-negative number or null")
        g_daily = float(g_daily)
    else:
        g_daily = None
    g_monthly = raw_gov.get("global_monthly_budget_inr", defaults.governance.global_monthly_budget_inr)
    if g_monthly not in (None, ""):
        if type(g_monthly) not in (int, float) or type(g_monthly) is bool or float(g_monthly) < 0:
            raise ValueError("'governance.global_monthly_budget_inr' must be a non-negative number or null")
        g_monthly = float(g_monthly)
    else:
        g_monthly = None
    b_mode = str(raw_gov.get("budget_mode", defaults.governance.budget_mode) or "warn").strip().lower()
    if b_mode not in VALID_BUDGET_MODES:
        raise ValueError("'governance.budget_mode' must be 'warn' or 'block'")
    governance = GovernanceConfig(
        read_only_safe_lock=safe_lock,
        global_daily_budget_inr=g_daily,
        global_monthly_budget_inr=g_monthly,
        budget_mode=b_mode,
    )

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
            allow_off_hours_wake=allow_off_wake,
            cooldown_minutes=cooldown_min,
            boot_timeout_seconds=boot_timeout,
            tick_seconds=float(raw_tick),
            request_timeout_seconds=float(raw_req_to),
            default_lease_ttl_seconds=def_lease_ttl,
            default_provisional_ttl_seconds=def_prov_ttl,
            max_lease_lifetime_seconds=max_lease_life,
            retry_after_seconds=retry_after_s,
        ),
        pacing=PacingOverride(
            vobiz_max_cps=float(raw_cps),
            vobiz_max_concurrent_calls=raw_conc,
            default_max_call_seconds=def_max_call,
            outbound_ringing_timeout_seconds=ring_timeout,
            inbound_reserved_cps=float(raw_in_cps),
            caller_id_strategy=cid_strategy,
        ),
        force_mode=force_mode,
        force_mode_expires_at=force_exp,
        maintenance_windows=maint_windows,
        kill_switches=kill_switches,
        vobiz_xml=vobiz_xml,
        governance=governance,
    )


def _evaluate_core(
    policy: RuntimePolicy,
    now: datetime,
    *,
    base_maintenance: tuple[Any, ...] = (),
) -> tuple[str, str, str, int, bool, str]:
    """Return (current_mode, reason, holiday_name, min_warm, outbound_allowed, outbound_block_reason)."""
    for mw in policy.maintenance_windows:
        s_dt = parse_iso(mw.start_iso)
        e_dt = parse_iso(mw.end_iso)
        if s_dt is not None and e_dt is not None and s_dt <= now < e_dt:
            if mw.mode == "full_shutdown":
                return "full_shutdown", "maintenance", mw.label, 0, False, "maintenance_window"
            if mw.mode == "drain_only":
                return "off_hours", "maintenance", mw.label, policy.scaling.off_hours_min_warm_nodes, False, "maintenance_window"
            return "off_hours", "maintenance", mw.label, policy.scaling.off_hours_min_warm_nodes, False, "maintenance_window"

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
        pstate = evaluate_policy(
            self._current,
            now or utc_now(),
            base_maintenance=self.config.schedule.maintenance,
        )
        if self._current.kill_switches.pause_outbound and pstate.outbound_allowed:
            return PolicyState(
                current_mode=pstate.current_mode,
                reason=pstate.reason,
                active_holiday_name=pstate.active_holiday_name,
                effective_min_warm_nodes=pstate.effective_min_warm_nodes,
                manage_power=pstate.manage_power,
                reserved_inbound_slots=pstate.reserved_inbound_slots,
                idle_minutes=pstate.idle_minutes,
                outbound_allowed=False,
                outbound_block_reason="kill_switch_outbound",
                next_transition_at_ist=pstate.next_transition_at_ist,
                schedule_label=pstate.schedule_label,
            )
        return pstate

    def effective_policy_dict(self, now: datetime | None = None, *, test_allowlist_count: int = 0) -> dict[str, Any]:
        """Safe read-only policy snapshot for app-key authenticated GET /v1/policy/effective."""
        current = now or utc_now()
        pstate = self.evaluate(current)
        pol = self._current
        return {
            "timezone": pol.timezone,
            "service_start": pol.service_start,
            "service_end": pol.service_end,
            "warmup_minutes_before": pol.warmup_minutes_before,
            "days_off": list(pol.days_off),
            "days_off_mode": pol.days_off_mode,
            "holidays": [h.to_dict() for h in pol.holidays],
            "maintenance_windows": [m.to_dict() for m in pol.maintenance_windows],
            "kill_switches": {
                "pause_outbound": pol.kill_switches.pause_outbound,
                "pause_inbound": pol.kill_switches.pause_inbound,
            },
            "force_mode": pol.force_mode,
            "force_mode_expires_at": pol.force_mode_expires_at,
            "state": pstate.to_dict(),
            "active_test_allowlist_count": int(test_allowlist_count),
        }
