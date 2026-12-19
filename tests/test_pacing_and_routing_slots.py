"""Tests for Guard 1 pacing (no double-counting), IST daily limits, and LRU routing slots."""

from datetime import datetime, timezone
from pathlib import Path

from headroom.blueprint import normalize_blueprint
from headroom.leases import NoCapacityError
from headroom.pacing import GlobalPacer
from headroom.platform_store import PlatformStore
from headroom.security import generate_app_credentials
from headroom.store import _SQLiteDriver, StateStore
import pytest


def _setup_store(tmp_path: Path) -> tuple[StateStore, PlatformStore, dict]:
    driver = _SQLiteDriver(str(tmp_path / "headroom.db"))
    store = StateStore(driver)
    store.ensure_schema(slot_start=770001, slot_count=3)
    now = datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc)  # 09:30 IST
    with store._transaction() as conn:
        conn.execute(
            """
            INSERT INTO headroom_nodes (
                node_id, identity_hash, verified_capacity, power_state, usable, ready,
                node_draining, draining, admin_draining, qualifying, boot_id, updated_at
            ) VALUES ('voice-01', 'ih1', 10, 'RUNNING', 1, 1, 0, 0, 0, 0, 'b1', ?)
            """,
            (now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),),
        )
    pstore = PlatformStore(store)
    _, pfx, hsh, sec = generate_app_credentials("marketing")
    app = pstore.upsert_app(
        app_id="marketing",
        name="Marketing",
        api_key_prefix=pfx,
        api_key_hash=hsh,
        webhook_secret=sec,
        allowed_webhook_hosts=["http://127.0.0.1:5095"],
        now=now,
    )
    return store, pstore, app


def test_pacing_no_double_counting_and_cps(tmp_path: Path) -> None:
    store, pstore, _app = _setup_store(tmp_path)
    now = datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc)

    # Create 1 active unified call holding 1 lease -> effective_inflight MUST be 1, NOT 2!
    lease = store.acquire_lease(
        node_order=("voice-01",),
        direction="outbound",
        workload="marketing",
        external_id="ext_1",
        active_ttl_seconds=600,
        provisional=False,
        provisional_ttl_seconds=25,
        reserved_inbound_slots=0,
        retry_after_seconds=10,
        now=now,
    ).lease
    pstore.create_outbound_call(
        app_id="marketing",
        tenant_id="t1",
        external_call_id="ext_1",
        from_number="+918064269997",
        to_number="+919876543210",
        node_id="voice-01",
        lease_id=lease.lease_id,
        blueprint=normalize_blueprint({}),
        variables={},
        caller_history="",
        tool_webhooks=[],
        on_complete_url="",
        metadata={},
        max_duration_seconds=600,
        now=now,
    )
    global_in, app_in = pstore.inflight_counts(app_id="marketing", now=now)
    assert global_in == 1
    assert app_in == 1

    # Add 2 legacy leases (total 3 = Vobiz cap).
    for i in (2, 3):
        store.acquire_lease(
            node_order=("voice-01",),
            direction="outbound",
            workload="collections",
            external_id=f"col_{i}",
            active_ttl_seconds=600,
            provisional=False,
            provisional_ttl_seconds=25,
            reserved_inbound_slots=0,
            retry_after_seconds=10,
            now=now,
        )
    global_in2, app_in2 = pstore.inflight_counts(app_id="marketing", now=now)
    assert global_in2 == 3
    assert app_in2 == 1

    pacer = GlobalPacer(max_cps=1.0, max_concurrent=3)
    ok, reason, _ = pacer.check_and_reserve_cps(effective_inflight=global_in2, now_mono=10.0)
    assert ok is False and reason == "pacing_limit"

    ok1, _, _ = pacer.check_and_reserve_cps(effective_inflight=1, now_mono=10.0)
    ok2, reason2, _ = pacer.check_and_reserve_cps(effective_inflight=1, now_mono=10.2)
    ok3, _, _ = pacer.check_and_reserve_cps(effective_inflight=1, now_mono=11.1)
    assert ok1 is True and ok2 is False and reason2 == "pacing_limit" and ok3 is True
    store.close()


def test_ist_daily_limit_rollover(tmp_path: Path) -> None:
    store, pstore, _app = _setup_store(tmp_path)
    pstore.upsert_number(e164="+918064269997", app_id="marketing", daily_limit=1)

    # 2026-12-19T18:20Z = 2026-12-19 23:50 IST (day 19)
    t_before = datetime(2026, 12, 19, 18, 20, tzinfo=timezone.utc)
    # 2026-12-19T18:40Z = 2026-12-20 00:10 IST (day 20, SAME UTC day!)
    t_after = datetime(2026, 12, 19, 18, 40, tzinfo=timezone.utc)

    assert pstore.pick_outbound_number(app_id="marketing", preferred_e164=None, now=t_before) is not None
    pstore.create_outbound_call(
        app_id="marketing",
        tenant_id="t1",
        external_call_id="c1",
        from_number="+918064269997",
        to_number="+919876543210",
        node_id="voice-01",
        lease_id="ls_1",
        blueprint=normalize_blueprint({}),
        variables={},
        caller_history="",
        tool_webhooks=[],
        on_complete_url="",
        metadata={},
        max_duration_seconds=600,
        now=t_before,
    )
    assert pstore.pick_outbound_number(app_id="marketing", preferred_e164=None, now=t_before) is None
    # After IST midnight rollover, same UTC date becomes eligible again!
    assert pstore.pick_outbound_number(app_id="marketing", preferred_e164=None, now=t_after) is not None
    store.close()


def test_routing_slots_lru_exhaustion_and_claim(tmp_path: Path) -> None:
    store, pstore, _app = _setup_store(tmp_path)
    t0 = datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc)
    reserved_slots = []
    for i in range(3):
        call, _lease, slot, _wake = pstore.reserve_inbound_call_and_slot(
            node_order=("voice-01",),
            app_id="marketing",
            tenant_id="t1",
            external_call_id=f"in_{i}",
            from_number="+919876543210",
            to_number="+918064269997",
            blueprint=normalize_blueprint({}, direction="inbound"),
            variables={},
            caller_history="",
            tool_webhooks=[],
            on_complete_url="",
            metadata={},
            max_duration_seconds=300,
            reserved_inbound_slots=0,
            retry_after_seconds=5,
            provisional_ttl_seconds=25,
            routing_slot_ttl_seconds=30,
            active_ttl_seconds=480,
            now=t0,
        )
        reserved_slots.append((call["call_id"], slot))

    assert [s for _, s in reserved_slots] == ["770001", "770002", "770003"]
    with pytest.raises(NoCapacityError):
        pstore.reserve_inbound_call_and_slot(
            node_order=("voice-01",),
            app_id="marketing",
            tenant_id="t1",
            external_call_id="in_overflow",
            from_number="+919876543210",
            to_number="+918064269997",
            blueprint=normalize_blueprint({}, direction="inbound"),
            variables={},
            caller_history="",
            tool_webhooks=[],
            on_complete_url="",
            metadata={},
            max_duration_seconds=300,
            reserved_inbound_slots=0,
            retry_after_seconds=5,
            provisional_ttl_seconds=25,
            routing_slot_ttl_seconds=30,
            active_ttl_seconds=480,
            now=t0,
        )

    # Claiming frees slot immediately and updates released_at.
    claimed = pstore.claim_call_for_worker(routing_slot="+770001", room_name="hrc-in-1", now=t0)
    assert claimed is not None and claimed["call_id"] == reserved_slots[0][0]
    slots_after = {s["slot_number"]: s["state"] for s in pstore.list_routing_slots()}
    assert slots_after["770001"] == "free"
    assert slots_after["770002"] == "reserved"
    store.close()
