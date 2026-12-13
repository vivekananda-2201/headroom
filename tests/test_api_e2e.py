import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aiohttp import web
import httpx

from headroom.api import create_app
from headroom.config import Config
from headroom.controller import FleetController
from headroom.leases import utc_now
from headroom.node_client import NodeClient
from headroom.store import create_store

from tests.mocks import MockPowerProvider, MockVmRecord, MockVoiceNodeServer, write_test_config
from tests.test_qualification import make_probe


class ApiE2ETests(unittest.IsolatedAsyncioTestCase):
    async def test_token_isolation_concurrency_packing_and_safe_manual_qualify(self) -> None:
        os.environ["TEST_HDR_ADMIN"] = "adm-secret-token"
        os.environ["TEST_HDR_MKT"] = "mkt-secret-token"
        os.environ["TEST_HDR_COL"] = "col-secret-token"

        node1 = MockVoiceNodeServer("v1")
        p1 = await node1.start()
        runner: web.AppRunner | None = None
        store = None
        ctrl = None

        try:
            with TemporaryDirectory() as tmp:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {
                            "host": "127.0.0.1",
                            "port": 8090,
                            "manage_power": False,
                            "auth": {
                                "require_auth": True,
                                "admin_token_env": "TEST_HDR_ADMIN",
                                "workload_token_envs": {
                                    "marketing": "TEST_HDR_MKT",
                                    "collections": "TEST_HDR_COL",
                                },
                            },
                        },
                        "store": {"backend": "sqlite", "sqlite_path": "e2e.db"},
                        "schedule": {"enabled": False},
                        "scaling": {"min_warm_nodes": 1, "reserved_inbound_slots": 2, "retry_after_seconds": 12},
                        "qualification": {
                            "duration_seconds": 1,
                            "required_media_passes": 1,
                            "inter_probe_delay_seconds": 0,
                            "runner": ["echo"],
                        },
                        "nodes": [
                            {
                                "id": "v1",
                                "host": "127.0.0.1",
                                "port": p1,
                                "scheme": "http",
                                "dispatch_url": "http://127.0.0.1:7880",
                                "max_concurrent_calls": 10,
                                "provider": {"type": "static"},
                            }
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                probe_gate = asyncio.Event()

                async def slow_probe(_node, count, _phase):
                    await probe_gate.wait()
                    return make_probe(count, passes=True)

                ctrl = FleetController(
                    cfg,
                    store,
                    power=MockPowerProvider({"v1": MockVmRecord("RUNNING")}),
                    node_client=NodeClient(),
                    probe=slow_probe,
                )
                now = utc_now()
                await ctrl.restore(now)
                health = (await ctrl.nodes.ready(cfg.nodes[0])).to_health_dict()
                fp = cfg.fingerprint(cfg.nodes[0], health, "static")
                store.update_node_running("v1", machine_type="static", health=health, computed_fingerprint=fp, now=now)
                store.begin_qualification("v1", now)
                store.finish_qualification("v1", capacity=10, fingerprint=fp, retry_after=None, now=now)

                runtime_state = {"running": True, "is_leader": True, "in_service": True, "ready_nodes": 1}
                app = create_app(cfg, store, ctrl, runtime_state)
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                assert site._server is not None
                api_port = int(site._server.sockets[0].getsockname()[1])
                base = f"http://127.0.0.1:{api_port}"

                async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                    # 1. Auth checks
                    self.assertEqual((await client.get("/health")).status_code, 200)
                    self.assertEqual((await client.get("/v1/status")).status_code, 401)

                    mkt_h = {"Authorization": "Bearer mkt-secret-token"}
                    col_h = {"Authorization": "Bearer col-secret-token"}
                    adm_h = {"Authorization": "Bearer adm-secret-token"}

                    # Workload token can read safe projection on /v1/nodes (no cross-workload counts),
                    # while remaining forbidden from /v1/status, drain/qualify, and cross-workload leases.
                    self.assertEqual((await client.get("/v1/nodes")).status_code, 401)
                    nodes_mkt = await client.get("/v1/nodes", headers=mkt_h)
                    self.assertEqual(nodes_mkt.status_code, 200)
                    node_keys = set(nodes_mkt.json()["nodes"][0].keys())
                    self.assertEqual(
                        node_keys,
                        {"id", "ready", "schedulable", "draining", "boot_id", "verified_capacity", "free_slots"},
                    )
                    self.assertEqual((await client.get("/v1/status", headers=mkt_h)).status_code, 403)
                    self.assertEqual(
                        (await client.post("/v1/nodes/v1/drain", headers=mkt_h, json={"drain": True})).status_code,
                        403,
                    )
                    self.assertEqual(
                        (await client.post("/v1/nodes/v1/qualify", headers=mkt_h)).status_code,
                        403,
                    )
                    self.assertEqual(
                        (
                            await client.post(
                                "/v1/leases",
                                headers=mkt_h,
                                json={"direction": "inbound", "workload": "collections", "external_id": "bad"},
                            )
                        ).status_code,
                        403,
                    )

                    # 2. Provisional inbound lease + cross-workload isolation check
                    prov_resp = await client.post(
                        "/v1/leases",
                        headers=mkt_h,
                        json={"direction": "inbound", "workload": "marketing", "external_id": "call-m1", "provisional": True},
                    )
                    self.assertEqual(prov_resp.status_code, 201)
                    lease_id = prov_resp.json()["lease_id"]
                    self.assertEqual(prov_resp.json()["node_url"], "http://127.0.0.1:7880")
                    self.assertEqual(prov_resp.json()["state"], "provisional")

                    # Manual qualify rejects 409 while live provisional lease is open!
                    q_busy = await client.post("/v1/nodes/v1/qualify", headers=adm_h)
                    self.assertEqual(q_busy.status_code, 409)

                    # Collections workload gets 403 on marketing's lease across activate/heartbeat/list/delete!
                    self.assertEqual((await client.post(f"/v1/leases/{lease_id}/activate", headers=col_h)).status_code, 403)
                    self.assertEqual((await client.post(f"/v1/leases/{lease_id}/heartbeat", headers=col_h)).status_code, 403)
                    self.assertEqual((await client.delete(f"/v1/leases/{lease_id}", headers=col_h)).status_code, 403)
                    self.assertEqual(
                        (await client.get("/v1/leases?workload=marketing", headers=col_h)).status_code,
                        403,
                    )
                    self.assertEqual((await client.get("/v1/leases", headers=col_h)).json()["leases"], [])
                    self.assertEqual(len((await client.get("/v1/leases", headers=mkt_h)).json()["leases"]), 1)

                    # Promote provisional -> active, heartbeat, then release cleanly.
                    act_resp = await client.post(f"/v1/leases/{lease_id}/activate", headers=mkt_h, json={"ttl_seconds": 300})
                    self.assertEqual(act_resp.status_code, 200)
                    self.assertEqual(act_resp.json()["state"], "active")
                    self.assertEqual((await client.post(f"/v1/leases/{lease_id}/heartbeat", headers=mkt_h)).status_code, 200)
                    self.assertEqual((await client.delete(f"/v1/leases/{lease_id}", headers=mkt_h)).status_code, 200)

                    # 3. Manual qualify starts (202) when idle and excludes v1 from leasing while probing!
                    q_ok = await client.post("/v1/nodes/v1/qualify", headers=adm_h)
                    self.assertEqual(q_ok.status_code, 202)
                    blocked_during_probe = await client.post(
                        "/v1/leases",
                        headers=mkt_h,
                        json={"direction": "inbound", "workload": "marketing", "external_id": "during-probe"},
                    )
                    self.assertEqual(blocked_during_probe.status_code, 429)

                    probe_gate.set()
                    await asyncio.sleep(0.05)

                    # Node is schedulable again after qualification finishes.
                    # 4. Concurrent burst test: 20 simultaneous outbound requests on 10-slot node (2 reserved) -> max 8 succeed!
                    responses = await asyncio.gather(
                        *[
                            client.post(
                                "/v1/leases",
                                headers=col_h,
                                json={"direction": "outbound", "workload": "collections", "external_id": f"burst-{i}"},
                            )
                            for i in range(20)
                        ]
                    )
                    ok_ids = [r.json()["lease_id"] for r in responses if r.status_code == 201]
                    denied = [r for r in responses if r.status_code == 429]
                    self.assertEqual(len(ok_ids), 8)
                    self.assertEqual(len(denied), 12)
                    self.assertEqual(denied[0].headers.get("Retry-After"), "12")

                    # Status shows 8 active outbound and 2 inbound headroom remaining.
                    st = (await client.get("/v1/status", headers=adm_h)).json()
                    self.assertEqual(st["active_outbound"], 8)
                    self.assertEqual(st["available_inbound_headroom"], 2)
                    self.assertEqual(st["available_outbound_slots"], 0)
        finally:
            for key in ("TEST_HDR_ADMIN", "TEST_HDR_MKT", "TEST_HDR_COL"):
                os.environ.pop(key, None)
            if runner is not None:
                await runner.cleanup()
            if ctrl is not None:
                await ctrl.shutdown()
                await ctrl.nodes.close()
            if store is not None:
                store.close()
            await node1.close()
