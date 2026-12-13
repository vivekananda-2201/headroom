"""Unified slot lease domain models, headroom rules, and exception hierarchy."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

Direction = Literal["inbound", "outbound"]
LeaseState = Literal["provisional", "active", "released", "expired"]


def utc_now() -> datetime:
    """Return timezone-aware current UTC timestamp."""
    return datetime.now(timezone.utc)


def iso_utc(value: datetime | None) -> str | None:
    """Serialize aware datetime to fixed-width ISO-8601 UTC string for exact comparison."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(value: str | None) -> datetime | None:
    """Parse stored ISO-8601 string back into aware UTC datetime."""
    if not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class HeadroomError(Exception):
    """Base domain error mapped directly to HTTP responses."""

    status_code = 400
    code = "bad_request"

    def __init__(self, detail: str, *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "detail": self.detail}
        payload.update(self.extra)
        return payload


class LeaseNotFoundError(HeadroomError):
    status_code = 404
    code = "lease_not_found"


class NodeNotFoundError(HeadroomError):
    status_code = 404
    code = "node_not_found"


class LeaseConflictError(HeadroomError):
    status_code = 409
    code = "lease_conflict"


class NodeBusyError(HeadroomError):
    status_code = 409
    code = "node_busy"


class NoCapacityError(HeadroomError):
    status_code = 429
    code = "no_capacity"

    def __init__(
        self,
        detail: str,
        *,
        retry_after_seconds: int,
        waking_node_id: str | None = None,
    ) -> None:
        super().__init__(
            detail,
            extra={
                "retry_after_seconds": retry_after_seconds,
                "waking_node_id": waking_node_id,
            },
        )
        self.retry_after_seconds = retry_after_seconds
        self.waking_node_id = waking_node_id


@dataclass(frozen=True)
class LeaseRecord:
    """Persistent lease record for an inbound or outbound voice slot."""

    lease_id: str
    node_id: str
    direction: Direction
    workload: str
    external_id: str
    state: LeaseState
    active_ttl_seconds: int
    node_boot_id: str | None
    created_at: datetime
    activated_at: datetime | None
    expires_at: datetime
    released_at: datetime | None
    node_url: str | None = None

    def with_node_url(self, node_url: str | None) -> "LeaseRecord":
        return LeaseRecord(
            lease_id=self.lease_id,
            node_id=self.node_id,
            direction=self.direction,
            workload=self.workload,
            external_id=self.external_id,
            state=self.state,
            active_ttl_seconds=self.active_ttl_seconds,
            node_boot_id=self.node_boot_id,
            created_at=self.created_at,
            activated_at=self.activated_at,
            expires_at=self.expires_at,
            released_at=self.released_at,
            node_url=node_url,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "lease_id": self.lease_id,
            "node_id": self.node_id,
            "node_url": self.node_url,
            "direction": self.direction,
            "workload": self.workload,
            "external_id": self.external_id,
            "state": self.state,
            "active_ttl_seconds": self.active_ttl_seconds,
            "created_at": iso_utc(self.created_at),
            "activated_at": iso_utc(self.activated_at),
            "expires_at": iso_utc(self.expires_at),
            "released_at": iso_utc(self.released_at),
        }
        return payload


@dataclass(frozen=True)
class NodeStatusRecord:
    """Authoritative persisted node state in StateStore."""

    node_id: str
    identity_hash: str
    verified_capacity: int
    verified_fingerprint: str | None
    qualified_at: datetime | None
    power_state: str
    machine_type: str | None
    usable: bool
    ready: bool
    node_draining: bool
    draining: bool
    admin_draining: bool
    qualifying: bool
    boot_id: str | None
    release_tag: str | None
    worker_limit: int
    idle_since: datetime | None
    cooldown_until: datetime | None
    boot_since: datetime | None
    retry_after: datetime | None
    armed: bool
    updated_at: datetime

    @property
    def effective_draining(self) -> bool:
        return bool(self.draining or self.admin_draining or self.node_draining)

    @property
    def is_schedulable(self) -> bool:
        return (
            self.power_state == "RUNNING"
            and self.usable
            and self.ready
            and self.verified_capacity > 0
            and not self.effective_draining
            and not self.qualifying
        )


@dataclass(frozen=True)
class AcquireOutcome:
    """Atomic lease acquisition result plus scaling wake hints."""

    lease: LeaseRecord
    created: bool
    needs_urgent_wake: bool
    fleet_free_after: int
    ready_nodes: int


@dataclass(frozen=True)
class FleetSnapshot:
    """Aggregate lease and capacity view across configured nodes."""

    nodes: list[dict[str, Any]]
    total_capacity: int
    ready_nodes: int
    active_inbound: int
    active_outbound: int
    provisional_inbound: int
    provisional_outbound: int
    available_inbound_headroom: int
    available_outbound_slots: int
    nodes_waking: int
