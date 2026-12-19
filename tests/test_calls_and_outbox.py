"""Tests for outbound idempotency, pre-answer failure outbox webhook, and inbound Vobiz XML flows."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from headroom.calls import CallOrchestrator
from headroom.config import AiConfig, Config, NodeConfig, PlatformConfig, PricingConfig, QualificationConfig, ScalingConfig, ServerConfig, StoreConfig, TlsConfig, AuthConfig, TelephonyConfig
from headroom.controller import FleetController
from headroom.pacing import GlobalPacer
from headroom.platform_api import register_platform_routes
from headroom.platform_store import PlatformStore
from headroom.power import ProviderSpec
from headroom.recordings import RecordingStore
from headroom.schedule import Schedule
from headroom.security import generate_app_credentials, verify_webhook_signature
from headroom.store import _SQLiteDriver, StateStore
from headroom.webhooks import WebhookDispatcher


def _make_orchestrator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dispatch_result: dict, ctx_handler=None):
    monkeypatch.setenv("HEADROOM_ALLOW_OFF_HOURS_OUTBOUND", "true")
    node = NodeConfig(
        id="voice-01", host="10.0.0.11", port=5091, scheme="https", dispatch_url=None,
        ca_file_env=None, token_env=None, requested=None, verified_concurrency=10,
        verified_fingerprint="fp1", prewarm_at=None, emergency_at=None, test_endpoint=None,
        provider=ProviderSpec(type="static", identity=("static", "voice-01"), settings={}),
        unified_node_port=5097, unified_node_scheme="https", sip_public_ip="203.0.113.5",
    )
    cfg = Config(
        path=tmp_path / "c.yaml",
        server=ServerConfig("127.0.0.1", 8090, "/health", 2.0, 5.0, False, TlsConfig(None, None), AuthConfig(True, "A", {})),
        store=StoreConfig("sqlite", str(tmp_path / "h.db"), "D", "lock"),
        scaling=ScalingConfig(1, 1, 0, True, 600, 25, 3600, 15, 20, 10, 150),
        qualification=QualificationConfig(15, 35, 60, 2, 3000.0, 0.8, 0.8, False, False, ("py",), tmp_path),
        schedule=Schedule.from_config({"enabled": False}),
        nodes=(node,),
        platform=PlatformConfig(public_base_url="https://headroom.example.com", recordings_dir=tmp_path / "rec", routing_slot_count=5),
        telephony=TelephonyConfig(vobiz_max_cps=5.0, vobiz_max_concurrent_calls=3),
        ai=AiConfig(),
        pricing=PricingConfig(),
    )
    store = StateStore(_SQLiteDriver(str(tmp_path / "h.db")))
    store.ensure_schema(slot_start=770001, slot_count=5)
    now = datetime.now(timezone.utc)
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
    pstore.upsert_app(
        app_id="marketing", name="Marketing", api_key_prefix=pfx, api_key_hash=hsh,
        webhook_secret=sec, allowed_webhook_hosts=["http://127.0.0.1:5095"],
        default_complete_url="http://127.0.0.1:5095/hooks/complete", now=now,
    )
    pstore.upsert_number(
        e164="+918064269997", app_id="marketing", direction="both", daily_limit=50,
        context_webhook_url="http://127.0.0.1:5095/hooks/context", now=now,
    )

    node_client = MagicMock()
    node_client.dispatch_job = AsyncMock(return_value=dispatch_result)
    controller = FleetController(cfg, store, node_client=node_client)
    transport = httpx.MockTransport(ctx_handler or (lambda req: httpx.Response(200, json={"accept": True, "tenant_id": "t1", "blueprint": {}})))
    webhooks = WebhookDispatcher(pstore, client=httpx.AsyncClient(transport=transport))
    orch = CallOrchestrator(cfg, pstore, controller, GlobalPacer(max_cps=5.0, max_concurrent=3), webhooks, RecordingStore(cfg.platform))
    return store, pstore, webhooks, orch, pstore.get_app("marketing")


@pytest.mark.asyncio
async def test_outbound_idempotent_and_pre_answer_failure_webhook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    delivered: list[httpx.Request] = []

    def _hook(req: httpx.Request) -> httpx.Response:
        delivered.append(req)
        return httpx.Response(200, json={"ok": True})

    store, pstore, webhooks, orch, app = _make_orchestrator(tmp_path, monkeypatch, {"status": "busy", "reason": "SIP 486"}, _hook)
    body = {"external_call_id": "ext_busy_1", "tenant_id": "cmp1", "to": "+919876543210", "blueprint": {}}
    res1, code1 = await orch.initiate_outbound(app, body)
    res2, code2 = await orch.initiate_outbound(app, body)
    assert code1 == 202 and res1["status"] == "busy"
    assert code2 == 200 and res2["call_id"] == res1["call_id"]

    # Lease must already be released and outbox event queued + delivered with valid HMAC.
    sent = await webhooks.flush_outbox_once()
    assert sent == 1
    assert len(delivered) == 1
    req = delivered[0]
    assert verify_webhook_signature(
        app["webhook_secret"],
        req.headers["X-Headroom-Timestamp"],
        req.content,
        req.headers["X-Headroom-Signature"],
    )
    assert store.list_leases(state_filter="live") == []
    store.close()


@pytest.mark.asyncio
async def test_inbound_accept_and_reject_xml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _accept(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/hooks/context":
            return httpx.Response(200, json={"accept": True, "tenant_id": "cmp1", "blueprint": {}})
        return httpx.Response(200, json={"ok": True})

    store, pstore, _wh, orch, _app = _make_orchestrator(tmp_path, monkeypatch, {"status": "dialing"}, _accept)
    xml_ok = await orch.handle_inbound_vobiz({"To": "+918064269997", "From": "+919876543210", "CallUUID": "u1"})
    assert "<User>sip:770001@203.0.113.5:5060</User>" in xml_ok
    store.close()

    def _reject(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/hooks/context":
            return httpx.Response(200, json={"accept": False, "reject_message": "Closed now"})
        return httpx.Response(200, json={"ok": True})

    store2, pstore2, _wh2, orch2, _app2 = _make_orchestrator(tmp_path / "r", monkeypatch, {"status": "dialing"}, _reject)
    xml_no = await orch2.handle_inbound_vobiz({"To": "+918064269997", "From": "+919876543210", "CallUUID": "u2"})
    assert "<Speak" in xml_no and "Closed now" in xml_no
    assert len(pstore2.due_outbox_events()) == 1
    store2.close()


@pytest.mark.asyncio
async def test_recording_range_transfer_and_admin_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from headroom.security import hash_api_key

    monkeypatch.setenv("A", "adm_tok_test_123456")
    monkeypatch.setenv("HEADROOM_ALLOW_OFF_HOURS_OUTBOUND", "true")
    store, pstore, webhooks, orch, _app = _make_orchestrator(tmp_path, monkeypatch, {"status": "dialing"})
    orch.controller.nodes.transfer_call = AsyncMock(return_value={"ok": True, "transferred_to": "tel:+919999999999"})

    # Insert known API key for marketing app.
    mkt_key = "hrm_12345678_secretkeyvalue_abcdefghijklmnopqrstuvwxyz"
    pstore.upsert_app(
        app_id="marketing", name="Marketing", api_key_prefix="hrm_12345678",
        api_key_hash=hash_api_key(mkt_key), webhook_secret="whsec_test_123",
        allowed_webhook_hosts=["http://127.0.0.1:5095"],
    )
    other_key = "hrm_87654321_otherkeyvalue_abcdefghijklmnopqrstuvwxyz"
    pstore.upsert_app(
        app_id="other", name="Other", api_key_prefix="hrm_87654321",
        api_key_hash=hash_api_key(other_key), webhook_secret="whsec_other",
        allowed_webhook_hosts=[],
    )
    call_row = pstore.create_outbound_call(
        app_id="marketing", tenant_id="cmp1", external_call_id="ext_r1",
        from_number="+918064269997", to_number="+919876543210",
        node_id="voice-01", lease_id="ls_1", blueprint={"tools": {"transfer_number": "+919999999999"}},
        variables={}, caller_history="", tool_webhooks=[], on_complete_url="",
        metadata={}, max_duration_seconds=300, now=datetime.now(timezone.utc),
    )
    ogg_payload = b"OggS" + bytes(range(200))
    ref = await orch.recordings.save("marketing", call_row["call_id"], ogg_payload)
    pstore.set_call_recording(call_row["call_id"], ref, datetime.now(timezone.utc))

    web_app = web.Application()
    register_platform_routes(
        web_app, config=orch.config, pstore=pstore, controller=orch.controller,
        calls=orch, webhooks=webhooks, recordings=orch.recordings,
        ai_service=MagicMock(), runtime_state={"running": True, "is_leader": True, "ready_nodes": 1},
    )
    async with TestClient(TestServer(web_app)) as client:
        # 206 Partial Content Range support
        r206 = await client.get(
            f"/v1/calls/{call_row['call_id']}/recording",
            headers={"Authorization": f"Bearer {mkt_key}", "Range": "bytes=0-15"},
        )
        assert r206.status == 206
        assert r206.headers.get("Accept-Ranges") == "bytes"
        assert r206.headers.get("Content-Range") == f"bytes 0-15/{len(ogg_payload)}"
        assert await r206.read() == ogg_payload[:16]

        r416 = await client.get(
            f"/v1/calls/{call_row['call_id']}/recording",
            headers={"Authorization": f"Bearer {mkt_key}", "Range": "bytes=9999-"},
        )
        assert r416.status == 416

        # App-scoped transfer works for owner, 404 for cross-app
        tr_other = await client.post(
            f"/v1/calls/{call_row['call_id']}/transfer",
            headers={"Authorization": f"Bearer {other_key}"},
            json={"destination": "+919999999999"},
        )
        assert tr_other.status == 404
        tr_ok = await client.post(
            f"/v1/calls/{call_row['call_id']}/transfer",
            headers={"Authorization": f"Bearer {mkt_key}"},
            json={},
        )
        assert tr_ok.status == 200
        assert (await tr_ok.json())["ok"] is True

        # Admin deactivate app + delete number
        da = await client.delete("/v1/admin/apps/other", headers={"Authorization": "Bearer adm_tok_test_123456"})
        assert da.status == 200 and (await da.json())["app"]["active"] is False
        dn = await client.delete("/v1/admin/numbers/%2B918064269997", headers={"Authorization": "Bearer adm_tok_test_123456"})
        assert dn.status == 200
    store.close()


@pytest.mark.asyncio
async def test_claim_compile_error_rolls_back_call_lease_slot_and_enqueues_failed_webhook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import headroom.calls as calls_mod

    store, pstore, webhooks, orch, _app = _make_orchestrator(tmp_path, monkeypatch, {"status": "dialing"})
    xml_ok = await orch.handle_inbound_vobiz({"To": "+918064269997", "From": "+919876543210", "CallUUID": "u_fail"})
    assert "sip:770001@" in xml_ok
    assert len(store.list_leases(state_filter="live")) == 1

    monkeypatch.setattr(calls_mod, "compile_system_prompt", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        await orch.claim_worker_call(routing_slot="770001", room_name="hrc-in-fail")

    # Lease must be released, routing slot freed, call marked failed, and failed webhook enqueued.
    assert store.list_leases(state_filter="live") == []
    assert all(s["state"] == "free" for s in pstore.list_routing_slots())
    outbox = pstore.due_outbox_events()
    assert len(outbox) == 1
    assert outbox[0]["event_type"] == "call.completed"
    assert outbox[0]["payload"]["status"] == "failed"
    store.close()
