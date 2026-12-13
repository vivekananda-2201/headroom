from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from headroom.config import Config
from headroom.leases import LeaseConflictError, NodeBusyError
from headroom.store import create_store

from tests.mocks import write_test_config


def make_config(tmp: str, db_name: str = "state.db") -> Config:
    path = write_test_config(
        Path(tmp) / "config.yaml",
        {
            "store": {"backend": "sqlite", "sqlite_path": db_name},
            "qualification": {"runner": ["echo"]},
            "scaling": {"min_warm_nodes": 1, "reserved_inbound_slots": 2},
            "nodes": [
                {
                    "id": "n1",
                    "host": "127.0.0.1",
                    "port": 5091,
                    "scheme": "http",
                    "max_concurrent_calls": 6,
                    "provider": {"type": "static"},
                }
            ],
        },
    )
    return Config.read(path)


class SQLiteStoreTests(unittest.TestCase):
    def test_advisory_file_leader_lock_is_exclusive(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            s1 = create_store(cfg)
            s2 = create_store(cfg)
            try:
                s1.ensure_schema()
                self.assertTrue(s1.try_acquire_leader())
                self.assertTrue(s1.keepalive_leader())
                self.assertFalse(s2.try_acquire_leader())
                s1.release_leader()
                self.assertTrue(s2.try_acquire_leader())
            finally:
                s1.close()
                s2.close()

    def test_identity_change_resets_persisted_capacity_and_idempotent_leases(self) -> None:
        with TemporaryDirectory() as tmp:
            now = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
            cfg = make_config(tmp)
            store = create_store(cfg)
            try:
                store.ensure_schema()
                store.sync_config_nodes(cfg.nodes, now)
                store.update_node_running(
                    "n1",
                    machine_type="static",
                    health={"usable": True, "ready": True, "draining": False, "boot_id": "b1", "release": "r1", "worker_limit": 6},
                    computed_fingerprint="fp-1",
                    now=now,
                )
                store.begin_qualification("n1", now)
                store.finish_qualification("n1", capacity=6, fingerprint="fp-1", retry_after=None, now=now)
                self.assertEqual(store.get_node("n1").verified_capacity, 6)

                # Idempotent retry returns the same lease without allocating twice.
                o1 = store.acquire_lease(
                    node_order=("n1",),
                    direction="inbound",
                    workload="marketing",
                    external_id="call-1",
                    active_ttl_seconds=300,
                    provisional=False,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=2,
                    retry_after_seconds=15,
                    now=now,
                )
                o2 = store.acquire_lease(
                    node_order=("n1",),
                    direction="inbound",
                    workload="marketing",
                    external_id="call-1",
                    active_ttl_seconds=300,
                    provisional=False,
                    provisional_ttl_seconds=25,
                    reserved_inbound_slots=2,
                    retry_after_seconds=15,
                    now=now,
                )
                self.assertTrue(o1.created)
                self.assertFalse(o2.created)
                self.assertEqual(o1.lease.lease_id, o2.lease.lease_id)

                with self.assertRaises(LeaseConflictError):
                    store.acquire_lease(
                        node_order=("n1",),
                        direction="outbound",
                        workload="marketing",
                        external_id="call-1",
                        active_ttl_seconds=300,
                        provisional=False,
                        provisional_ttl_seconds=25,
                        reserved_inbound_slots=2,
                        retry_after_seconds=15,
                        now=now,
                    )

                with self.assertRaises(NodeBusyError):
                    store.begin_qualification("n1", now)

                # Modifying static node spec invalidates persisted capacity on next sync.
                cfg_path = cfg.path
                cfg_path.write_text(cfg_path.read_text().replace("port: 5091", "port: 5092"))
                cfg2 = Config.read(cfg_path)
                store.sync_config_nodes(cfg2.nodes, now)
                self.assertEqual(store.get_node("n1").verified_capacity, 0)
            finally:
                store.close()
