import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo

from headroom.config import Config
from headroom.controller import FleetController
from headroom.node_client import NodeClient
from headroom.store import create_store

from tests.mocks import MockPowerProvider, MockVmRecord, MockVoiceNodeServer, write_test_config
from tests.test_qualification import make_probe

IST = ZoneInfo("Asia/Kolkata")


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 24, hour, minute, tzinfo=IST)


class ControllerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_warm_floor_and_overflow_commissioning_fix(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            node2 = MockVoiceNodeServer("v2")
            p1 = await node1.start()
            p2 = await node2.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": True},
                        "store": {"backend": "sqlite", "sqlite_path": "ctrl.db"},
                        "schedule": {"open_at": "08:00", "warm_at": "07:50", "close_at": "20:00", "timezone": "Asia/Kolkata"},
                        "scaling": {"min_warm_nodes": 1, "off_hours_min_warm_nodes": 0, "reserved_inbound_slots": 2},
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
                                "max_concurrent_calls": 10,
                                "provider": {"type": "gcp", "project": "p", "zone": "z", "instance": "i1"},
                            },
                            {
                                "id": "v2",
                                "host": "127.0.0.1",
                                "port": p2,
                                "scheme": "http",
                                "max_concurrent_calls": 10,
                                "provider": {"type": "gcp", "project": "p", "zone": "z", "instance": "i2"},
                            },
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                power = MockPowerProvider({"v1": MockVmRecord(state="RUNNING"), "v2": MockVmRecord(state="TERMINATED")})

                async def probe(_node, count, _phase):
                    return make_probe(count, passes=True)

                ctrl = FleetController(cfg, store, power=power, node_client=NodeClient(), probe=probe)
                try:
                    await ctrl.restore(at(10, 0))
                    # Mark v1 already fingerprinted so overflow commissioning checks v2.
                    health = (await ctrl.nodes.ready(cfg.nodes[0])).to_health_dict()
                    fp1 = cfg.fingerprint(cfg.nodes[0], health, "test-vcpu-8")
                    store.update_node_running("v1", machine_type="test-vcpu-8", health=health, computed_fingerprint=fp1, now=at(10, 0))
                    store.begin_qualification("v1", at(10, 0))
                    store.finish_qualification("v1", capacity=10, fingerprint=fp1, retry_after=None, now=at(10, 0))

                    await ctrl.tick(at(10, 1))
                    # Legacy break bug skipped overflow commissioning; fixed controller boots v2 to qualify once!
                    self.assertEqual(power.vms["v2"].starts, 1)
                finally:
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()
                await node2.close()

    async def test_atomic_drain_before_stop_rolls_back_on_active_calls_or_live_lease(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            p1 = await node1.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": True},
                        "store": {"backend": "sqlite", "sqlite_path": "drain.db"},
                        "schedule": {"enabled": False},
                        "scaling": {"min_warm_nodes": 0, "reserved_inbound_slots": 0, "cooldown_minutes": 10},
                        "qualification": {"runner": ["echo"]},
                        "nodes": [
                            {
                                "id": "v1",
                                "host": "127.0.0.1",
                                "port": p1,
                                "scheme": "http",
                                "max_concurrent_calls": 6,
                                "provider": {"type": "gcp", "project": "p", "zone": "z", "instance": "i1"},
                            }
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                power = MockPowerProvider({"v1": MockVmRecord(state="RUNNING")})
                ctrl = FleetController(cfg, store, power=power, node_client=NodeClient())
                try:
                    t0 = at(12, 0)
                    await ctrl.restore(t0)
                    health = (await ctrl.nodes.ready(cfg.nodes[0])).to_health_dict()
                    fp1 = cfg.fingerprint(cfg.nodes[0], health, "test-vcpu-8")
                    store.update_node_running("v1", machine_type="test-vcpu-8", health=health, computed_fingerprint=fp1, now=t0)
                    store.begin_qualification("v1", t0)
                    store.finish_qualification("v1", capacity=6, fingerprint=fp1, retry_after=None, now=t0)

                    # Case 1: live lease present in DB -> begin_auto_drain_for_stop refuses stop before remote RPC.
                    lease = store.acquire_lease(
                        node_order=("v1",),
                        direction="inbound",
                        workload="marketing",
                        external_id="live-1",
                        active_ttl_seconds=300,
                        provisional=False,
                        provisional_ttl_seconds=25,
                        reserved_inbound_slots=0,
                        retry_after_seconds=15,
                        now=t0,
                    ).lease
                    self.assertFalse(await ctrl.stop_idle(cfg.nodes[0], t0))
                    self.assertEqual(node1.state.drain_calls, [])
                    store.release_lease(lease.lease_id, now=t0)

                    # Case 2: remote reports active_calls > 0 -> rolls draining back to False cleanly!
                    node1.state.active_calls = 1
                    self.assertFalse(await ctrl.stop_idle(cfg.nodes[0], t0))
                    self.assertEqual(power.vms["v1"].stops, 0)
                    self.assertFalse(store.get_node("v1").draining)
                    self.assertFalse(node1.state.draining)

                    # Case 3: power.stop() failure rolls draining back to False cleanly!
                    node1.state.active_calls = 0
                    power.vms["v1"].fail_stop = True
                    with self.assertRaises(RuntimeError):
                        await ctrl.stop_idle(cfg.nodes[0], t0)
                    self.assertFalse(store.get_node("v1").draining)
                    self.assertFalse(node1.state.draining)

                    # Case 4: clean idle stop succeeds and enters cooldown.
                    power.vms["v1"].fail_stop = False
                    self.assertTrue(await ctrl.stop_idle(cfg.nodes[0], t0))
                    self.assertEqual(power.vms["v1"].stops, 1)
                    st = store.get_node("v1")
                    self.assertEqual(st.power_state, "STOPPING")
                    self.assertEqual(st.cooldown_until, t0 + timedelta(minutes=10))
                finally:
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()

    async def test_admin_drain_not_cleared_by_refresh_and_reboot_reconciles_leases(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            p1 = await node1.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": False},
                        "store": {"backend": "sqlite", "sqlite_path": "admin.db"},
                        "schedule": {"enabled": False},
                        "scaling": {"min_warm_nodes": 1, "reserved_inbound_slots": 0, "max_lease_lifetime_seconds": 600},
                        "qualification": {"runner": ["echo"]},
                        "nodes": [
                            {
                                "id": "v1",
                                "host": "127.0.0.1",
                                "port": p1,
                                "scheme": "http",
                                "max_concurrent_calls": 6,
                                "provider": {"type": "static"},
                            }
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                async def _ok_probe(_node, count, _phase):
                    return make_probe(count, passes=True)

                ctrl = FleetController(
                    cfg,
                    store,
                    power=MockPowerProvider({"v1": MockVmRecord("RUNNING")}),
                    node_client=NodeClient(),
                    probe=_ok_probe,
                )
                try:
                    t0 = at(12, 0)
                    await ctrl.restore(t0)
                    health = (await ctrl.nodes.ready(cfg.nodes[0])).to_health_dict()
                    fp1 = cfg.fingerprint(cfg.nodes[0], health, "test-vcpu-8")
                    store.update_node_running("v1", machine_type="test-vcpu-8", health=health, computed_fingerprint=fp1, now=t0)
                    store.begin_qualification("v1", t0)
                    store.finish_qualification("v1", capacity=6, fingerprint=fp1, retry_after=None, now=t0)

                    # Admin explicitly drains v1.
                    await ctrl.set_admin_drain("v1", True, t0)
                    self.assertTrue(node1.state.draining)

                    # Even if remote node flips draining=False transiently, refresh re-enforces admin_draining!
                    node1.state.draining = False
                    await ctrl.refresh_node(cfg.nodes[0], t0 + timedelta(seconds=5), in_service=True)
                    st = store.get_node("v1")
                    self.assertTrue(st.admin_draining)
                    self.assertTrue(node1.state.draining)
                    self.assertFalse(st.is_schedulable)

                    # Clear admin drain -> node becomes schedulable again.
                    await ctrl.set_admin_drain("v1", False, t0 + timedelta(seconds=10))
                    self.assertFalse(node1.state.draining)
                    self.assertTrue(store.get_node("v1").is_schedulable)

                    # Acquire an active lease, simulate expired TTL with active job then dead job, and unexpected reboot.
                    l1 = store.acquire_lease(
                        node_order=("v1",),
                        direction="outbound",
                        workload="marketing",
                        external_id="job-alive",
                        active_ttl_seconds=30,
                        provisional=False,
                        provisional_ttl_seconds=10,
                        reserved_inbound_slots=0,
                        retry_after_seconds=15,
                        now=t0,
                    ).lease
                    l2 = store.acquire_lease(
                        node_order=("v1",),
                        direction="inbound",
                        workload="marketing",
                        external_id="job-dead",
                        active_ttl_seconds=30,
                        provisional=False,
                        provisional_ttl_seconds=10,
                        reserved_inbound_slots=0,
                        retry_after_seconds=15,
                        now=t0,
                    ).lease
                    node1.state.jobs["job-alive"] = True
                    node1.state.jobs["job-dead"] = False

                    await ctrl.reconcile_leases(t0 + timedelta(seconds=31))
                    self.assertEqual(store.get_lease(l1.lease_id, t0 + timedelta(seconds=32)).state, "active")
                    self.assertEqual(store.get_lease(l2.lease_id, t0 + timedelta(seconds=32)).state, "expired")

                    # Simulate VM reboot (boot_id changes): live lease bound to previous boot expires automatically!
                    node1.state.boot_id = "boot-2"
                    await ctrl.refresh_node(cfg.nodes[0], t0 + timedelta(seconds=35), in_service=True)
                    self.assertEqual(store.get_lease(l1.lease_id, t0 + timedelta(seconds=35)).state, "expired")
                finally:
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()

    async def test_armed_hysteresis_urgent_cooldown_bypass_and_inbound_headroom_wake(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            node2 = MockVoiceNodeServer("v2")
            p1 = await node1.start()
            p2 = await node2.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": True},
                        "store": {"backend": "sqlite", "sqlite_path": "scale.db"},
                        "schedule": {"open_at": "08:00", "warm_at": "07:50", "close_at": "20:00", "timezone": "Asia/Kolkata"},
                        "scaling": {
                            "min_warm_nodes": 1,
                            "off_hours_min_warm_nodes": 0,
                            "reserved_inbound_slots": 2,
                            "cooldown_minutes": 10,
                            "idle_minutes": 20,
                        },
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
                                "max_concurrent_calls": 6,
                                "prewarm_at": 4,
                                "emergency_at": 5,
                                "provider": {"type": "gcp", "project": "p", "zone": "z", "instance": "i1"},
                            },
                            {
                                "id": "v2",
                                "host": "127.0.0.1",
                                "port": p2,
                                "scheme": "http",
                                "max_concurrent_calls": 6,
                                "provider": {"type": "gcp", "project": "p", "zone": "z", "instance": "i2"},
                            },
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                power = MockPowerProvider({"v1": MockVmRecord("RUNNING"), "v2": MockVmRecord("TERMINATED")})

                async def _ok_probe(_node, count, _phase):
                    return make_probe(count, passes=True)

                ctrl = FleetController(cfg, store, power=power, node_client=NodeClient(), probe=_ok_probe)
                try:
                    t0 = at(12, 0)
                    await ctrl.restore(t0)
                    for idx, srv in enumerate((cfg.nodes[0], cfg.nodes[1])):
                        h = (await ctrl.nodes.ready(srv)).to_health_dict()
                        fp = cfg.fingerprint(srv, h, "test-vcpu-8")
                        if idx == 0:
                            store.update_node_running(srv.id, machine_type="test-vcpu-8", health=h, computed_fingerprint=fp, now=t0)
                            store.begin_qualification(srv.id, t0)
                            store.finish_qualification(srv.id, capacity=6, fingerprint=fp, retry_after=None, now=t0)
                        else:
                            store.set_node_timers(srv.id, t0, power_state="TERMINATED", cooldown_until=t0 + timedelta(minutes=10))
                            store.update_node_running(srv.id, machine_type="test-vcpu-8", health=h, computed_fingerprint=fp, now=t0)
                            store.begin_qualification(srv.id, t0)
                            store.finish_qualification(srv.id, capacity=6, fingerprint=fp, retry_after=None, now=t0)
                            store.update_node_offline(srv.id, "TERMINATED", "test-vcpu-8", t0)

                    # Cooldown blocks non-urgent start, urgent=True bypasses cooldown.
                    self.assertFalse(await ctrl.ensure_started(cfg.nodes[1], t0, urgent=False))
                    self.assertEqual(power.vms["v2"].starts, 0)

                    # Occupy 4 outbound slots on v1 -> leaves 2 free (headroom == reserved), v1 pressure hits prewarm_at=4
                    # Reset v2 offline with active cooldown, verify inbound dipping into headroom triggers urgent boot!
                    for i in range(4):
                        store.acquire_lease(
                            node_order=("v1", "v2"),
                            direction="outbound",
                            workload="collections",
                            external_id=f"out-{i}",
                            active_ttl_seconds=600,
                            provisional=False,
                            provisional_ttl_seconds=25,
                            reserved_inbound_slots=2,
                            retry_after_seconds=15,
                            now=t0,
                        )
                    in_res = store.acquire_lease(
                        node_order=("v1", "v2"),
                        direction="inbound",
                        workload="marketing",
                        external_id="in-urgent",
                        active_ttl_seconds=600,
                        provisional=False,
                        provisional_ttl_seconds=25,
                        reserved_inbound_slots=2,
                        retry_after_seconds=15,
                        now=t0,
                    )
                    self.assertTrue(in_res.needs_urgent_wake)
                    ctrl.request_urgent_wake()
                    await ctrl.tick(t0 + timedelta(seconds=1))
                    # Urgent boot bypassed v2's cooldown_until!
                    self.assertEqual(power.vms["v2"].starts, 1)
                finally:
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()
                await node2.close()

    async def test_auto_qualify_false_suppresses_background_probe_but_allows_manual_qualify(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            p1 = await node1.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": False},
                        "store": {"backend": "sqlite", "sqlite_path": "shadow.db"},
                        "schedule": {"enabled": False},
                        "scaling": {"min_warm_nodes": 1, "reserved_inbound_slots": 0},
                        "qualification": {
                            "duration_seconds": 1,
                            "required_media_passes": 1,
                            "inter_probe_delay_seconds": 0,
                            "auto_qualify": False,
                            "runner": ["echo"],
                        },
                        "nodes": [
                            {
                                "id": "v1",
                                "host": "127.0.0.1",
                                "port": p1,
                                "scheme": "http",
                                "max_concurrent_calls": 6,
                                "provider": {"type": "static"},
                            }
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                probe_calls: list[tuple[int, str]] = []

                async def spy_probe(_node, count, phase):
                    probe_calls.append((count, phase))
                    return make_probe(count, passes=True)

                ctrl = FleetController(
                    cfg,
                    store,
                    power=MockPowerProvider({"v1": MockVmRecord("RUNNING")}),
                    node_client=NodeClient(),
                    probe=spy_probe,
                )
                try:
                    t0 = at(12, 0)
                    await ctrl.restore(t0)
                    await ctrl.tick(t0)
                    self.assertEqual(probe_calls, [])
                    self.assertEqual(store.get_node("v1").verified_capacity, 0)

                    await ctrl.trigger_manual_qualification("v1", t0)
                    await asyncio.sleep(0.05)
                    self.assertEqual(probe_calls, [(6, "media")])
                    self.assertEqual(store.get_node("v1").verified_capacity, 6)
                finally:
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()

    async def test_manual_qualification_survives_off_hours_ticks(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            p1 = await node1.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": True},
                        "store": {"backend": "sqlite", "sqlite_path": "offhours.db"},
                        "schedule": {"open_at": "08:00", "warm_at": "07:50", "close_at": "19:00", "timezone": "Asia/Kolkata"},
                        "scaling": {"min_warm_nodes": 1, "off_hours_min_warm_nodes": 0, "reserved_inbound_slots": 0},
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
                                "max_concurrent_calls": 6,
                                "provider": {"type": "static"},
                            }
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                gate = asyncio.Event()

                async def slow_probe(_node, count, _phase):
                    await gate.wait()
                    return make_probe(count, passes=True)

                ctrl = FleetController(
                    cfg,
                    store,
                    power=MockPowerProvider({"v1": MockVmRecord("RUNNING")}),
                    node_client=NodeClient(),
                    probe=slow_probe,
                )
                try:
                    t_off = at(3, 0)
                    await ctrl.restore(t_off)
                    await ctrl.refresh_node(cfg.nodes[0], t_off, in_service=False)
                    await ctrl.trigger_manual_qualification("v1", t_off)
                    await ctrl.tick(t_off + timedelta(seconds=2))
                    self.assertTrue(store.get_node("v1").qualifying)
                    gate.set()
                    await asyncio.sleep(0.05)
                    await ctrl.tick(t_off + timedelta(seconds=4))
                    self.assertFalse(store.get_node("v1").qualifying)
                    self.assertEqual(store.get_node("v1").verified_capacity, 6)
                finally:
                    gate.set()
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()

    async def test_cordoned_unverified_overflow_node_does_not_auto_boot(self) -> None:
        with TemporaryDirectory() as tmp:
            node1 = MockVoiceNodeServer("v1")
            p1 = await node1.start()
            try:
                cfg_path = write_test_config(
                    Path(tmp) / "config.yaml",
                    {
                        "server": {"manage_power": True},
                        "store": {"backend": "sqlite", "sqlite_path": "cordon.db"},
                        "schedule": {"open_at": "08:00", "warm_at": "07:50", "close_at": "19:00", "timezone": "Asia/Kolkata"},
                        "scaling": {"min_warm_nodes": 1, "off_hours_min_warm_nodes": 1, "reserved_inbound_slots": 0},
                        "qualification": {"auto_qualify": False, "runner": ["echo"]},
                        "nodes": [
                            {"id": "v1", "host": "127.0.0.1", "port": p1, "scheme": "http", "max_concurrent_calls": 10, "provider": {"type": "static"}},
                            {"id": "v2", "host": "127.0.0.1", "port": 59999, "scheme": "http", "max_concurrent_calls": 6, "provider": {"type": "static"}},
                        ],
                    },
                )
                cfg = Config.read(cfg_path)
                store = create_store(cfg)
                power = MockPowerProvider({"v1": MockVmRecord("RUNNING"), "v2": MockVmRecord("TERMINATED")})
                ctrl = FleetController(cfg, store, power=power, node_client=NodeClient())
                try:
                    t_day = at(10, 0)
                    await ctrl.restore(t_day)
                    await ctrl.set_admin_drain("v2", True, t_day)
                    await ctrl.tick(t_day)
                    self.assertEqual(power.vms["v2"].state, "TERMINATED")
                    self.assertEqual(power.vms["v2"].starts, 0)
                finally:
                    await ctrl.shutdown()
                    await ctrl.nodes.close()
                    store.close()
            finally:
                await node1.close()
