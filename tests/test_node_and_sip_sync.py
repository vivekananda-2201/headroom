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
