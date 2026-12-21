"""Persistent platform tables CRUD and atomic routing-slot / lease / call operations."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any
import uuid

from .leases import (
    Direction,
    LeaseRecord,
    NoCapacityError,
    iso_utc,
    parse_iso,
    utc_now,
)
from .security import api_key_prefix_of, ist_date_str, verify_api_key
from .store import StateStore, _fetch_dicts, _fetch_one

LIVE_CALL_STATUSES = ("queued", "dialing", "ringing", "live")
TERMINAL_CALL_STATUSES = ("completed", "transferred", "no_answer", "busy", "failed", "rejected")


def _parse_json(raw: Any, fallback: Any) -> Any:
    if raw is None or raw == "":
        return fallback
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def _decode_app(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "app_id": str(row["app_id"]),
        "name": str(row["name"]),
        "api_key_prefix": str(row["api_key_prefix"]),
        "api_key_hash": str(row["api_key_hash"]),
        "webhook_secret": str(row["webhook_secret"]),
        "allowed_webhook_hosts": list(_parse_json(row.get("allowed_webhook_hosts"), [])),
        "default_complete_url": str(row.get("default_complete_url") or ""),
        "rate_limit_cps": float(row.get("rate_limit_cps") or 1.0),
        "max_concurrent_calls": int(row.get("max_concurrent_calls") or 3),
        "trai_enforce": bool(row.get("trai_enforce", 1)),
        "active": bool(row.get("active", 1)),
        "max_call_seconds": int(row["max_call_seconds"]) if row.get("max_call_seconds") is not None else None,
        "allowed_directions": str(row.get("allowed_directions") or "both"),
        "monthly_budget_inr": float(row["monthly_budget_inr"]) if row.get("monthly_budget_inr") is not None else None,
        "budget_mode": str(row.get("budget_mode") or "warn"),
        "default_llm_model": str(row.get("default_llm_model") or ""),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


def _decode_call(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "call_id": str(row["call_id"]),
        "app_id": str(row["app_id"]),
        "tenant_id": str(row["tenant_id"]),
        "external_call_id": str(row["external_call_id"]),
        "direction": str(row["direction"]),
        "status": str(row["status"]),
        "from_number": str(row["from_number"]),
        "to_number": str(row["to_number"]),
        "node_id": row.get("node_id"),
        "lease_id": row.get("lease_id"),
        "routing_slot": row.get("routing_slot"),
        "room_name": row.get("room_name"),
        "attempt_id": row.get("attempt_id"),
        "ist_date": str(row["ist_date"]),
        "blueprint": _parse_json(row.get("blueprint_json"), {}),
        "variables": _parse_json(row.get("variables_json"), {}),
        "caller_history": str(row.get("caller_history_text") or ""),
        "tool_webhooks": _parse_json(row.get("tool_webhooks_json"), []),
        "on_complete_url": str(row.get("on_complete_url") or ""),
        "metadata": _parse_json(row.get("metadata_json"), {}),
        "max_duration_seconds": int(row.get("max_duration_sec") or 600),
        "language": str(row.get("language") or "English"),
        "outcome": str(row.get("outcome") or ""),
        "failure_reason": str(row.get("failure_reason") or ""),
        "extracted_data": _parse_json(row.get("extracted_data_json"), {}),
        "turns": _parse_json(row.get("turns_json"), []),
        "recording_ref": row.get("recording_ref"),
        "duration_seconds": int(row.get("duration_seconds") or 0),
        "avg_latency_ms": float(row["avg_latency_ms"]) if row.get("avg_latency_ms") is not None else None,
        "interrupted_turns": int(row.get("interrupted_turns") or 0),
        "false_interrupts": int(row.get("false_interrupts") or 0),
        "answered_at": row.get("answered_at"),
        "ended_at": row.get("ended_at"),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


def _public_app_dict(app: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in app.items() if k not in ("api_key_hash", "webhook_secret")}


class PlatformStore:
    """Thread-safe persistence layer sharing StateStore's SQLite WAL connection and mutex."""

    def __init__(self, state_store: StateStore) -> None:
        self.state = state_store

    def _q(self, sql: str) -> str:
        return self.state._q(sql)

    # ---------------- Apps & Auth ----------------

    def upsert_app(
        self,
        *,
        app_id: str,
        name: str,
        api_key_prefix: str,
        api_key_hash: str,
        webhook_secret: str,
        allowed_webhook_hosts: list[str],
        default_complete_url: str = "",
        rate_limit_cps: float = 1.0,
        max_concurrent_calls: int = 3,
        trai_enforce: bool = True,
        active: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_apps (
                        app_id, name, api_key_prefix, api_key_hash, webhook_secret,
                        allowed_webhook_hosts, default_complete_url, rate_limit_cps,
                        max_concurrent_calls, trai_enforce, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (app_id) DO UPDATE SET
                        name = excluded.name,
                        api_key_prefix = excluded.api_key_prefix,
                        api_key_hash = excluded.api_key_hash,
                        webhook_secret = excluded.webhook_secret,
                        allowed_webhook_hosts = excluded.allowed_webhook_hosts,
                        default_complete_url = excluded.default_complete_url,
                        rate_limit_cps = excluded.rate_limit_cps,
                        max_concurrent_calls = excluded.max_concurrent_calls,
                        trai_enforce = excluded.trai_enforce,
                        active = excluded.active,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    app_id,
                    name,
                    api_key_prefix,
                    api_key_hash,
                    webhook_secret,
                    json.dumps(allowed_webhook_hosts),
                    default_complete_url,
                    float(rate_limit_cps),
                    int(max_concurrent_calls),
                    1 if trai_enforce else 0,
                    1 if active else 0,
                    now_s,
                    now_s,
                ),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_apps WHERE app_id = ?"), (app_id,)))
        decoded = _decode_app(row)
        assert decoded is not None
        return _public_app_dict(decoded)

    def get_app(self, app_id: str) -> dict[str, Any] | None:
        with self.state._mutex:
            row = _fetch_one(self.state._driver.execute(self._q("SELECT * FROM headroom_apps WHERE app_id = ?"), (app_id,)))
            return _decode_app(row)

    def list_apps(self) -> list[dict[str, Any]]:
        with self.state._mutex:
            rows = _fetch_dicts(self.state._driver.execute("SELECT * FROM headroom_apps ORDER BY app_id"))
            return [_public_app_dict(_decode_app(r)) for r in rows if r]  # type: ignore[arg-type]

    def set_app_active(self, app_id: str, active: bool, *, now: datetime | None = None) -> dict[str, Any] | None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q("UPDATE headroom_apps SET active = ?, updated_at = ? WHERE app_id = ?"),
                (1 if active else 0, now_s, app_id),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_apps WHERE app_id = ?"), (app_id,)))
        decoded = _decode_app(row)
        return _public_app_dict(decoded) if decoded is not None else None

    def authenticate_app_key(self, api_key: str) -> dict[str, Any] | None:
        prefix = api_key_prefix_of(api_key)
        if not prefix:
            return None
        with self.state._mutex:
            row = _fetch_one(
                self.state._driver.execute(
                    self._q("SELECT * FROM headroom_apps WHERE api_key_prefix = ?"),
                    (prefix,),
                )
            )
        app = _decode_app(row)
        if app is None or not app["active"]:
            return None
        if not verify_api_key(api_key, app["api_key_hash"]):
            return None
        return app

    # ---------------- Numbers (DIDs) ----------------

    def upsert_number(
        self,
        *,
        e164: str,
        app_id: str,
        label: str = "",
        direction: str = "both",
        daily_limit: int = 250,
        context_webhook_url: str = "",
        vobiz_app_id: str = "",
        active: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_numbers (
                        e164, app_id, label, direction, daily_limit,
                        context_webhook_url, vobiz_app_id, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (e164) DO UPDATE SET
                        app_id = excluded.app_id,
                        label = excluded.label,
                        direction = excluded.direction,
                        daily_limit = excluded.daily_limit,
                        context_webhook_url = excluded.context_webhook_url,
                        vobiz_app_id = excluded.vobiz_app_id,
                        active = excluded.active,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    e164,
                    app_id,
                    label,
                    direction,
                    int(daily_limit),
                    context_webhook_url,
                    vobiz_app_id,
                    1 if active else 0,
                    now_s,
                    now_s,
                ),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_numbers WHERE e164 = ?"), (e164,)))
        assert row is not None
        row["active"] = bool(row["active"])
        return row

    def get_number(self, e164: str) -> dict[str, Any] | None:
        with self.state._mutex:
            row = _fetch_one(self.state._driver.execute(self._q("SELECT * FROM headroom_numbers WHERE e164 = ?"), (e164,)))
            if row is not None:
                row["active"] = bool(row["active"])
            return row

    def delete_number(self, e164: str) -> bool:
        with self.state._transaction() as conn:
            cur = conn.execute(self._q("DELETE FROM headroom_numbers WHERE e164 = ?"), (e164,))
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def list_numbers(self, *, app_id: str | None = None, active_only: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if app_id:
            clauses.append("app_id = ?")
            params.append(app_id)
        if active_only:
            clauses.append("active = 1")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.state._mutex:
            rows = _fetch_dicts(
                self.state._driver.execute(self._q(f"SELECT * FROM headroom_numbers {where} ORDER BY e164"), tuple(params))
            )
            for row in rows:
                row["active"] = bool(row["active"])
            return rows

    def pick_outbound_number(
        self,
        *,
        app_id: str,
        preferred_e164: str | None,
        strategy: str = "least_used",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Select eligible active outbound caller ID below IST daily_limit (respecting counter resets)."""
        day_ist = ist_date_str(now)
        with self.state._mutex:
            if preferred_e164:
                nums = _fetch_dicts(
                    self.state._driver.execute(
                        self._q(
                            """
                            SELECT * FROM headroom_numbers
                            WHERE e164 = ? AND app_id = ? AND active = 1
                              AND direction IN ('outbound', 'both')
                            """
                        ),
                        (preferred_e164, app_id),
                    )
                )
            else:
                nums = _fetch_dicts(
                    self.state._driver.execute(
                        self._q(
                            """
                            SELECT * FROM headroom_numbers
                            WHERE app_id = ? AND active = 1
                              AND direction IN ('outbound', 'both')
                            ORDER BY e164
                            """
                        ),
                        (app_id,),
                    )
                )
            if not nums:
                return None

            counts_rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT from_number,
                               COUNT(*) AS calls_today,
                               SUM(CASE WHEN status IN ('queued','dialing','ringing','live') THEN 1 ELSE 0 END) AS active_now
                        FROM headroom_calls
                        WHERE direction = 'outbound' AND ist_date = ?
                        GROUP BY from_number
                        """
                    ),
                    (day_ist,),
                )
            )
            reset_rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT e164, COALESCE(MAX(reset_offset), 0) AS reset_offset
                        FROM headroom_daily_counter_resets
                        WHERE ist_date = ?
                        GROUP BY e164
                        """
                    ),
                    (day_ist,),
                )
            )
            resets = {str(r["e164"]): int(r["reset_offset"] or 0) for r in reset_rows}
            stats = {str(r["from_number"]): (int(r["active_now"] or 0), int(r["calls_today"] or 0)) for r in counts_rows}
            eligible = []
            for row in nums:
                e164 = str(row["e164"])
                active_now, raw_today = stats.get(e164, (0, 0))
                eff_today = max(0, raw_today - resets.get(e164, 0))
                if eff_today < int(row["daily_limit"]):
                    eligible.append((active_now, eff_today, raw_today, e164, row))
            if not eligible:
                return None
            if strategy == "round_robin":
                eligible.sort(key=lambda item: (item[2], item[0], item[3]))
            else:
                eligible.sort(key=lambda item: (item[0], item[1], item[3]))
            chosen = eligible[0][4]
            chosen["active"] = bool(chosen["active"])
            chosen["calls_today_ist"] = eligible[0][1]
            return chosen

    # ---------------- Global Pacing Counts (Guard 1: zero double-counting) ----------------

    def inflight_counts(self, *, app_id: str | None = None, now: datetime | None = None) -> tuple[int, int]:
        """Return (effective_global_inflight, app_inflight) without double-counting leased calls.

        effective_global_inflight =
            COUNT(headroom_leases WHERE state IN ('provisional','active'))
          + COUNT(headroom_calls WHERE status = 'queued' AND (lease_id IS NULL OR lease_id = ''))
        """
        current = now or utc_now()
        now_s = iso_utc(current) or ""
        with self.state._transaction() as conn:
            self.state._expire_provisional_in_tx(conn, now_s)
            lease_row = conn.execute(
                "SELECT COUNT(*) FROM headroom_leases WHERE state IN ('provisional', 'active')"
            ).fetchone()
            queued_row = conn.execute(
                "SELECT COUNT(*) FROM headroom_calls WHERE status = 'queued' AND (lease_id IS NULL OR lease_id = '')"
            ).fetchone()
            effective_global = int(lease_row[0] or 0) + int(queued_row[0] or 0)

            app_inflight = 0
            if app_id:
                app_lease_row = conn.execute(
                    self._q(
                        "SELECT COUNT(*) FROM headroom_leases WHERE workload = ? AND state IN ('provisional', 'active')"
                    ),
                    (app_id,),
                ).fetchone()
                app_queued_row = conn.execute(
                    self._q(
                        """
                        SELECT COUNT(*) FROM headroom_calls
                        WHERE app_id = ? AND status = 'queued' AND (lease_id IS NULL OR lease_id = '')
                        """
                    ),
                    (app_id,),
                ).fetchone()
                app_inflight = int(app_lease_row[0] or 0) + int(app_queued_row[0] or 0)
            return effective_global, app_inflight

    # ---------------- Calls & Atomic Routing Slots ----------------

    def get_call(self, call_id: str) -> dict[str, Any] | None:
        with self.state._mutex:
            row = _fetch_one(self.state._driver.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (call_id,)))
            return _decode_call(row)

    def get_call_by_external(self, app_id: str, external_call_id: str) -> dict[str, Any] | None:
        with self.state._mutex:
            row = _fetch_one(
                self.state._driver.execute(
                    self._q("SELECT * FROM headroom_calls WHERE app_id = ? AND external_call_id = ?"),
                    (app_id, external_call_id),
                )
            )
            return _decode_call(row)

    def list_live_calls_on_node(self, node_id: str) -> list[dict[str, Any]]:
        with self.state._mutex:
            rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT * FROM headroom_calls
                        WHERE node_id = ? AND status IN ('dialing', 'ringing', 'live')
                        """
                    ),
                    (node_id,),
                )
            )
            return [_decode_call(r) for r in rows if r]  # type: ignore[arg-type]

    def expire_stale_routing_slots(self, now: datetime | None = None) -> int:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            cur = conn.execute(
                self._q(
                    """
                    UPDATE headroom_routing_slots
                    SET state = 'free', call_id = NULL, lease_id = NULL, node_id = NULL,
                        reserved_at = NULL, expires_at = NULL, claimed_at = NULL, released_at = ?
                    WHERE state IN ('reserved', 'claimed') AND expires_at IS NOT NULL AND expires_at <= ?
                    """
                ),
                (now_s, now_s),
            )
            return int(cur.rowcount or 0)

    def list_routing_slots(self) -> list[dict[str, Any]]:
        with self.state._mutex:
            return _fetch_dicts(self.state._driver.execute("SELECT * FROM headroom_routing_slots ORDER BY slot_number"))

    def reserve_inbound_call_and_slot(
        self,
        *,
        node_order: tuple[str, ...],
        app_id: str,
        tenant_id: str,
        external_call_id: str,
        from_number: str,
        to_number: str,
        blueprint: dict[str, Any],
        variables: dict[str, Any],
        caller_history: str,
        tool_webhooks: list[dict[str, Any]],
        on_complete_url: str,
        metadata: dict[str, Any],
        max_duration_seconds: int,
        reserved_inbound_slots: int,
        retry_after_seconds: int,
        provisional_ttl_seconds: int,
        routing_slot_ttl_seconds: int,
        active_ttl_seconds: int,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any], LeaseRecord, str, bool]:
        """Atomically acquire an inbound lease AND reserve the LRU numeric routing slot (770001-770030)."""
        current = now or utc_now()
        now_s = iso_utc(current) or ""
        call_id = f"hrc_{uuid.uuid4().hex[:12]}"
        attempt_id = f"att_{uuid.uuid4().hex[:12]}"
        ist_day = ist_date_str(current)
        slot_exp_s = iso_utc(current + timedelta(seconds=routing_slot_ttl_seconds)) or ""

        # Reclaim expired slots first, then acquire lease via StateStore (separate internal tx),
        # or perform unified atomic reservation inside one BEGIN IMMEDIATE transaction.
        with self.state._transaction(lock_nodes=True) as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_routing_slots
                    SET state = 'free', call_id = NULL, lease_id = NULL, node_id = NULL,
                        reserved_at = NULL, expires_at = NULL, claimed_at = NULL, released_at = ?
                    WHERE state IN ('reserved', 'claimed') AND expires_at IS NOT NULL AND expires_at <= ?
                    """
                ),
                (now_s, now_s),
            )
            self.state._expire_provisional_in_tx(conn, now_s)

            # Pick least-recently-released free routing slot so delayed SIP retransmits never collide.
            slot_row = _fetch_one(
                conn.execute(
                    """
                    SELECT slot_number FROM headroom_routing_slots
                    WHERE state = 'free'
                    ORDER BY COALESCE(released_at, '') ASC, slot_number ASC
                    LIMIT 1
                    """
                )
            )
            if slot_row is None:
                raise NoCapacityError(
                    "All inbound routing slots are currently occupied",
                    retry_after_seconds=retry_after_seconds,
                )
            slot_number = str(slot_row["slot_number"])

            # Find schedulable node inside the same transaction.
            node_rows = {
                str(r["node_id"]): r
                for r in _fetch_dicts(conn.execute("SELECT * FROM headroom_nodes"))
            }
            live_counts = {
                str(r["node_id"]): int(r["cnt"] or 0)
                for r in _fetch_dicts(
                    conn.execute(
                        """
                        SELECT node_id, COUNT(*) AS cnt FROM headroom_leases
                        WHERE state IN ('provisional', 'active')
                        GROUP BY node_id
                        """
                    )
                )
            }
            chosen_node: dict[str, Any] | None = None
            total_free_after = 0
            for nid in node_order:
                nrow = node_rows.get(nid)
                if not nrow:
                    continue
                usable = bool(nrow["usable"])
                ready = bool(nrow["ready"])
                cap = int(nrow["verified_capacity"] or 0)
                draining = bool(nrow["draining"] or nrow["admin_draining"] or nrow["node_draining"])
                qual = bool(nrow["qualifying"])
                if str(nrow["power_state"]) == "RUNNING" and usable and ready and cap > 0 and not draining and not qual:
                    free = max(0, cap - live_counts.get(nid, 0))
                    if free > 0 and chosen_node is None:
                        chosen_node = nrow
                    total_free_after += free

            if chosen_node is None:
                raise NoCapacityError(
                    "No ready voice node has available inbound capacity",
                    retry_after_seconds=retry_after_seconds,
                )

            node_id = str(chosen_node["node_id"])
            lease_id = f"ls_{uuid.uuid4().hex[:16]}"
            prov_exp = current + timedelta(seconds=provisional_ttl_seconds)
            prov_exp_s = iso_utc(prov_exp) or ""
            boot_id = chosen_node.get("boot_id")

            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_leases (
                        lease_id, node_id, direction, workload, external_id, state,
                        active_ttl_seconds, node_boot_id, created_at, expires_at
                    ) VALUES (?, ?, 'inbound', ?, ?, 'provisional', ?, ?, ?, ?)
                    """
                ),
                (lease_id, node_id, app_id, call_id, active_ttl_seconds, boot_id, now_s, prov_exp_s),
            )
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_routing_slots
                    SET state = 'reserved', call_id = ?, lease_id = ?, node_id = ?,
                        reserved_at = ?, expires_at = ?, claimed_at = NULL
                    WHERE slot_number = ?
                    """
                ),
                (call_id, lease_id, node_id, now_s, slot_exp_s, slot_number),
            )
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_calls (
                        call_id, app_id, tenant_id, external_call_id, direction, status,
                        from_number, to_number, node_id, lease_id, routing_slot, attempt_id,
                        ist_date, blueprint_json, variables_json, caller_history_text,
                        tool_webhooks_json, on_complete_url, metadata_json, max_duration_sec,
                        language, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'inbound', 'ringing', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """
                ),
                (
                    call_id,
                    app_id,
                    tenant_id,
                    external_call_id,
                    from_number,
                    to_number,
                    node_id,
                    lease_id,
                    slot_number,
                    attempt_id,
                    ist_day,
                    json.dumps(blueprint),
                    json.dumps(variables),
                    caller_history,
                    json.dumps(tool_webhooks),
                    on_complete_url,
                    json.dumps(metadata),
                    int(max_duration_seconds),
                    str((blueprint.get("voice_and_model") or {}).get("default_language") or "English"),
                    now_s,
                    now_s,
                ),
            )
            call_row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (call_id,)))
            lease_row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))

        decoded_call = _decode_call(call_row)
        assert decoded_call is not None and lease_row is not None
        lease_rec = LeaseRecord(
            lease_id=str(lease_row["lease_id"]),
            node_id=str(lease_row["node_id"]),
            direction=lease_row["direction"],
            workload=str(lease_row["workload"]),
            external_id=str(lease_row["external_id"]),
            state=lease_row["state"],
            active_ttl_seconds=int(lease_row["active_ttl_seconds"]),
            node_boot_id=lease_row.get("node_boot_id"),
            created_at=parse_iso(lease_row["created_at"]) or current,
            activated_at=parse_iso(lease_row.get("activated_at")),
            expires_at=parse_iso(lease_row["expires_at"]) or prov_exp,
            released_at=None,
        )
        needs_urgent_wake = max(0, total_free_after - 1) < reserved_inbound_slots
        return decoded_call, lease_rec, slot_number, needs_urgent_wake

    def create_outbound_call(
        self,
        *,
        app_id: str,
        tenant_id: str,
        external_call_id: str,
        from_number: str,
        to_number: str,
        node_id: str,
        lease_id: str,
        blueprint: dict[str, Any],
        variables: dict[str, Any],
        caller_history: str,
        tool_webhooks: list[dict[str, Any]],
        on_complete_url: str,
        metadata: dict[str, Any],
        max_duration_seconds: int,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or utc_now()
        now_s = iso_utc(current) or ""
        call_id = f"hrc_{uuid.uuid4().hex[:12]}"
        attempt_id = f"att_{uuid.uuid4().hex[:12]}"
        ist_day = ist_date_str(current)
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_calls (
                        call_id, app_id, tenant_id, external_call_id, direction, status,
                        from_number, to_number, node_id, lease_id, attempt_id, ist_date,
                        blueprint_json, variables_json, caller_history_text,
                        tool_webhooks_json, on_complete_url, metadata_json, max_duration_sec,
                        language, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'outbound', 'dialing', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """
                ),
                (
                    call_id,
                    app_id,
                    tenant_id,
                    external_call_id,
                    from_number,
                    to_number,
                    node_id,
                    lease_id,
                    attempt_id,
                    ist_day,
                    json.dumps(blueprint),
                    json.dumps(variables),
                    caller_history,
                    json.dumps(tool_webhooks),
                    on_complete_url,
                    json.dumps(metadata),
                    int(max_duration_seconds),
                    str((blueprint.get("voice_and_model") or {}).get("default_language") or "English"),
                    now_s,
                    now_s,
                ),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (call_id,)))
        decoded = _decode_call(row)
        assert decoded is not None
        return decoded

    def claim_call_for_worker(
        self,
        *,
        call_id: str | None = None,
        routing_slot: str | None = None,
        room_name: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Look up call by call_id or inbound routing slot, and immediately free the routing slot."""
        current = now or utc_now()
        now_s = iso_utc(current) or ""
        slot_clean = str(routing_slot or "").strip().lstrip("+")
        with self.state._transaction() as conn:
            target_call_id = (call_id or "").strip()
            if not target_call_id and slot_clean:
                srow = _fetch_one(
                    conn.execute(
                        self._q("SELECT * FROM headroom_routing_slots WHERE slot_number = ?"),
                        (slot_clean,),
                    )
                )
                if srow and srow.get("call_id"):
                    target_call_id = str(srow["call_id"])
            if not target_call_id:
                return None

            row = _fetch_one(
                conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (target_call_id,))
            )
            if row is None:
                return None

            if room_name:
                conn.execute(
                    self._q("UPDATE headroom_calls SET room_name = ?, updated_at = ? WHERE call_id = ?"),
                    (room_name, now_s, target_call_id),
                )

            # Free the numeric routing slot immediately once claimed so pool recycles fast (LRU order).
            if row.get("routing_slot"):
                conn.execute(
                    self._q(
                        """
                        UPDATE headroom_routing_slots
                        SET state = 'free', call_id = NULL, lease_id = NULL, node_id = NULL,
                            reserved_at = NULL, expires_at = NULL, claimed_at = ?, released_at = ?
                        WHERE slot_number = ? AND call_id = ?
                        """
                    ),
                    (now_s, now_s, str(row["routing_slot"]), target_call_id),
                )

            updated = _fetch_one(
                conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (target_call_id,))
            )
        return _decode_call(updated)

    def release_routing_slot_for_call(self, call_id: str, now: datetime | None = None) -> None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_routing_slots
                    SET state = 'free', call_id = NULL, lease_id = NULL, node_id = NULL,
                        reserved_at = NULL, expires_at = NULL, released_at = ?
                    WHERE call_id = ?
                    """
                ),
                (now_s, call_id),
            )

    def mark_call_answered(self, call_id: str, *, room_name: str = "", now: datetime | None = None) -> dict[str, Any] | None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_calls
                    SET status = 'live',
                        answered_at = COALESCE(answered_at, ?),
                        room_name = CASE WHEN ? <> '' THEN ? ELSE room_name END,
                        updated_at = ?
                    WHERE call_id = ? AND status IN ('queued', 'dialing', 'ringing', 'live')
                    """
                ),
                (now_s, room_name, room_name, now_s, call_id),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (call_id,)))
        return _decode_call(row)

    def set_call_recording(self, call_id: str, recording_ref: str, now: datetime | None = None) -> None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q("UPDATE headroom_calls SET recording_ref = ?, updated_at = ? WHERE call_id = ?"),
                (recording_ref, now_s, call_id),
            )

    def update_call_extracted_data(self, call_id: str, fields: dict[str, Any], now: datetime | None = None) -> None:
        if not fields:
            return
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            row = _fetch_one(
                conn.execute(self._q("SELECT extracted_data_json FROM headroom_calls WHERE call_id = ?"), (call_id,))
            )
            if row is None:
                return
            merged = dict(_parse_json(row.get("extracted_data_json"), {}))
            merged.update(fields)
            conn.execute(
                self._q("UPDATE headroom_calls SET extracted_data_json = ?, updated_at = ? WHERE call_id = ?"),
                (json.dumps(merged), now_s, call_id),
            )

    def finalize_call_record(
        self,
        *,
        call_id: str,
        status: str,
        duration_seconds: int,
        language: str,
        outcome: str,
        failure_reason: str,
        extracted_data: dict[str, Any],
        turns: list[dict[str, Any]],
        avg_latency_ms: float | None,
        interrupted_turns: int,
        false_interrupts: int,
        recording_ref: str | None,
        usage_row: dict[str, Any] | None,
        outbox_entry: dict[str, Any] | None,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically persist terminal call state, usage ledger, outbox event, and free slot."""
        current = now or utc_now()
        now_s = iso_utc(current) or ""
        with self.state._transaction() as conn:
            existing = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (call_id,)))
            if existing is None:
                return None, False
            already_terminal = str(existing["status"]) in TERMINAL_CALL_STATUSES
            if already_terminal:
                return _decode_call(existing), True

            merged_ext = dict(_parse_json(existing.get("extracted_data_json"), {}))
            merged_ext.update(extracted_data or {})
            final_rec = recording_ref or existing.get("recording_ref")

            conn.execute(
                self._q(
                    """
                    UPDATE headroom_calls
                    SET status = ?, duration_seconds = ?, language = ?, outcome = ?,
                        failure_reason = ?, extracted_data_json = ?, turns_json = ?,
                        avg_latency_ms = ?, interrupted_turns = ?, false_interrupts = ?,
                        recording_ref = ?, ended_at = ?, updated_at = ?
                    WHERE call_id = ?
                    """
                ),
                (
                    status,
                    max(0, int(duration_seconds)),
                    language,
                    outcome,
                    failure_reason,
                    json.dumps(merged_ext),
                    json.dumps(turns or []),
                    avg_latency_ms,
                    int(interrupted_turns),
                    int(false_interrupts),
                    final_rec,
                    now_s,
                    now_s,
                    call_id,
                ),
            )
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_routing_slots
                    SET state = 'free', call_id = NULL, lease_id = NULL, node_id = NULL,
                        reserved_at = NULL, expires_at = NULL, released_at = ?
                    WHERE call_id = ?
                    """
                ),
                (now_s, call_id),
            )

            if usage_row is not None:
                conn.execute(
                    self._q(
                        """
                        INSERT INTO headroom_usage_ledger (
                            id, app_id, tenant_id, call_id, kind, ist_date, model,
                            duration_seconds, stt_audio_seconds, llm_input_tokens,
                            llm_cached_tokens, llm_output_tokens, llm_reasoning_tokens,
                            tts_characters, sip_minutes_billed, estimated_cost_inr,
                            metrics_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (call_id, kind) WHERE call_id IS NOT NULL DO NOTHING
                        """
                    ),
                    (
                        f"usg_{uuid.uuid4().hex[:14]}",
                        usage_row["app_id"],
                        usage_row["tenant_id"],
                        usage_row["call_id"],
                        usage_row["kind"],
                        usage_row["ist_date"],
                        usage_row.get("model", ""),
                        int(usage_row.get("duration_seconds", 0)),
                        float(usage_row.get("stt_audio_seconds", 0.0)),
                        int(usage_row.get("llm_input_tokens", 0)),
                        int(usage_row.get("llm_cached_tokens", 0)),
                        int(usage_row.get("llm_output_tokens", 0)),
                        int(usage_row.get("llm_reasoning_tokens", 0)),
                        int(usage_row.get("tts_characters", 0)),
                        float(usage_row.get("sip_minutes_billed", 0.0)),
                        float(usage_row.get("estimated_cost_inr", 0.0)),
                        json.dumps(usage_row.get("metrics") or {}),
                        now_s,
                    ),
                )

            if outbox_entry is not None and outbox_entry.get("target_url"):
                conn.execute(
                    self._q(
                        """
                        INSERT INTO headroom_webhook_outbox (
                            id, app_id, call_id, event_type, target_url, payload_json,
                            status, attempts, max_attempts, next_attempt_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                        """
                    ),
                    (
                        f"whd_{uuid.uuid4().hex[:14]}",
                        outbox_entry["app_id"],
                        outbox_entry["call_id"],
                        outbox_entry["event_type"],
                        outbox_entry["target_url"],
                        json.dumps(outbox_entry["payload"]),
                        int(outbox_entry.get("max_attempts", 8)),
                        now_s,
                        now_s,
                    ),
                )

            updated = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_calls WHERE call_id = ?"), (call_id,)))
        return _decode_call(updated), False

    # ---------------- Usage Ledger ----------------

    def record_ai_usage(
        self,
        *,
        app_id: str,
        tenant_id: str,
        call_id: str | None,
        kind: str,
        model: str,
        llm_input_tokens: int,
        llm_cached_tokens: int,
        llm_output_tokens: int,
        llm_reasoning_tokens: int = 0,
        estimated_cost_inr: float = 0.0,
        metrics: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        current = now or utc_now()
        now_s = iso_utc(current) or ""
        ist_day = ist_date_str(current)
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_usage_ledger (
                        id, app_id, tenant_id, call_id, kind, ist_date, model,
                        llm_input_tokens, llm_cached_tokens, llm_output_tokens,
                        llm_reasoning_tokens, estimated_cost_inr, metrics_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (call_id, kind) WHERE call_id IS NOT NULL DO UPDATE SET
                        model = excluded.model,
                        llm_input_tokens = headroom_usage_ledger.llm_input_tokens + excluded.llm_input_tokens,
                        llm_cached_tokens = headroom_usage_ledger.llm_cached_tokens + excluded.llm_cached_tokens,
                        llm_output_tokens = headroom_usage_ledger.llm_output_tokens + excluded.llm_output_tokens,
                        llm_reasoning_tokens = headroom_usage_ledger.llm_reasoning_tokens + excluded.llm_reasoning_tokens,
                        estimated_cost_inr = headroom_usage_ledger.estimated_cost_inr + excluded.estimated_cost_inr,
                        metrics_json = excluded.metrics_json,
                        created_at = excluded.created_at
                    """
                ),
                (
                    f"usg_{uuid.uuid4().hex[:14]}",
                    app_id,
                    tenant_id,
                    call_id,
                    kind,
                    ist_day,
                    model,
                    int(llm_input_tokens),
                    int(llm_cached_tokens),
                    int(llm_output_tokens),
                    int(llm_reasoning_tokens),
                    float(estimated_cost_inr),
                    json.dumps(metrics or {}),
                    now_s,
                ),
            )

    def usage_summary(
        self,
        *,
        app_id: str | None = None,
        tenant_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if app_id:
            clauses.append("app_id = ?")
            params.append(app_id)
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if date_from:
            clauses.append("ist_date >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("ist_date <= ?")
            params.append(date_to)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.state._mutex:
            return _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        f"""
                        SELECT app_id, tenant_id, ist_date, kind,
                               COUNT(*) AS events,
                               SUM(duration_seconds) AS duration_seconds,
                               ROUND(SUM(stt_audio_seconds), 2) AS stt_audio_seconds,
                               SUM(llm_input_tokens) AS llm_input_tokens,
                               SUM(llm_cached_tokens) AS llm_cached_tokens,
                               SUM(llm_output_tokens) AS llm_output_tokens,
                               SUM(llm_reasoning_tokens) AS llm_reasoning_tokens,
                               SUM(tts_characters) AS tts_characters,
                               ROUND(SUM(sip_minutes_billed), 2) AS sip_minutes_billed,
                               ROUND(SUM(estimated_cost_inr), 4) AS estimated_cost_inr
                        FROM headroom_usage_ledger
                        {where}
                        GROUP BY app_id, tenant_id, ist_date, kind
                        ORDER BY ist_date DESC, app_id, tenant_id, kind
                        """
                    ),
                    tuple(params),
                )
            )

    def get_usage_for_call(self, call_id: str) -> dict[str, Any] | None:
        with self.state._mutex:
            row = _fetch_one(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT model, duration_seconds, stt_audio_seconds, llm_input_tokens,
                               llm_cached_tokens, llm_output_tokens, llm_reasoning_tokens,
                               tts_characters, sip_minutes_billed, estimated_cost_inr, metrics_json
                        FROM headroom_usage_ledger
                        WHERE call_id = ? AND kind = 'voice_call'
                        LIMIT 1
                        """
                    ),
                    (call_id,),
                )
            )
            if row:
                row["metrics"] = _parse_json(row.pop("metrics_json", "{}"), {})
            return row

    # ---------------- Outbox ----------------

    def enqueue_outbox(
        self,
        *,
        app_id: str,
        call_id: str,
        event_type: str,
        target_url: str,
        payload: dict[str, Any],
        max_attempts: int = 8,
        now: datetime | None = None,
    ) -> str:
        now_s = iso_utc(now or utc_now()) or ""
        delivery_id = f"whd_{uuid.uuid4().hex[:14]}"
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_webhook_outbox (
                        id, app_id, call_id, event_type, target_url, payload_json,
                        status, attempts, max_attempts, next_attempt_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                    """
                ),
                (
                    delivery_id,
                    app_id,
                    call_id,
                    event_type,
                    target_url,
                    json.dumps(payload),
                    int(max_attempts),
                    now_s,
                    now_s,
                ),
            )
        return delivery_id

    def due_outbox_events(self, *, limit: int = 20, now: datetime | None = None) -> list[dict[str, Any]]:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._mutex:
            rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT o.*, a.webhook_secret, a.allowed_webhook_hosts
                        FROM headroom_webhook_outbox o
                        JOIN headroom_apps a ON a.app_id = o.app_id
                        WHERE o.status = 'pending' AND o.next_attempt_at <= ?
                        ORDER BY o.next_attempt_at ASC
                        LIMIT ?
                        """
                    ),
                    (now_s, int(limit)),
                )
            )
        for row in rows:
            row["payload"] = _parse_json(row.pop("payload_json", "{}"), {})
            row["allowed_webhook_hosts"] = _parse_json(row.get("allowed_webhook_hosts"), [])
        return rows

    def mark_outbox_delivered(self, delivery_id: str, http_status: int, now: datetime | None = None) -> None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_webhook_outbox
                    SET status = 'delivered', attempts = attempts + 1,
                        last_http_status = ?, last_error = '', delivered_at = ?
                    WHERE id = ?
                    """
                ),
                (int(http_status), now_s, delivery_id),
            )

    def mark_outbox_failed(
        self,
        delivery_id: str,
        *,
        http_status: int | None,
        error: str,
        attempts: int,
        max_attempts: int,
        now: datetime | None = None,
    ) -> None:
        current = now or utc_now()
        next_attempts = attempts + 1
        status = "dead" if next_attempts >= max_attempts else "pending"
        backoff_seconds = min(3600, 2 ** min(next_attempts, 10) * 5)
        next_at = iso_utc(current + timedelta(seconds=backoff_seconds)) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_webhook_outbox
                    SET status = ?, attempts = ?, last_http_status = ?,
                        last_error = ?, next_attempt_at = ?
                    WHERE id = ?
                    """
                ),
                (status, next_attempts, http_status, error[:500], next_at, delivery_id),
            )

    def list_stuck_live_calls(self, *, older_than_seconds: int = 90, now: datetime | None = None) -> list[dict[str, Any]]:
        cutoff = iso_utc((now or utc_now()) - timedelta(seconds=older_than_seconds)) or ""
        with self.state._mutex:
            rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT * FROM headroom_calls
                        WHERE status IN ('dialing', 'ringing', 'live') AND updated_at <= ?
                        """
                    ),
                    (cutoff,),
                )
            )
            return [_decode_call(r) for r in rows if r]  # type: ignore[arg-type]

    def list_recent_calls(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Return all live calls first plus the latest `limit` terminal calls (compact payload)."""
        clamped = max(1, min(200, int(limit or 50)))
        with self.state._mutex:
            live_rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT call_id, app_id, tenant_id, external_call_id, direction, status,
                               from_number, to_number, node_id, lease_id, routing_slot, room_name,
                               ist_date, language, outcome, failure_reason, extracted_data_json,
                               turns_json, recording_ref, duration_seconds, avg_latency_ms,
                               interrupted_turns, false_interrupts, answered_at, ended_at,
                               created_at, updated_at
                        FROM headroom_calls
                        WHERE status IN ('queued', 'dialing', 'ringing', 'live')
                        ORDER BY created_at DESC
                        """
                    )
                )
            )
            done_rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT call_id, app_id, tenant_id, external_call_id, direction, status,
                               from_number, to_number, node_id, lease_id, routing_slot, room_name,
                               ist_date, language, outcome, failure_reason, extracted_data_json,
                               turns_json, recording_ref, duration_seconds, avg_latency_ms,
                               interrupted_turns, false_interrupts, answered_at, ended_at,
                               created_at, updated_at
                        FROM headroom_calls
                        WHERE status NOT IN ('queued', 'dialing', 'ringing', 'live')
                        ORDER BY created_at DESC
                        LIMIT ?
                        """
                    ),
                    (clamped,),
                )
            )
            call_ids = [str(r["call_id"]) for r in (*live_rows, *done_rows)]
            usage_by_call: dict[str, dict[str, Any]] = {}
            if call_ids:
                ph = ", ".join(["?"] * len(call_ids))
                u_rows = _fetch_dicts(
                    self.state._driver.execute(
                        self._q(
                            f"""
                            SELECT call_id, model, stt_audio_seconds, llm_input_tokens,
                                   llm_cached_tokens, llm_output_tokens, tts_characters,
                                   sip_minutes_billed, estimated_cost_inr, metrics_json
                            FROM headroom_usage_ledger
                            WHERE kind = 'voice_call' AND call_id IN ({ph})
                            """
                        ),
                        tuple(call_ids),
                    )
                )
                for ur in u_rows:
                    cid = str(ur["call_id"])
                    usage_by_call[cid] = {
                        "model": ur.get("model") or "",
                        "stt_audio_seconds": float(ur.get("stt_audio_seconds") or 0.0),
                        "llm_input_tokens": int(ur.get("llm_input_tokens") or 0),
                        "llm_cached_tokens": int(ur.get("llm_cached_tokens") or 0),
                        "llm_output_tokens": int(ur.get("llm_output_tokens") or 0),
                        "tts_characters": int(ur.get("tts_characters") or 0),
                        "sip_minutes_billed": float(ur.get("sip_minutes_billed") or 0.0),
                        "estimated_cost_inr": float(ur.get("estimated_cost_inr") or 0.0),
                        "metrics": _parse_json(ur.get("metrics_json"), {}),
                    }
        out: list[dict[str, Any]] = []
        for r in (*live_rows, *done_rows):
            cid = str(r["call_id"])
            out.append(
                {
                    "call_id": cid,
                    "app_id": str(r["app_id"]),
                    "tenant_id": str(r["tenant_id"]),
                    "external_call_id": str(r["external_call_id"]),
                    "direction": str(r["direction"]),
                    "status": str(r["status"]),
                    "from_number": str(r["from_number"]),
                    "to_number": str(r["to_number"]),
                    "node_id": r.get("node_id"),
                    "lease_id": r.get("lease_id"),
                    "routing_slot": r.get("routing_slot"),
                    "room_name": r.get("room_name"),
                    "ist_date": str(r["ist_date"]),
                    "language": str(r.get("language") or "English"),
                    "outcome": str(r.get("outcome") or ""),
                    "failure_reason": str(r.get("failure_reason") or ""),
                    "extracted_data": _parse_json(r.get("extracted_data_json"), {}),
                    "turns": _parse_json(r.get("turns_json"), []),
                    "has_recording": bool(r.get("recording_ref")),
                    "duration_seconds": int(r.get("duration_seconds") or 0),
                    "avg_latency_ms": float(r["avg_latency_ms"]) if r.get("avg_latency_ms") is not None else None,
                    "interrupted_turns": int(r.get("interrupted_turns") or 0),
                    "false_interrupts": int(r.get("false_interrupts") or 0),
                    "answered_at": r.get("answered_at"),
                    "ended_at": r.get("ended_at"),
                    "created_at": str(r.get("created_at") or ""),
                    "usage": usage_by_call.get(cid),
                }
            )
        return out

    def list_numbers_with_daily_counts(self, ist_date: str | None = None) -> list[dict[str, Any]]:
        day = ist_date or ist_date_str()
        with self.state._mutex:
            nums = _fetch_dicts(
                self.state._driver.execute(self._q("SELECT * FROM headroom_numbers ORDER BY e164"))
            )
            counts = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT from_number, COUNT(*) AS cnt
                        FROM headroom_calls
                        WHERE ist_date = ? AND direction = 'outbound' AND status != 'rejected'
                        GROUP BY from_number
                        """
                    ),
                    (day,),
                )
            )
            resets_rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT e164, COALESCE(MAX(reset_offset), 0) AS reset_offset
                        FROM headroom_daily_counter_resets
                        WHERE ist_date = ?
                        GROUP BY e164
                        """
                    ),
                    (day,),
                )
            )
            cmap = {str(r["from_number"]): int(r["cnt"] or 0) for r in counts}
            rmap = {str(r["e164"]): int(r["reset_offset"] or 0) for r in resets_rows}
            for n in nums:
                raw_cnt = cmap.get(str(n["e164"]), 0)
                offset = rmap.get(str(n["e164"]), 0)
                n["active"] = bool(n["active"])
                n["raw_calls_today"] = raw_cnt
                n["reset_offset"] = offset
                n["calls_today"] = max(0, raw_cnt - offset)
                n["ist_date"] = day
            return nums

    def list_outbox_attention(self, *, limit: int = 50) -> list[dict[str, Any]]:
        clamped = max(1, min(200, int(limit or 50)))
        with self.state._mutex:
            rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT id, app_id, call_id, event_type, target_url, status,
                               attempts, max_attempts, next_attempt_at, last_http_status,
                               last_error, created_at, delivered_at
                        FROM headroom_webhook_outbox
                        WHERE status IN ('pending', 'dead')
                        ORDER BY created_at DESC
                        LIMIT ?
                        """
                    ),
                    (clamped,),
                )
            )
            return rows

    def retry_outbox_event(self, delivery_id: str, now: datetime | None = None) -> dict[str, Any] | None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            row = _fetch_one(
                conn.execute(
                    self._q(
                        """
                        SELECT id, status, attempts FROM headroom_webhook_outbox WHERE id = ?
                        """
                    ),
                    (delivery_id,),
                )
            )
            if row is None:
                return None
            new_attempts = 0 if str(row["status"]) == "dead" else int(row.get("attempts") or 0)
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_webhook_outbox
                    SET status = 'pending', attempts = ?, next_attempt_at = ?
                    WHERE id = ?
                    """
                ),
                (new_attempts, now_s, delivery_id),
            )
            return {"id": delivery_id, "status": "pending", "attempts": new_attempts, "next_attempt_at": now_s}

    # ---------------- v0.3.0 Full Control Center Persistence ----------------

    def update_app(
        self,
        app_id: str,
        fields: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Update non-secret mutable app fields cleanly."""
        allowed_map = {
            "name": lambda v: str(v).strip(),
            "allowed_webhook_hosts": lambda v: json.dumps(list(v)),
            "default_complete_url": lambda v: str(v or "").strip(),
            "rate_limit_cps": lambda v: float(v),
            "max_concurrent_calls": lambda v: int(v),
            "trai_enforce": lambda v: 1 if bool(v) else 0,
            "active": lambda v: 1 if bool(v) else 0,
            "max_call_seconds": lambda v: int(v) if v not in (None, "") else None,
            "allowed_directions": lambda v: str(v or "both").strip().lower(),
            "monthly_budget_inr": lambda v: float(v) if v not in (None, "") else None,
            "budget_mode": lambda v: str(v or "warn").strip().lower(),
            "default_llm_model": lambda v: str(v or "").strip(),
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, conv in allowed_map.items():
            if k in fields:
                sets.append(f"{k} = ?")
                params.append(conv(fields[k]))
        if not sets:
            app = self.get_app(app_id)
            return _public_app_dict(app) if app else None
        now_s = iso_utc(now or utc_now()) or ""
        sets.append("updated_at = ?")
        params.extend([now_s, app_id])
        with self.state._transaction() as conn:
            conn.execute(self._q(f"UPDATE headroom_apps SET {', '.join(sets)} WHERE app_id = ?"), tuple(params))
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_apps WHERE app_id = ?"), (app_id,)))
        decoded = _decode_app(row)
        return _public_app_dict(decoded) if decoded is not None else None

    def rotate_app_key(
        self,
        app_id: str,
        *,
        api_key_prefix: str,
        api_key_hash: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            cur = conn.execute(
                self._q(
                    """
                    UPDATE headroom_apps
                    SET api_key_prefix = ?, api_key_hash = ?, updated_at = ?
                    WHERE app_id = ?
                    """
                ),
                (api_key_prefix, api_key_hash, now_s, app_id),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_apps WHERE app_id = ?"), (app_id,)))
        decoded = _decode_app(row)
        return _public_app_dict(decoded) if decoded is not None else None

    def rotate_app_webhook_secret(
        self,
        app_id: str,
        *,
        webhook_secret: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            cur = conn.execute(
                self._q("UPDATE headroom_apps SET webhook_secret = ?, updated_at = ? WHERE app_id = ?"),
                (webhook_secret, now_s, app_id),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_apps WHERE app_id = ?"), (app_id,)))
        decoded = _decode_app(row)
        return _public_app_dict(decoded) if decoded is not None else None

    def reset_number_daily_count(
        self,
        e164: str,
        *,
        actor: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cur_now = now or utc_now()
        day_ist = ist_date_str(cur_now)
        now_s = iso_utc(cur_now) or ""
        rid = f"rst_{uuid.uuid4().hex[:12]}"
        with self.state._transaction() as conn:
            row = _fetch_one(
                conn.execute(
                    self._q(
                        """
                        SELECT COUNT(*) AS cnt
                        FROM headroom_calls
                        WHERE from_number = ? AND ist_date = ? AND direction = 'outbound' AND status != 'rejected'
                        """
                    ),
                    (e164, day_ist),
                )
            )
            raw_cnt = int((row or {}).get("cnt") or 0)
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_daily_counter_resets (id, e164, ist_date, reset_offset, reason, actor, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """
                ),
                (rid, e164, day_ist, raw_cnt, reason[:200], actor[:64], now_s),
            )
        return {"id": rid, "e164": e164, "ist_date": day_ist, "reset_offset": raw_cnt, "calls_today": 0}

    def release_routing_slot(self, slot_number: str, now: datetime | None = None) -> dict[str, Any] | None:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            existing = _fetch_one(
                conn.execute(self._q("SELECT * FROM headroom_routing_slots WHERE slot_number = ?"), (slot_number,))
            )
            if existing is None:
                return None
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_routing_slots
                    SET state = 'free', call_id = NULL, lease_id = NULL, node_id = NULL,
                        reserved_at = NULL, expires_at = NULL, claimed_at = NULL, released_at = ?
                    WHERE slot_number = ?
                    """
                ),
                (now_s, slot_number),
            )
            updated = _fetch_one(
                conn.execute(self._q("SELECT * FROM headroom_routing_slots WHERE slot_number = ?"), (slot_number,))
            )
        return updated or {"slot_number": slot_number, "state": "free"}

    def resize_routing_slots(
        self,
        *,
        start: int,
        count: int,
        now: datetime | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        """Atomically expand/shrink routing slot pool; raises ValueError if removing a non-free slot."""
        from .migrations import routing_slot_numbers

        now_s = iso_utc(now or utc_now()) or ""
        desired = set(routing_slot_numbers(start, count))
        with self.state._transaction() as conn:
            current_rows = _fetch_dicts(
                conn.execute("SELECT slot_number, state FROM headroom_routing_slots ORDER BY slot_number")
            )
            current = {str(r["slot_number"]): str(r["state"]) for r in current_rows}
            to_remove = sorted(set(current.keys()) - desired)
            busy = [s for s in to_remove if current[s] != "free"]
            if busy:
                raise ValueError(f"Cannot shrink routing slot pool while slots are in use: {', '.join(busy[:10])}")
            to_add = sorted(desired - set(current.keys()))
            for slot in to_add:
                conn.execute(
                    self._q(
                        """
                        INSERT INTO headroom_routing_slots (slot_number, state, released_at)
                        VALUES (?, 'free', ?)
                        ON CONFLICT (slot_number) DO NOTHING
                        """
                    ),
                    (slot, now_s),
                )
            for slot in to_remove:
                conn.execute(self._q("DELETE FROM headroom_routing_slots WHERE slot_number = ?"), (slot,))
        self.state.set_kv("routing_slot_range", {"start": int(start), "count": int(count)}, now or utc_now())
        return sorted(desired), to_add, to_remove

    # ---------------- Audit Log ----------------

    def insert_audit_log(
        self,
        *,
        actor: str,
        action: str,
        target_type: str,
        target_id: str,
        before: Any = None,
        after: Any = None,
        note: str = "",
        status: str = "ok",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_s = iso_utc(now or utc_now()) or ""
        aid = f"aud_{uuid.uuid4().hex[:14]}"
        before_s = json.dumps(before, ensure_ascii=False) if before is not None else None
        after_s = json.dumps(after, ensure_ascii=False) if after is not None else None
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_audit_log (
                        id, ts_utc, actor, action, target_type, target_id, before_json, after_json, note, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """
                ),
                (aid, now_s, actor, action, target_type, target_id, before_s, after_s, note, status),
            )
        return {"id": aid, "ts_utc": now_s, "actor": actor, "action": action, "target_type": target_type, "target_id": target_id}

    def list_audit_log(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        action: str | None = None,
        target_type: str | None = None,
        actor: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("action LIKE ?")
            params.append(f"%{action.strip()}%")
        if target_type:
            clauses.append("target_type = ?")
            params.append(target_type.strip())
        if actor:
            clauses.append("actor LIKE ?")
            params.append(f"%{actor.strip()}%")
        if search:
            pat = f"%{search.strip()}%"
            clauses.append("(target_id LIKE ? OR note LIKE ? OR action LIKE ?)")
            params.extend([pat, pat, pat])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(200, int(limit or 50)))
        off = max(0, int(offset or 0))
        with self.state._mutex:
            total_row = _fetch_one(
                self.state._driver.execute(self._q(f"SELECT COUNT(*) AS cnt FROM headroom_audit_log {where}"), tuple(params))
            )
            rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        f"""
                        SELECT id, ts_utc, actor, action, target_type, target_id,
                               before_json, after_json, note, status
                        FROM headroom_audit_log {where}
                        ORDER BY ts_utc DESC
                        LIMIT ? OFFSET ?
                        """
                    ),
                    tuple([*params, lim, off]),
                )
            )
        for r in rows:
            r["before"] = _parse_json(r.pop("before_json", None), None)
            r["after"] = _parse_json(r.pop("after_json", None), None)
        return {"total": int((total_row or {}).get("cnt") or 0), "items": rows}

    # ---------------- Global DNC ----------------

    def list_dnc_global(self) -> list[dict[str, Any]]:
        with self.state._mutex:
            return _fetch_dicts(
                self.state._driver.execute("SELECT * FROM headroom_dnc_global ORDER BY created_at DESC")
            )

    def upsert_dnc_global(
        self,
        *,
        e164: str,
        reason: str = "",
        added_by: str = "local-admin",
        expires_at: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_dnc_global (e164, reason, added_by, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (e164) DO UPDATE SET
                        reason = excluded.reason,
                        added_by = excluded.added_by,
                        expires_at = excluded.expires_at
                    """
                ),
                (e164, reason[:200], added_by[:64], expires_at, now_s),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_dnc_global WHERE e164 = ?"), (e164,)))
        assert row is not None
        return row

    def delete_dnc_global(self, e164: str) -> bool:
        with self.state._transaction() as conn:
            cur = conn.execute(self._q("DELETE FROM headroom_dnc_global WHERE e164 = ?"), (e164,))
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def is_dnc_global(self, e164: str, now: datetime | None = None) -> dict[str, Any] | None:
        current = now or utc_now()
        with self.state._mutex:
            row = _fetch_one(
                self.state._driver.execute(self._q("SELECT * FROM headroom_dnc_global WHERE e164 = ?"), (e164,))
            )
        if row is None:
            return None
        exp = parse_iso(row.get("expires_at"))
        if exp is not None and exp <= current:
            return None
        return row

    # ---------------- Off-Hours Test-Number Bypass Allowlist ----------------

    def list_test_allowlist(self, *, active_only: bool = False, now: datetime | None = None) -> list[dict[str, Any]]:
        current = now or utc_now()
        with self.state._mutex:
            rows = _fetch_dicts(
                self.state._driver.execute("SELECT * FROM headroom_test_allowlist ORDER BY expires_at DESC")
            )
        if not active_only:
            return rows
        return [r for r in rows if (exp := parse_iso(r.get("expires_at"))) is not None and exp > current]

    def upsert_test_allowlist(
        self,
        *,
        e164: str,
        label: str,
        app_id: str | None,
        max_calls_per_hour: int,
        expires_at: str,
        added_by: str = "local-admin",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_s = iso_utc(now or utc_now()) or ""
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_test_allowlist (
                        e164, label, app_id, max_calls_per_hour, expires_at, added_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (e164) DO UPDATE SET
                        label = excluded.label,
                        app_id = excluded.app_id,
                        max_calls_per_hour = excluded.max_calls_per_hour,
                        expires_at = excluded.expires_at,
                        added_by = excluded.added_by
                    """
                ),
                (e164, label[:80], (app_id or None), max(1, min(60, int(max_calls_per_hour))), expires_at, added_by[:64], now_s),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_test_allowlist WHERE e164 = ?"), (e164,)))
        assert row is not None
        return row

    def delete_test_allowlist(self, e164: str) -> bool:
        with self.state._transaction() as conn:
            cur = conn.execute(self._q("DELETE FROM headroom_test_allowlist WHERE e164 = ?"), (e164,))
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def check_test_allowlist(
        self,
        e164: str,
        *,
        app_id: str,
        now: datetime | None = None,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        current = now or utc_now()
        with self.state._mutex:
            row = _fetch_one(
                self.state._driver.execute(self._q("SELECT * FROM headroom_test_allowlist WHERE e164 = ?"), (e164,))
            )
            if row is None:
                return False, None, ""
            exp = parse_iso(row.get("expires_at"))
            if exp is None or exp <= current:
                return False, row, "allowlist_expired"
            bound_app = row.get("app_id")
            if bound_app and str(bound_app) != app_id:
                return False, row, "allowlist_app_mismatch"
            since_s = iso_utc(current - timedelta(hours=1)) or ""
            cnt_row = _fetch_one(
                self.state._driver.execute(
                    self._q(
                        """
                        SELECT COUNT(*) AS cnt FROM headroom_calls
                        WHERE to_number = ? AND direction = 'outbound' AND created_at >= ?
                        """
                    ),
                    (e164, since_s),
                )
            )
            recent_cnt = int((cnt_row or {}).get("cnt") or 0)
            limit = int(row.get("max_calls_per_hour") or 5)
            if recent_cnt >= limit:
                return False, row, "allowlist_rate_exceeded"
        return True, row, ""

    # ---------------- Node Overrides ----------------

    def list_node_overrides(self) -> dict[str, dict[str, Any]]:
        with self.state._mutex:
            rows = _fetch_dicts(self.state._driver.execute("SELECT * FROM headroom_node_overrides"))
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            r["cordoned"] = bool(r.get("cordoned"))
            out[str(r["node_id"])] = r
        return out

    def get_node_override(self, node_id: str) -> dict[str, Any] | None:
        with self.state._mutex:
            row = _fetch_one(
                self.state._driver.execute(self._q("SELECT * FROM headroom_node_overrides WHERE node_id = ?"), (node_id,))
            )
        if row is not None:
            row["cordoned"] = bool(row.get("cordoned"))
        return row

    def upsert_node_override(
        self,
        node_id: str,
        fields: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_s = iso_utc(now or utc_now()) or ""
        existing = self.get_node_override(node_id) or {}
        cordoned = 1 if bool(fields.get("cordoned", existing.get("cordoned", False))) else 0
        req_cap = fields.get("requested_cap", existing.get("requested_cap"))
        prewarm_at = fields.get("prewarm_at", existing.get("prewarm_at"))
        emergency_at = fields.get("emergency_at", existing.get("emergency_at"))
        sip_ip = fields.get("sip_public_ip", existing.get("sip_public_ip"))
        manual_cap = fields.get("manual_verified_capacity", existing.get("manual_verified_capacity"))
        manual_note = str(fields.get("manual_capacity_note", existing.get("manual_capacity_note", "")) or "")[:200]
        with self.state._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_node_overrides (
                        node_id, cordoned, requested_cap, prewarm_at, emergency_at,
                        sip_public_ip, manual_verified_capacity, manual_capacity_note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (node_id) DO UPDATE SET
                        cordoned = excluded.cordoned,
                        requested_cap = excluded.requested_cap,
                        prewarm_at = excluded.prewarm_at,
                        emergency_at = excluded.emergency_at,
                        sip_public_ip = excluded.sip_public_ip,
                        manual_verified_capacity = excluded.manual_verified_capacity,
                        manual_capacity_note = excluded.manual_capacity_note,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    node_id,
                    cordoned,
                    int(req_cap) if req_cap not in (None, "") else None,
                    int(prewarm_at) if prewarm_at not in (None, "") else None,
                    int(emergency_at) if emergency_at not in (None, "") else None,
                    str(sip_ip).strip() if sip_ip not in (None, "") else None,
                    int(manual_cap) if manual_cap not in (None, "") else None,
                    manual_note,
                    now_s,
                ),
            )
        return self.get_node_override(node_id) or {"node_id": node_id}

    # ---------------- Paginated Calls Search ----------------

    def query_calls(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        app_id: str | None = None,
        tenant_id: str | None = None,
        direction: str | None = None,
        status: str | None = None,
        outcome: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if app_id:
            clauses.append("app_id = ?")
            params.append(app_id.strip())
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id.strip())
        if direction in ("inbound", "outbound"):
            clauses.append("direction = ?")
            params.append(direction)
        if status:
            clauses.append("status = ?")
            params.append(status.strip())
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome.strip())
        if date_from:
            clauses.append("ist_date >= ?")
            params.append(date_from.strip())
        if date_to:
            clauses.append("ist_date <= ?")
            params.append(date_to.strip())
        if search:
            pat = f"%{search.strip()}%"
            clauses.append("(call_id LIKE ? OR external_call_id LIKE ? OR from_number LIKE ? OR to_number LIKE ? OR outcome LIKE ?)")
            params.extend([pat, pat, pat, pat, pat])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(200, int(limit or 50)))
        off = max(0, int(offset or 0))
        with self.state._mutex:
            total_row = _fetch_one(
                self.state._driver.execute(self._q(f"SELECT COUNT(*) AS cnt FROM headroom_calls {where}"), tuple(params))
            )
            rows = _fetch_dicts(
                self.state._driver.execute(
                    self._q(
                        f"""
                        SELECT call_id, app_id, tenant_id, external_call_id, direction, status,
                               from_number, to_number, node_id, lease_id, routing_slot, room_name,
                               ist_date, language, outcome, failure_reason, extracted_data_json,
                               turns_json, recording_ref, duration_seconds, avg_latency_ms,
                               interrupted_turns, false_interrupts, answered_at, ended_at,
                               created_at, updated_at
                        FROM headroom_calls {where}
                        ORDER BY created_at DESC
                        LIMIT ? OFFSET ?
                        """
                    ),
                    tuple([*params, lim, off]),
                )
            )
            call_ids = [str(r["call_id"]) for r in rows]
            usage_by_call: dict[str, dict[str, Any]] = {}
            if call_ids:
                ph = ", ".join(["?"] * len(call_ids))
                u_rows = _fetch_dicts(
                    self.state._driver.execute(
                        self._q(
                            f"""
                            SELECT call_id, model, stt_audio_seconds, llm_input_tokens,
                                   llm_cached_tokens, llm_output_tokens, tts_characters,
                                   sip_minutes_billed, estimated_cost_inr, metrics_json
                            FROM headroom_usage_ledger
                            WHERE kind = 'voice_call' AND call_id IN ({ph})
                            """
                        ),
                        tuple(call_ids),
                    )
                )
                for ur in u_rows:
                    cid = str(ur["call_id"])
                    usage_by_call[cid] = {
                        "model": ur.get("model") or "",
                        "stt_audio_seconds": float(ur.get("stt_audio_seconds") or 0.0),
                        "llm_input_tokens": int(ur.get("llm_input_tokens") or 0),
                        "llm_cached_tokens": int(ur.get("llm_cached_tokens") or 0),
                        "llm_output_tokens": int(ur.get("llm_output_tokens") or 0),
                        "tts_characters": int(ur.get("tts_characters") or 0),
                        "sip_minutes_billed": float(ur.get("sip_minutes_billed") or 0.0),
                        "estimated_cost_inr": float(ur.get("estimated_cost_inr") or 0.0),
                        "metrics": _parse_json(ur.get("metrics_json"), {}),
                    }
        items: list[dict[str, Any]] = []
        for r in rows:
            cid = str(r["call_id"])
            items.append(
                {
                    "call_id": cid,
                    "app_id": str(r["app_id"]),
                    "tenant_id": str(r["tenant_id"]),
                    "external_call_id": str(r["external_call_id"]),
                    "direction": str(r["direction"]),
                    "status": str(r["status"]),
                    "from_number": str(r["from_number"]),
                    "to_number": str(r["to_number"]),
                    "node_id": r.get("node_id"),
                    "lease_id": r.get("lease_id"),
                    "routing_slot": r.get("routing_slot"),
                    "room_name": r.get("room_name"),
                    "ist_date": str(r["ist_date"]),
                    "language": str(r.get("language") or "English"),
                    "outcome": str(r.get("outcome") or ""),
                    "failure_reason": str(r.get("failure_reason") or ""),
                    "extracted_data": _parse_json(r.get("extracted_data_json"), {}),
                    "turns": _parse_json(r.get("turns_json"), []),
                    "has_recording": bool(r.get("recording_ref")),
                    "duration_seconds": int(r.get("duration_seconds") or 0),
                    "avg_latency_ms": float(r["avg_latency_ms"]) if r.get("avg_latency_ms") is not None else None,
                    "interrupted_turns": int(r.get("interrupted_turns") or 0),
                    "false_interrupts": int(r.get("false_interrupts") or 0),
                    "answered_at": r.get("answered_at"),
                    "ended_at": r.get("ended_at"),
                    "created_at": str(r.get("created_at") or ""),
                    "usage": usage_by_call.get(cid),
                }
            )
        return {"total": int((total_row or {}).get("cnt") or 0), "limit": lim, "offset": off, "items": items}
