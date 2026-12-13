from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from headroom.config import Config
from headroom.leases import LeaseConflictError, NoCapacityError
from headroom.store import create_store

from tests.mocks import write_test_config


def setup_store(tmp: str, *, cap_n1: int = 10, reserved_inbound: int = 2) -> tuple[Config, object]:
    cfg_path = write_test_config(
        Path(tmp) / "config.yaml",
        {
            "store": {"backend": "sqlite", "sqlite_path": "leases.db"},
            "qualification": {"runner": ["echo"]},
            "scaling": {
                "min_warm_nodes": 1,
                "reserved_inbound_slots": reserved_inbound,
                "default_lease_ttl_seconds": 600,
                "default_provisional_ttl_seconds": 25,
            },
            "nodes": [
                {
                    "id": "v1",
                    "host": "127.0.0.1",
                    "port": 5091,
                    "scheme": "http",
                    "dispatch_url": "http://127.0.0.1:7880",
                    "provider": {"type": "static"},
                },
                {
                    "id": "v2",
                    "host": "127.0.0.1",
                    "port": 5092,
                    "scheme": "http",
                    "dispatch_url": "http://127.0.0.1:7881",
                    "provider": {"type": "gcp", "project": "p1", "zone": "z1", "instance": "vm2"},
                },
            ],
        },
    )
    cfg = Config.read(cfg_path)
    store = create_store(cfg)
    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    store.ensure_schema()
    store.sync_config_nodes(cfg.nodes, now)
    store.update_node_running(
        "v1",
        machine_type="static",
        health={"usable": True, "ready": True, "draining": False, "boot_id": "b1", "release": "r1", "worker_limit": cap_n1},
        computed_fingerprint="fp-v1",
        now=now,
    )
    store.begin_qualification("v1", now)
    store.finish_qualification("v1", capacity=cap_n1, fingerprint="fp-v1", retry_after=None, now=now)
    store.update_node_offline("v2", "TERMINATED", "gcp-8c", now)
    return cfg, store


class UnifiedLeaseHeadroomTests(unittest.TestCase):
    def test_mixed_inbound_outbound_packing_and_reserved_headroom(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg, store = setup_store(tmp, cap_n1=10, reserved_inbound=2)
            t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
            try:
                # 1 inbound + 7 outbound share the same 10-slot node cleanly.
                in_1 = store.acquire_lease(
                    node_order=("v1", "v2"),
                    direction="inbound",
                    workload="marketing",
                    external_id="in-1",
                    active_ttl_seconds=600,
                    provisional=False,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=2,
                    retry_after_seconds=15,
                    now=t0,
                )
                self.assertEqual(in_1.lease.node_id, "v1")
                self.assertFalse(in_1.needs_urgent_wake)

                for i in range(7):
                    out = store.acquire_lease(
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
                    self.assertEqual(out.lease.node_id, "v1")

                # 8 of 10 slots used (2 free == reserved_inbound_slots): outbound is blocked (429).
                with self.assertRaises(NoCapacityError) as exc_ctx:
                    store.acquire_lease(
                        node_order=("v1", "v2"),
                        direction="outbound",
                        workload="collections",
                        external_id="out-blocked",
                        active_ttl_seconds=600,
                        provisional=False,
                        provisional_ttl_seconds=25,
                        reserved_inbound_slots=2,
                        retry_after_seconds=15,
                        now=t0,
                    )
                self.assertEqual(exc_ctx.exception.waking_node_id, "v2")

                # Inbound MAY consume reserved headroom and triggers urgent wake flag.
                in_2 = store.acquire_lease(
                    node_order=("v1", "v2"),
                    direction="inbound",
                    workload="marketing",
                    external_id="in-2",
                    active_ttl_seconds=600,
                    provisional=True,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=2,
                    retry_after_seconds=15,
                    now=t0,
                )
                self.assertTrue(in_2.needs_urgent_wake)
                self.assertEqual(in_2.fleet_free_after, 1)

                in_3 = store.acquire_lease(
                    node_order=("v1", "v2"),
                    direction="inbound",
                    workload="marketing",
                    external_id="in-3",
                    active_ttl_seconds=600,
                    provisional=False,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=2,
                    retry_after_seconds=15,
                    now=t0,
                )
                self.assertEqual(in_3.fleet_free_after, 0)

                snap = store.fleet_snapshot(("v1", "v2"), 2, now=t0)
                self.assertEqual(snap.active_inbound, 2)
                self.assertEqual(snap.provisional_inbound, 1)
                self.assertEqual(snap.active_outbound, 7)
                self.assertEqual(snap.available_inbound_headroom, 0)
                self.assertEqual(snap.available_outbound_slots, 0)
            finally:
                store.close()

    def test_provisional_lease_lifecycle_activate_heartbeat_and_expiry(self) -> None:
        with TemporaryDirectory() as tmp:
            _, store = setup_store(tmp, cap_n1=4, reserved_inbound=1)
            t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
            try:
                prov = store.acquire_lease(
                    node_order=("v1", "v2"),
                    direction="inbound",
                    workload="marketing",
                    external_id="sip-1",
                    active_ttl_seconds=600,
                    provisional=True,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=1,
                    retry_after_seconds=15,
                    now=t0,
                ).lease
                self.assertEqual(prov.state, "provisional")

                # Expires automatically after 26s without activation.
                t_after = t0 + timedelta(seconds=26)
                snap = store.fleet_snapshot(("v1", "v2"), 1, now=t_after)
                self.assertEqual(snap.provisional_inbound, 0)
                self.assertEqual(snap.available_inbound_headroom, 4)

                with self.assertRaises(LeaseConflictError):
                    store.activate_lease(prov.lease_id, ttl_seconds=600, now=t_after)

                # Fresh provisional lease activated before TTL extends and supports heartbeat + release.
                prov2 = store.acquire_lease(
                    node_order=("v1", "v2"),
                    direction="inbound",
                    workload="marketing",
                    external_id="sip-2",
                    active_ttl_seconds=600,
                    provisional=True,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=1,
                    retry_after_seconds=15,
                    now=t_after,
                ).lease
                activated = store.activate_lease(prov2.lease_id, ttl_seconds=300, now=t_after + timedelta(seconds=5))
                self.assertEqual(activated.state, "active")
                hb = store.heartbeat_lease(prov2.lease_id, ttl_seconds=500, now=t_after + timedelta(seconds=100))
                self.assertGreater(hb.expires_at, activated.expires_at)

                released = store.release_lease(prov2.lease_id, now=t_after + timedelta(seconds=120))
                self.assertEqual(released.state, "released")
                # Release is idempotent.
                released_again = store.release_lease(prov2.lease_id, now=t_after + timedelta(seconds=125))
                self.assertEqual(released_again.state, "released")
            finally:
                store.close()
