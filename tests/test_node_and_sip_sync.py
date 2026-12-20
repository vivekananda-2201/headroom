"""Tests for headroom-node API contract and isolated headroom-* LiveKit SIP sync."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import sys

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from headroom.node.server import HeadroomNodeService, create_node_app


@pytest.mark.asyncio
async def test_node_ready_superset_and_isolated_trunk_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stub livekit.api cleanly so test runs in Primary venv without [voice] extra installed.
    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)
        def HasField(self, name):
            return name in self.__dict__

    fake_api = SimpleNamespace(
        ListSIPInboundTrunkRequest=lambda **kw: _Obj(**kw),
        ListSIPOutboundTrunkRequest=lambda **kw: _Obj(**kw),
        ListSIPDispatchRuleRequest=lambda **kw: _Obj(**kw),
        SIPInboundTrunkInfo=lambda **kw: _Obj(**kw),
        SIPOutboundTrunkInfo=lambda **kw: _Obj(**kw),
        CreateSIPInboundTrunkRequest=lambda **kw: _Obj(**kw),
        CreateSIPOutboundTrunkRequest=lambda **kw: _Obj(**kw),
        SIPDispatchRule=lambda **kw: _Obj(**kw),
        SIPDispatchRuleIndividual=lambda **kw: _Obj(**kw),
        RoomConfiguration=lambda **kw: _Obj(**kw),
        RoomAgentDispatch=lambda **kw: _Obj(**kw),
        CreateSIPDispatchRuleRequest=lambda **kw: _Obj(**kw),
        SIPDispatchRuleInfo=lambda **kw: _Obj(**kw),
    )
    fake_livekit = SimpleNamespace(api=fake_api)
    monkeypatch.setitem(sys.modules, "livekit", fake_livekit)
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    lk = MagicMock()
    foreign_trunk = _Obj(sip_trunk_id="ST_FOREIGN", name="legacy-outbound", numbers=["+918000000001"])
    lk.sip.list_inbound_trunk = AsyncMock(return_value=_Obj(items=[]))
    lk.sip.list_outbound_trunk = AsyncMock(return_value=_Obj(items=[foreign_trunk]))
    lk.sip.list_dispatch_rule = AsyncMock(return_value=_Obj(items=[]))
    lk.sip.create_inbound_trunk = AsyncMock(return_value=_Obj(sip_trunk_id="ST_HR_IN"))
    lk.sip.create_dispatch_rule = AsyncMock(return_value=_Obj(sip_trunk_id="SDR_HR", sip_dispatch_rule_id="SDR_HR"))
    lk.sip.update_outbound_trunk = AsyncMock()
    lk.aclose = AsyncMock()

    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    svc = HeadroomNodeService(token="super-secret-node-token-1234", lk_api=lk, http_client=http)
    svc.sip_public_ip = "203.0.113.99"

    async with TestClient(TestServer(create_node_app(svc))) as client:
        r = await client.get("/internal/v1/ready", headers={"Authorization": "Bearer super-secret-node-token-1234"})
        assert r.status == 200
        data = await r.json()
        for key in ("usable", "ready", "draining", "boot_id", "release", "version", "worker_limit", "active_calls", "tasks", "sip_public_ip"):
            assert key in data
        assert data["sip_public_ip"] == "203.0.113.99"

        sr = await client.post(
            "/internal/v1/trunks/sync",
            headers={"Authorization": "Bearer super-secret-node-token-1234"},
            json={"routing_slots": ["770001", "770002"], "outbound_numbers": ["+918000000009"]},
        )
        assert sr.status == 200
        sdata = await sr.json()
        assert sdata["inbound_trunk_id"] == "ST_HR_IN"
        assert sdata["dispatch_rule_id"] == "SDR_HR"
        lk.sip.update_outbound_trunk.assert_not_called()
        created_trunk = lk.sip.create_inbound_trunk.call_args.args[0].trunk
        assert "770001" in created_trunk.numbers and "+770001" in created_trunk.numbers


@pytest.mark.asyncio
async def test_node_autodiscovers_headroom_outbound_trunk_on_start(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_api = SimpleNamespace(ListSIPOutboundTrunkRequest=lambda **kw: _Obj(**kw))
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace(api=fake_api))
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    lk = MagicMock()
    lk.sip.list_outbound_trunk = AsyncMock(
        return_value=_Obj(
            items=[
                _Obj(sip_trunk_id="ST_COL", name="Vobiz outbound"),
                _Obj(sip_trunk_id="ST_HR_OUT", name="headroom-outbound-sip"),
            ]
        )
    )
    lk.aclose = AsyncMock()
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    svc = HeadroomNodeService(token="super-secret-node-token-1234", lk_api=lk, http_client=http)
    svc.sip_public_ip = "203.0.113.99"

    await svc.start()
    assert svc.outbound_trunk_id == "ST_HR_OUT"
    await svc.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_attrs", "expected_status"),
    [
        ({"msg": "auth-failed: SIP 401 unauthorized", "code": "unauthenticated"}, "failed"),
        ({"msg": "SIP call rejected", "sip_status_code": 486}, "busy"),
        ({"msg": "SIP temporarily unavailable", "metadata": {"sip_status_code": "480"}}, "no_answer"),
    ],
)
async def test_dispatch_pre_answer_failure_reports_zero_duration_and_skips_worker(
    monkeypatch: pytest.MonkeyPatch,
    exc_attrs: dict,
    expected_status: str,
) -> None:
    import asyncio
    import json

    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class _SipErr(Exception):
        def __init__(self, msg: str, **kw):
            super().__init__(msg)
            for k, v in kw.items():
                setattr(self, k, v)

    fake_api = SimpleNamespace(
        CreateRoomRequest=lambda **kw: _Obj(**kw),
        DeleteRoomRequest=lambda **kw: _Obj(**kw),
        CreateAgentDispatchRequest=lambda **kw: _Obj(**kw),
        CreateSIPParticipantRequest=lambda **kw: _Obj(**kw),
    )
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace(api=fake_api))
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    lk = MagicMock()
    lk.room.create_room = AsyncMock()
    lk.room.delete_room = AsyncMock()
    lk.agent_dispatch.create_dispatch = AsyncMock()
    lk.sip.create_sip_participant = AsyncMock(side_effect=_SipErr(**exc_attrs))
    lk.aclose = AsyncMock()

    callbacks: list[dict] = []

    def _primary_handler(req: httpx.Request) -> httpx.Response:
        callbacks.append({"url": str(req.url), "auth": req.headers.get("Authorization"), "body": json.loads(req.content)})
        return httpx.Response(200, json={"ok": True})

    primary_http = httpx.AsyncClient(transport=httpx.MockTransport(_primary_handler))
    node_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    svc = HeadroomNodeService(
        token="super-secret-node-token-1234",
        outbound_trunk_id="ST_HR_OUT",
        primary_internal_url="https://10.0.0.1:8091",
        worker_token="worker-secret-token-1234",
        lk_api=lk,
        http_client=node_http,
        primary_http_client=primary_http,
    )

    async with TestClient(TestServer(create_node_app(svc))) as client:
        resp = await client.post(
            "/internal/v1/jobs",
            headers={"Authorization": "Bearer super-secret-node-token-1234"},
            json={
                "call_id": "hrc_fail_1",
                "attempt_id": "att_fail_1",
                "from_number": "+918000000001",
                "to_number": "+919000000002",
            },
        )
        assert resp.status == 202
        body = await resp.json()
        assert body["status"] == "dialing"

        await asyncio.gather(*list(svc._dial_tasks))

        sip_req = lk.sip.create_sip_participant.call_args.args[0]
        assert sip_req.wait_until_answered is True
        lk.agent_dispatch.create_dispatch.assert_not_called()
        lk.room.delete_room.assert_awaited_once()
        assert svc.jobs["att_fail_1"]["active"] is False
        assert svc.jobs["att_fail_1"]["status"] == expected_status
        assert len(callbacks) == 1
        cb = callbacks[0]
        assert cb["url"] == "https://10.0.0.1:8091/internal/v1/worker/calls/hrc_fail_1/complete"
        assert cb["auth"] == "Bearer worker-secret-token-1234"
        assert cb["body"]["status"] == expected_status
        assert cb["body"]["duration_seconds"] == 0
        assert cb["body"]["turns"] == []
        assert cb["body"]["usage"] == {}
    await primary_http.aclose()


@pytest.mark.asyncio
async def test_dispatch_waits_for_answer_before_launching_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_api = SimpleNamespace(
        CreateRoomRequest=lambda **kw: _Obj(**kw),
        DeleteRoomRequest=lambda **kw: _Obj(**kw),
        CreateAgentDispatchRequest=lambda **kw: _Obj(**kw),
        CreateSIPParticipantRequest=lambda **kw: _Obj(**kw),
    )
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace(api=fake_api))
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    order: list[str] = []
    lk = MagicMock()
    lk.room.create_room = AsyncMock(side_effect=lambda req: order.append("create_room"))
    lk.sip.create_sip_participant = AsyncMock(side_effect=lambda req: order.append(f"sip_dial:{req.wait_until_answered}"))
    lk.agent_dispatch.create_dispatch = AsyncMock(side_effect=lambda req: order.append(f"dispatch:{req.agent_name}"))
    lk.aclose = AsyncMock()

    primary_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})))
    node_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    svc = HeadroomNodeService(
        token="super-secret-node-token-1234",
        outbound_trunk_id="ST_HR_OUT",
        primary_internal_url="https://10.0.0.1:8091",
        worker_token="worker-secret-token-1234",
        lk_api=lk,
        http_client=node_http,
        primary_http_client=primary_http,
    )

    async with TestClient(TestServer(create_node_app(svc))) as client:
        resp = await client.post(
            "/internal/v1/jobs",
            headers={"Authorization": "Bearer super-secret-node-token-1234"},
            json={
                "call_id": "hrc_ok_1",
                "attempt_id": "att_ok_1",
                "from_number": "+918000000001",
                "to_number": "+919000000002",
            },
        )
        assert resp.status == 202
        await asyncio.gather(*list(svc._dial_tasks))
        assert order == ["create_room", "sip_dial:True", "dispatch:headroom-voice"]
        assert svc.jobs["att_ok_1"]["status"] == "answered"
    await primary_http.aclose()


@pytest.mark.asyncio
async def test_outbound_trunk_sync_updates_when_credentials_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_api = SimpleNamespace(
        ListSIPInboundTrunkRequest=lambda **kw: _Obj(**kw),
        ListSIPOutboundTrunkRequest=lambda **kw: _Obj(**kw),
        ListSIPDispatchRuleRequest=lambda **kw: _Obj(**kw),
        SIPInboundTrunkInfo=lambda **kw: _Obj(**kw),
        SIPOutboundTrunkInfo=lambda **kw: _Obj(**kw),
        SIPDispatchRule=lambda **kw: _Obj(**kw),
        SIPDispatchRuleIndividual=lambda **kw: _Obj(**kw),
        RoomConfiguration=lambda **kw: _Obj(**kw),
        RoomAgentDispatch=lambda **kw: _Obj(**kw),
        SIPDispatchRuleInfo=lambda **kw: _Obj(**kw),
    )
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace(api=fake_api))
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    lk = MagicMock()
    existing_out = _Obj(
        sip_trunk_id="ST_HR_OUT",
        name="headroom-outbound-sip",
        address="sip.example.net",
        numbers=["+918000000001"],
        auth_username="old_user",
        auth_password="old_password",
    )
    lk.sip.list_outbound_trunk = AsyncMock(return_value=_Obj(items=[existing_out]))
    lk.sip.update_outbound_trunk = AsyncMock()

    from headroom.node.sip_sync import HeadroomSipManager

    mgr = HeadroomSipManager(lk)
    await mgr._ensure_outbound_trunk(
        numbers=["+918000000001"],
        address="sip.example.net",
        username="new_user",
        password="new_password",
    )
    lk.sip.update_outbound_trunk.assert_awaited_once()
    updated_info = lk.sip.update_outbound_trunk.call_args.args[1]
    assert updated_info.auth_username == "new_user"
    assert updated_info.auth_password == "new_password"


@pytest.mark.asyncio
async def test_active_calls_deduped_and_reconciles_vanished_rooms_without_racing_dialing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_api = SimpleNamespace(ListRoomsRequest=lambda **kw: _Obj(**kw))
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace(api=fake_api))
    monkeypatch.setitem(sys.modules, "livekit.api", fake_api)

    lk = MagicMock()
    lk.room.list_rooms = AsyncMock(return_value=_Obj(rooms=[]))

    svc = HeadroomNodeService(
        token="node-test-token-1234567890",
        worker_port=8085,
        lk_api=lk,
    )
    svc._worker_alive = AsyncMock(return_value=True)
    svc.sip_public_ip = "203.0.113.10"

    # Two dict aliases pointing at the same call must count as 1 active call (not 2).
    dialing_job = {"call_id": "hrc_dial", "room_name": "hrc-out-hrc_dial", "active": True, "status": "dialing"}
    done_job = {"call_id": "hrc_done", "room_name": "hrc-out-hrc_done", "active": True, "status": "answered"}
    svc.jobs["att_dial"] = dialing_job
    svc.jobs["hrc_dial"] = dialing_job
    svc.jobs["att_done"] = done_job
    svc.jobs["hrc_done"] = done_job
    svc.call_rooms["hrc_dial"] = ("hrc-out-hrc_dial", "sip-hrc_dial")
    svc.call_rooms["hrc_done"] = ("hrc-out-hrc_done", "sip-hrc_done")

    assert svc.active_calls_count() == 2

    from aiohttp.test_utils import make_mocked_request
    import json

    req = make_mocked_request("GET", "/internal/v1/ready", headers={"Authorization": "Bearer node-test-token-1234567890"})
    resp = await svc.handle_ready(req)
    body = json.loads(resp.text)

    # Vanished answered call cleared; still-dialing call preserved!
    assert body["active_calls"] == 1
    assert body["tasks"] == 1
    assert done_job["active"] is False and done_job["status"] == "completed"
    assert "hrc_done" not in svc.call_rooms
    assert dialing_job["active"] is True and dialing_job["status"] == "dialing"
    assert "hrc_dial" in svc.call_rooms
