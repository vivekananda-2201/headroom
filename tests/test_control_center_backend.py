"""Tests for Headroom v0.2.4 Control Center backend (policy, logs, telemetry, admin APIs)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer
import pytest

from headroom.api import create_app
from headroom.calls import CallOrchestrator
from headroom.config import Config
from headroom.controller import FleetController
from headroom.leases import NodeBusyError, utc_now
from headroom.log_stream import LogRingBufferHandler
from headroom.node.server import HeadroomNodeService, build_log_command, create_node_app
from headroom.pacing import GlobalPacer
from headroom.platform_store import PlatformStore
from headroom.policy import RuntimePolicy, RuntimePolicyManager, evaluate_policy, validate_policy_payload
from headroom.recordings import RecordingStore
from headroom.security import generate_app_credentials
from headroom.store import create_store
from headroom.webhooks import WebhookDispatcher

IST = ZoneInfo("Asia/Kolkata")


def _make_config(tmp_path: Path) -> Config:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
server:
  host: 127.0.0.1
  port: 8090
  manage_power: true
  auth:
    require_auth: true
    admin_token_env: TEST_ADMIN_TOKEN
    workload_token_envs: {{}}
store:
  backend: sqlite
  sqlite_path: {tmp_path / 'headroom.db'}
schedule:
  enabled: true
  timezone: Asia/Kolkata
  warm_at: "07:50"
  open_at: "08:00"
  close_at: "19:00"
  weekdays: [0, 1, 2, 3, 4, 5, 6]
scaling:
  min_warm_nodes: 1
  off_hours_min_warm_nodes: 1
  reserved_inbound_slots: 2
  idle_minutes: 20
qualification:
  discovery_ceiling: 15
  setup_timeout_seconds: 35
  duration_seconds: 60
  required_media_passes: 2
  p95_reply_ms: 3000
  max_cpu_fraction: 0.80
  max_memory_fraction: 0.80
  auto_qualify: false
  writeback_to_config: false
  runner: ["python3", "-c", "pass"]
  report_dir: {tmp_path / 'reports'}
nodes:
  - id: voice-01
    host: 10.0.0.5
    port: 5091
    scheme: https
    token_env: TEST_NODE_TOKEN
    unified_node_port: 5097
    unified_node_scheme: https
    unified_node_token_env: TEST_UNI_TOKEN
    provider:
      type: static
platform:
  enabled: true
  recordings_dir: {tmp_path / 'recordings'}
""",
        encoding="utf-8",
    )
    return Config.read(cfg_path)


def test_policy_defaults_have_empty_days_off_and_holiday_modes(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    defaults = RuntimePolicy.defaults_from_config(cfg)
    # Guard 1: all 7 weekdays open -> days_off MUST be empty (never block Sunday by default).
    assert defaults.days_off == ()
    assert defaults.block_outbound_on_holiday is True

    # Sunday 2026-12-20 10:00 IST must be in_service under defaults.
    sun_10 = datetime(2026, 12, 20, 10, 0, tzinfo=IST).astimezone(timezone.utc)
    st_sun = evaluate_policy(defaults, sun_10)
    assert st_sun.current_mode == "in_service"
    assert st_sun.outbound_allowed is True
    assert st_sun.effective_min_warm_nodes == 1
    assert st_sun.next_transition_at_ist is not None

    # Holiday off_hours blocks outbound (when block_outbound_on_holiday=True) while keeping warm floor.
    pol_hol = validate_policy_payload(
        {
            "holidays": [{"date": "2026-12-25", "name": "Christmas", "mode": "off_hours"}],
            "days_off": ["sun"],
            "days_off_mode": "full_shutdown",
        },
        defaults=defaults,
        total_capacity=14,
    )
    xmas = datetime(2026, 12, 25, 11, 0, tzinfo=IST).astimezone(timezone.utc)
    st_xmas = evaluate_policy(pol_hol, xmas)
    assert st_xmas.current_mode == "off_hours"
    assert st_xmas.active_holiday_name == "Christmas"
    assert st_xmas.effective_min_warm_nodes == 1
    assert st_xmas.outbound_allowed is False
    assert st_xmas.outbound_block_reason == "holiday_off_hours"

    # Weekday day_off with full_shutdown sets warm floor 0 and blocks outbound with holiday_shutdown.
    st_dayoff = evaluate_policy(pol_hol, sun_10)
    assert st_dayoff.current_mode == "full_shutdown"
    assert st_dayoff.effective_min_warm_nodes == 0
    assert st_dayoff.outbound_allowed is False
    assert st_dayoff.outbound_block_reason == "holiday_shutdown"

    # force_mode with past expiry automatically reverts to normal schedule.
    pol_force_exp = validate_policy_payload(
        {
            "force_mode": "force_full_shutdown",
            "force_mode_expires_at": "2026-12-20T03:00:00+00:00",
        },
        defaults=defaults,
    )
    st_exp = evaluate_policy(pol_force_exp, sun_10)
    assert st_exp.current_mode == "in_service"

    # Rejects reserved_inbound_slots > total_capacity.
    with pytest.raises(ValueError, match="reserved_inbound_slots"):
        validate_policy_payload({"scaling": {"reserved_inbound_slots": 20}}, defaults=defaults, total_capacity=14)


def test_policy_persists_in_sqlite_and_hot_updates_pacer(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store1 = create_store(cfg)
    store1.ensure_schema()
    pacer = GlobalPacer(max_cps=1.0, max_concurrent=3)
    mgr1 = RuntimePolicyManager(cfg, store1, pacer=pacer)
    mgr1.update(
        {
            "days_off": ["sat"],
            "pacing": {"vobiz_max_cps": 2.5, "vobiz_max_concurrent_calls": 6},
            "scaling": {"manage_power": False, "min_warm_nodes": 1, "off_hours_min_warm_nodes": 0, "reserved_inbound_slots": 1, "idle_minutes": 15},
        },
        total_capacity=10,
    )
    assert pacer.max_cps == 2.5
    assert pacer.max_concurrent == 6
    store1.close()

    # Re-open SQLite and confirm persistence.
    store2 = create_store(cfg)
    mgr2 = RuntimePolicyManager(cfg, store2)
    loaded = mgr2.refresh()
    assert loaded.days_off == ("sat",)
    assert loaded.scaling.manage_power is False
    assert loaded.pacing.vobiz_max_concurrent_calls == 6
    store2.close()


@pytest.mark.asyncio
async def test_log_ring_buffer_filters_and_drop_oldest() -> None:
    handler = LogRingBufferHandler(maxlen=100, subscriber_queue_size=16)
    token = handler.subscribe()
    _, q = token
    lg = logging.getLogger("headroom.test.logs")
    lg.setLevel(logging.DEBUG)
    lg.addHandler(handler)
    try:
        for i in range(25):
            if i % 5 == 0:
                lg.error("boom %d", i)
            else:
                lg.info("tick %d", i)
        # Flush scheduled loop callbacks; drop-oldest keeps queue bounded at 16 without blocking.
        await asyncio.sleep(0)
        assert q.qsize() == 16
        errs = handler.history(limit=50, level="ERROR", search="boom")
        assert len(errs) == 5
        assert all(e["level"] == "ERROR" for e in errs)
    finally:
        lg.removeHandler(handler)
        handler.unsubscribe(token)


@pytest.mark.asyncio
async def test_node_logs_allowlist_and_ready_telemetry() -> None:
    with pytest.raises(ValueError):
        build_log_command("headroom-node; rm -rf /", 50)
    assert build_log_command("headroom-voice", 9999)[-4:] == ["1000", "--no-pager", "-o", "short-iso"]

    svc = HeadroomNodeService(token="t" * 24, worker_port=8085, lk_api=AsyncMock(), http_client=AsyncMock())
    svc.sip_public_ip = "203.0.113.10"
    svc.outbound_trunk_id = "ST_test"
    svc._worker_alive = AsyncMock(return_value=True)
    app = create_node_app(svc)
    async with TestClient(TestServer(app)) as client:
        hdr = {"Authorization": f"Bearer {'t' * 24}"}
        r_ready = await client.get("/internal/v1/ready", headers=hdr)
        assert r_ready.status == 200
        body = await r_ready.json()
        for key in ("cpu_percent", "ram_used_mb", "ram_total_mb", "disk_free_gb", "load_1m"):
            assert key in body
        r_bad = await client.get("/internal/v1/logs?service=sshd", headers=hdr)
        assert r_bad.status == 400


@pytest.mark.asyncio
async def test_admin_endpoints_overview_manual_stop_409_holiday_outbound_and_outbox_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_ADMIN_TOKEN", "adm_" + "x" * 24)
    cfg = _make_config(tmp_path)
    store = create_store(cfg)
    store.ensure_schema()
    now = utc_now()
    store.sync_config_nodes(cfg.nodes, now)

    fake_power = MagicMock()
    fake_power.describe.return_value = SimpleNamespace(state="RUNNING", machine_type="e2-highcpu-16")
    fake_nodes = AsyncMock()
    fake_nodes.ready.return_value = SimpleNamespace(
        usable=True, ready=True, draining=False, boot_id="b1", release="0.2.4", worker_limit=15, active_calls=1,
        to_health_dict=lambda: {"usable": True, "ready": True, "draining": False, "boot_id": "b1", "release": "0.2.4", "worker_limit": 15, "active_calls": 1},
    )
    fake_nodes.ready_raw.return_value = {
        "cpu_percent": 12.5, "ram_used_mb": 1024, "ram_total_mb": 16000, "disk_free_gb": 42.1, "load_1m": 0.4, "active_calls": 1, "version": "0.2.4",
    }
    fake_nodes.drain.return_value = SimpleNamespace(draining=True, active_calls=1)

    policy_mgr = RuntimePolicyManager(cfg, store)
    pstore = PlatformStore(store)
    pacer = GlobalPacer(max_cps=1.0, max_concurrent=3)
    policy_mgr.attach_pacer(pacer)
    ctrl = FleetController(cfg, store, power=fake_power, node_client=fake_nodes, policy_manager=policy_mgr)
    await ctrl.refresh_node(cfg.nodes[0], now, True)

    api_key, prefix, key_hash, wh_secret = generate_app_credentials("demo")
    pstore.upsert_app(
        app_id="demo", name="Demo App", api_key_prefix=prefix, api_key_hash=key_hash,
        webhook_secret=wh_secret, allowed_webhook_hosts=["http://127.0.0.1:9999"],
        default_complete_url="http://127.0.0.1:9999/done", rate_limit_cps=1.0, max_concurrent_calls=3, trai_enforce=True,
    )
    pstore.upsert_number(e164="+918064260001", app_id="demo", label="Main", direction="both", daily_limit=250)
    ev = pstore.enqueue_outbox(
        app_id="demo", call_id="hrc_1", event_type="call.completed",
        target_url="http://127.0.0.1:9999/done", payload={"ok": True}, now=now,
    )
    pstore.mark_outbox_failed(ev, attempts=1, max_attempts=8, http_status=500, error="boom", now=now)

    log_handler = LogRingBufferHandler()
    webhooks = WebhookDispatcher(pstore)
    recordings = RecordingStore(cfg.platform)
    calls = CallOrchestrator(cfg, pstore, ctrl, pacer, webhooks, recordings, policy_manager=policy_mgr)
    app = create_app(
        cfg, store, ctrl, {"running": True, "is_leader": True},
        platform_services={
            "pstore": pstore, "calls": calls, "webhooks": webhooks, "recordings": recordings,
            "ai_service": MagicMock(), "policy_manager": policy_mgr, "log_handler": log_handler,
        },
    )

    try:
        async with TestClient(TestServer(app)) as client:
            # Unauthorized -> 403
            assert (await client.get("/v1/admin/overview")).status == 403
            hdr = {"Authorization": f"Bearer adm_{'x' * 24}"}

            ov = await client.get("/v1/admin/overview", headers=hdr)
            assert ov.status == 200
            ov_j = await ov.json()
            assert ov_j["nodes"][0]["telemetry"]["cpu_percent"] == 12.5
            assert len(ov_j["routing_slots"]) == 30
            assert len(ov_j["outbox"]) == 1

            # Manual stop refuses with 409 when active_calls == 1 and drain_first=False.
            r_stop_409 = await client.post("/v1/admin/nodes/voice-01/stop", headers=hdr, json={"drain_first": False})
            assert r_stop_409.status == 409

            # With drain_first=True returns draining + Guard 4 reboot warning.
            r_stop_df = await client.post("/v1/admin/nodes/voice-01/stop", headers=hdr, json={"drain_first": True})
            assert r_stop_df.status == 200
            df_j = await r_stop_df.json()
            assert df_j["status"] == "draining"
            assert df_j["warning"] is not None

            # Outbox retry resets delivery to pending.
            r_retry = await client.post(f"/v1/admin/outbox/{ev}/retry", headers=hdr)
            assert r_retry.status == 200
            assert (await r_retry.json())["status"] == "pending"

            # Force full shutdown blocks outbound call with 422 holiday_shutdown.
            r_pol = await client.put("/v1/admin/policy", headers=hdr, json={"force_mode": "force_full_shutdown"})
            assert r_pol.status == 200
            r_out = await client.post(
                "/v1/calls/outbound",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"external_call_id": "ext_1", "tenant_id": "t1", "to": "+919876543210", "blueprint": {}},
            )
            assert r_out.status == 422
            assert (await r_out.json())["error"] == "holiday_shutdown"
    finally:
        await webhooks.close()
        store.close()
