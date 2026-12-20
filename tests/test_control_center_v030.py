"""Comprehensive tests for Headroom Control Center v0.3.0 and all 5 production guards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import TestClient, TestServer
import httpx
import pytest

from headroom.ai import AiService
from headroom.api import create_app
from headroom.audit import redact_secrets
from headroom.calls import CallOrchestrator
from headroom.config import Config
from headroom.controller import FleetController
from headroom.node.server import HeadroomNodeService, create_node_app
from headroom.pacing import GlobalPacer
from headroom.platform_store import PlatformStore
from headroom.policy import RuntimePolicyManager
from headroom.recordings import RecordingStore
from headroom.security import generate_app_credentials, sign_recording_token
from headroom.store import StateStore, _SQLiteDriver
from headroom.webhooks import WebhookDispatcher


def _make_config(tmp_path: Path) -> Config:
    cfg_path = tmp_path / "headroom.yaml"
    cfg_path.write_text(
        f"""
server:
  host: 127.0.0.1
  port: 8090
  manage_power: false
  auth:
    require_auth: true
    admin_token_env: TEST_ADMIN_TOK
store:
  backend: sqlite
  sqlite_path: "{tmp_path / 'hr.db'}"
scaling:
  min_warm_nodes: 0
  off_hours_min_warm_nodes: 0
  reserved_inbound_slots: 1
  idle_minutes: 20
qualification:
  runner: ["true"]
  report_dir: "{tmp_path / 'reports'}"
schedule:
  timezone: Asia/Kolkata
  open_at: "08:00"
  close_at: "19:00"
platform:
  enabled: true
  recordings_dir: "{tmp_path / 'recs'}"
  routing_slot_start: 770001
  routing_slot_count: 4
nodes:
  - id: node-1
    host: 127.0.0.1
    port: 5097
    unified_node_port: 5097
    scheme: http
    sip_public_ip: 203.0.113.10
    provider:
      type: static
""",
        encoding="utf-8",
    )
    return Config.read(cfg_path)


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TEST_ADMIN_TOK", "adm_secret_token_v030_xyz")
    monkeypatch.setenv("HEADROOM_WORKER_TOKEN", "wrk_secret_token_v030_xyz")
    cfg = _make_config(tmp_path)
    store = StateStore(_SQLiteDriver(str(tmp_path / "hr.db")))
    store.ensure_schema(slot_start=770001, slot_count=4)
    now = datetime.now(timezone.utc)
    with store._transaction() as conn:
        conn.execute(
            """
            INSERT INTO headroom_nodes (
                node_id, identity_hash, verified_capacity, verified_fingerprint, power_state,
                machine_type, usable, ready, node_draining, draining, admin_draining,
                qualifying, boot_id, release_tag, worker_limit, updated_at
            ) VALUES ('node-1', 'ih1', 8, 'fp1', 'RUNNING', 'test', 1, 1, 0, 0, 0, 0, 'boot-1', '0.3.0', 10, ?)
            """,
            (now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),),
        )
    pstore = PlatformStore(store)
    pacer = GlobalPacer(max_cps=5.0, max_concurrent=10)
    pm = RuntimePolicyManager(cfg, store, pacer=pacer)
    node_client = MagicMock()
    node_client.dispatch_job = AsyncMock(return_value={"status": "dialing", "room_name": "hrc-out-test"})
    node_client.hangup_call = AsyncMock(return_value={"ok": True, "room_name": "hrc-out-1"})
    node_client.transfer_call = AsyncMock(return_value={"ok": True, "transferred_to": "tel:+919876543210"})
    node_client.list_trunks = AsyncMock(return_value={"inbound": [], "outbound": [], "dispatch_rules": []})
    node_client.sync_trunks = AsyncMock(return_value={"inbound_trunk_id": "ST_IN_1"})
    ctrl = FleetController(cfg, store, node_client=node_client, policy_manager=pm)
    recs = RecordingStore(cfg.platform)
    wh = WebhookDispatcher(pstore)
    calls = CallOrchestrator(cfg, pstore, ctrl, pacer, wh, recs, policy_manager=pm)
    ai = AiService(cfg.ai, cfg.pricing, pstore)
    rt = {"running": True, "is_leader": True, "in_service": True, "ready_nodes": 1}
    web_app = create_app(
        cfg,
        store,
        ctrl,
        rt,
        platform_services={
            "pstore": pstore,
            "calls": calls,
            "webhooks": wh,
            "recordings": recs,
            "ai_service": ai,
            "policy_manager": pm,
        },
    )
    return web_app, store, pstore, pm, recs, node_client


@pytest.mark.asyncio
async def test_legacy_policy_compat_safe_lock_kill_switch_and_import_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_app, store, pstore, pm, _, _ = _setup_app(tmp_path, monkeypatch)
    # Seed old v0.2.4 policy JSON (missing maintenance_windows/kill_switches/vobiz_xml/governance).
    store.set_kv(
        "runtime_policy",
        {
            "timezone": "Asia/Kolkata",
            "service_start": "08:00",
            "service_end": "19:00",
            "warmup_minutes_before": 10,
            "days_off": [],
            "days_off_mode": "off_hours",
            "block_outbound_on_holiday": True,
            "holidays": [],
            "scaling": {"manage_power": False, "min_warm_nodes": 0, "off_hours_min_warm_nodes": 0, "reserved_inbound_slots": 1, "idle_minutes": 20},
            "pacing": {"vobiz_max_cps": 1.0, "vobiz_max_concurrent_calls": 3},
            "force_mode": None,
            "force_mode_expires_at": None,
        },
        datetime.now(timezone.utc),
    )
    pol = pm.refresh()
    assert pol.kill_switches.pause_outbound is False
    assert pol.governance.read_only_safe_lock is False
    assert pol.pacing.caller_id_strategy == "least_used"

    adm = {"Authorization": "Bearer adm_secret_token_v030_xyz", "X-Headroom-Actor": "vicky-ops"}
    async with TestClient(TestServer(web_app)) as client:
        # Bad import rejected by validate_policy_payload (Guard 4).
        bad_imp = await client.post("/v1/admin/policy/import", headers=adm, json={"policy": {"service_start": "99:99"}})
        assert bad_imp.status == 400

        # Enable read-only safe lock.
        lk = await client.post("/v1/admin/governance/safe-lock", headers=adm, json={"enabled": True})
        assert lk.status == 200

        # Normal mutation blocked with 423 Locked.
        blocked = await client.post("/v1/admin/dnc-global", headers=adm, json={"e164": "+919876543210", "reason": "test"})
        assert blocked.status == 423

        # Emergency kill-switch update STILL allowed while safe lock is enabled.
        ks = await client.put("/v1/admin/policy", headers=adm, json={"kill_switches": {"pause_outbound": True, "pause_inbound": False, "maintenance_message": "Maintenance"}})
        assert ks.status == 200
        assert (await ks.json())["policy"]["kill_switches"]["pause_outbound"] is True

        # Unlock works & audit trail records actor + redacted diffs.
        ulk = await client.post("/v1/admin/governance/safe-lock", headers=adm, json={"enabled": False})
        assert ulk.status == 200
        aud = await client.get("/v1/admin/audit?limit=20", headers=adm)
        assert aud.status == 200
        aud_items = (await aud.json())["items"]
        assert any(i["actor"] == "vicky-ops" and i["action"] == "policy.kill_switch" for i in aud_items)

        # Metadata URL blocked on app CRUD (Guard 4).
        meta = await client.post(
            "/v1/admin/apps",
            headers=adm,
            json={"app_id": "badapp", "name": "Bad", "allowed_webhook_hosts": ["http://169.254.169.254/latest"]},
        )
        assert meta.status == 400
    assert redact_secrets({"api_key": "secret123", "ok": "yes"}) == {"api_key": "[REDACTED]", "ok": "yes"}


@pytest.mark.asyncio
async def test_allowlist_dnc_effective_policy_and_daily_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_app, _, pstore, pm, _, _ = _setup_app(tmp_path, monkeypatch)
    adm = {"Authorization": "Bearer adm_secret_token_v030_xyz"}
    api_key, prefix, key_hash, wh_secret = generate_app_credentials("mkt")
    pstore.upsert_app(
        app_id="mkt", name="Marketing", api_key_prefix=prefix, api_key_hash=key_hash,
        webhook_secret=wh_secret, allowed_webhook_hosts=["http://127.0.0.1:5095"],
        trai_enforce=True, rate_limit_cps=10.0,
    )
    pstore.upsert_number(e164="+918000000001", app_id="mkt", direction="both", daily_limit=1)
    # Force off-hours so allowlist is exercised deterministically (high CPS for fast test execution).
    pm.update({**pm.current.to_dict(), "force_mode": "force_off_hours", "pacing": {**pm.current.pacing.to_dict(), "vobiz_max_cps": 10.0, "vobiz_max_concurrent_calls": 10}})

    async with TestClient(TestServer(web_app)) as client:
        # Effective policy requires app key.
        assert (await client.get("/v1/policy/effective")).status == 401
        eff = await client.get("/v1/policy/effective", headers={"Authorization": f"Bearer {api_key}"})
        assert eff.status == 200
        assert (await eff.json())["state"]["outbound_allowed"] is False

        # Non-allowlisted outbound blocked (422).
        r_blk = await client.post(
            "/v1/calls/outbound",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"external_call_id": "e1", "tenant_id": "t1", "to": "+919876543210", "blueprint": {"identity": {"agent_name": "A"}}},
        )
        assert r_blk.status == 422

        # Add +919876543210 to off-hours test allowlist (2 calls/hr).
        al = await client.post(
            "/v1/admin/test-allowlist",
            headers=adm,
            json={"e164": "+919876543210", "label": "QA", "app_id": "mkt", "ttl_minutes": 30, "max_calls_per_hour": 2},
        )
        assert al.status == 201

        r_ok = await client.post(
            "/v1/calls/outbound",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"external_call_id": "e2", "tenant_id": "t1", "to": "+919876543210", "blueprint": {"identity": {"agent_name": "A"}}},
        )
        assert r_ok.status == 202

        # Daily limit reached until reset.
        r_lim = await client.post(
            "/v1/calls/outbound",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"external_call_id": "e3", "tenant_id": "t1", "to": "+919876543210", "blueprint": {"identity": {"agent_name": "A"}}},
        )
        assert r_lim.status == 400
        rst = await client.post("/v1/admin/numbers/%2B918000000001/reset-daily", headers=adm, json={"reason": "QA"})
        assert rst.status == 200 and (await rst.json())["calls_today"] == 0

        # After daily reset, second call within 2/hr succeeds.
        r_ok2 = await client.post(
            "/v1/calls/outbound",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"external_call_id": "e3b", "tenant_id": "t1", "to": "+919876543210", "blueprint": {"identity": {"agent_name": "A"}}},
        )
        assert r_ok2.status == 202

        # Hourly cap (2/hr) now blocks third call even after daily reset!
        await client.post("/v1/admin/numbers/%2B918000000001/reset-daily", headers=adm, json={"reason": "QA2"})
        r_cap = await client.post(
            "/v1/calls/outbound",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"external_call_id": "e4", "tenant_id": "t1", "to": "+919876543210", "blueprint": {"identity": {"agent_name": "A"}}},
        )
        assert r_cap.status == 422

        # Global DNC blocks even in force_in_service.
        pm.update({**pm.current.to_dict(), "force_mode": "force_in_service"})
        await client.post("/v1/admin/dnc-global", headers=adm, json={"e164": "+919876543210", "reason": "stop"})
        r_dnc = await client.post(
            "/v1/calls/outbound",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"external_call_id": "e5", "tenant_id": "t1", "to": "+919876543210", "blueprint": {"identity": {"agent_name": "A"}}},
        )
        assert r_dnc.status == 422 and (await r_dnc.json())["error"] == "global_dnc_blocked"


@pytest.mark.asyncio
async def test_recording_signed_url_hangup_vs_force_fail_and_safe_slot_resize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_app, store, pstore, _, recs, node_client = _setup_app(tmp_path, monkeypatch)
    adm = {"Authorization": "Bearer adm_secret_token_v030_xyz"}
    _, prefix, key_hash, wh_secret = generate_app_credentials("mkt")
    pstore.upsert_app(
        app_id="mkt", name="Marketing", api_key_prefix=prefix, api_key_hash=key_hash,
        webhook_secret=wh_secret, allowed_webhook_hosts=["http://127.0.0.1:5095"],
    )
    now = datetime.now(timezone.utc)
    lease = store.acquire_lease(
        node_order=("node-1",), direction="outbound", workload="mkt", external_id="ext_h1",
        active_ttl_seconds=600, provisional=False, provisional_ttl_seconds=20, reserved_inbound_slots=1,
        retry_after_seconds=10, preferred_node_id=None, now=now,
    ).lease
    call = pstore.create_outbound_call(
        app_id="mkt", tenant_id="t1", external_call_id="ext_h1",
        from_number="+918000000001", to_number="+919876543210",
        node_id="node-1", lease_id=lease.lease_id, blueprint={}, variables={}, caller_history="",
        tool_webhooks=[], on_complete_url="http://127.0.0.1:5095/done", metadata={}, max_duration_seconds=300, now=now,
    )
    rec_path = recs.save_local_sync("mkt", call["call_id"], b"OggS" + b"X" * 200)
    pstore.set_call_recording(call["call_id"], str(rec_path), now)

    # Mark slot 770004 reserved to test Guard 3.
    store._driver.execute("UPDATE headroom_routing_slots SET state='reserved', call_id='c_busy' WHERE slot_number='770004'")
    store._driver.commit()

    async with TestClient(TestServer(web_app)) as client:
        # Guard 1: signed admin recording URL with Range 206 + rejects app webhook_secret sig.
        ru = await client.post(f"/v1/admin/calls/{call['call_id']}/recording-url", headers=adm)
        assert ru.status == 200
        signed_path = (await ru.json())["url"].removeprefix("/api")
        audio = await client.get(signed_path, headers={"Range": "bytes=0-15"})
        assert audio.status == 206
        assert (await audio.read())[:4] == b"OggS"

        exp_bad = int((now + timedelta(minutes=5)).timestamp())
        forged_sig = sign_recording_token(wh_secret, call["call_id"], exp_bad)
        bad_audio = await client.get(f"/v1/admin/calls/{call['call_id']}/recording?exp={exp_bad}&sig={forged_sig}")
        assert bad_audio.status == 403

        # Guard 2: clean hangup ONLY deletes LiveKit room (call remains non-terminal).
        hu = await client.post(f"/v1/admin/calls/{call['call_id']}/hangup", headers=adm)
        assert hu.status == 200
        node_client.hangup_call.assert_awaited_once()
        assert pstore.get_call(call["call_id"])["status"] == "dialing"

        # Guard 2: force-fail marks failed & releases lease immediately.
        ff = await client.post(f"/v1/admin/calls/{call['call_id']}/force-fail", headers=adm, json={"reason": "wedged"})
        assert ff.status == 200
        assert pstore.get_call(call["call_id"])["status"] == "failed"
        assert store.list_leases(state_filter="live", now=now) == []

        # Guard 3: resize refuses shrinking occupied slot 770004 with 409.
        rs_bad = await client.post("/v1/admin/routing-slots/resize", headers=adm, json={"start": 770001, "count": 2})
        assert rs_bad.status == 409

        # Release slot 770004, then expand 770001..770006 -> triggers trunk sync.
        assert (await client.post("/v1/admin/routing-slots/770004/release", headers=adm)).status == 200
        rs_ok = await client.post("/v1/admin/routing-slots/resize", headers=adm, json={"start": 770001, "count": 6})
        assert rs_ok.status == 200
        assert len((await rs_ok.json())["added"]) == 2
        node_client.sync_trunks.assert_awaited_once()


@pytest.mark.asyncio
async def test_node_trunks_redacts_passwords_and_hangup_deletes_room(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)
        def HasField(self, name):
            return name in self.__dict__

    fake_api = SimpleNamespace(
        ListSIPInboundTrunkRequest=lambda **kw: _Obj(**kw),
        ListSIPOutboundTrunkRequest=lambda **kw: _Obj(**kw),
        ListSIPDispatchRuleRequest=lambda **kw: _Obj(**kw),
        DeleteRoomRequest=lambda **kw: _Obj(**kw),
    )
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace(api=fake_api))
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    lk = MagicMock()
    lk.sip.list_inbound_trunk = AsyncMock(return_value=_Obj(items=[_Obj(sip_trunk_id="ST_IN", name="headroom-inbound-sip", numbers=["770001"], krisp_enabled=False)]))
    lk.sip.list_outbound_trunk = AsyncMock(return_value=_Obj(items=[_Obj(sip_trunk_id="ST_OUT", name="headroom-outbound-sip", address="sip.example.net", numbers=["+918000000001"], auth_username="u1", auth_password="supersecretvalue")]))
    lk.sip.list_dispatch_rule = AsyncMock(return_value=_Obj(items=[_Obj(sip_dispatch_rule_id="SDR_1", name="headroom-dispatch-inbound", trunk_ids=["ST_IN"], room_config=_Obj(agents=[_Obj(agent_name="headroom-voice")]))]))
    lk.room.delete_room = AsyncMock()
    lk.aclose = AsyncMock()

    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    svc = HeadroomNodeService(token="super-secret-node-token-1234", lk_api=lk, http_client=http)
    svc.call_rooms["hrc_1"] = ("hrc-out-hrc_1", "sip-hrc_1")

    async with TestClient(TestServer(create_node_app(svc))) as client:
        hdr = {"Authorization": "Bearer super-secret-node-token-1234"}
        tr = await client.get("/internal/v1/trunks", headers=hdr)
        assert tr.status == 200
        body = await tr.text()
        assert "supersecretvalue" not in body
        data = await tr.json()
        assert data["outbound"][0]["has_password"] is True
        assert data["outbound"][0]["password_len"] == len("supersecretvalue")

        hu = await client.post("/internal/v1/calls/hrc_1/hangup", headers=hdr)
        assert hu.status == 200
        lk.room.delete_room.assert_awaited_once()
