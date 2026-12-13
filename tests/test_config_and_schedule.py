from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo

from headroom.config import Config
from headroom.power import StaticPowerProvider
from headroom.schedule import Schedule

from tests.mocks import write_test_config

IST = ZoneInfo("Asia/Kolkata")


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 24, hour, minute, tzinfo=IST)


class ScheduleTests(unittest.TestCase):
    def test_warm_window_overnight_and_maintenance(self) -> None:
        policy = Schedule.from_config({"open_at": "08:00", "warm_at": "07:50", "close_at": "19:00", "timezone": "Asia/Kolkata"})
        self.assertFalse(policy.allows(at(7, 49), warmup=True))
        self.assertTrue(policy.allows(at(7, 50), warmup=True))
        self.assertFalse(policy.allows(at(7, 59)))
        self.assertTrue(policy.allows(at(8, 0)))
        self.assertFalse(policy.allows(at(18, 58), margin_seconds=225))
        self.assertFalse(policy.allows(at(19, 0), warmup=True))

        overnight = Schedule.from_config(
            {"warm_at": "23:45", "open_at": "23:55", "close_at": "01:00", "weekdays": [1], "timezone": "Asia/Kolkata"}
        )
        self.assertTrue(overnight.allows(at(23, 48), warmup=True))
        self.assertTrue(overnight.allows(at(0, 15) + timedelta(days=1)))
        self.assertFalse(overnight.allows(at(1, 0) + timedelta(days=1)))

        maint = Schedule.from_config(
            {
                "open_at": "08:00",
                "warm_at": "07:50",
                "close_at": "20:00",
                "timezone": "Asia/Kolkata",
                "maintenance": [{"date": "2026-11-24", "start": "10:00", "end": "11:05"}],
            }
        )
        self.assertFalse(maint.allows(at(9, 59), margin_seconds=120))
        self.assertTrue(maint.allows(at(11, 5)))

    def test_schedule_disabled_allows_24_7_except_maintenance(self) -> None:
        always = Schedule.from_config(
            {
                "enabled": False,
                "maintenance": [{"weekday": 1, "start": "02:00", "end": "03:00"}],
                "timezone": "UTC",
            }
        )
        tuesday = datetime(2026, 11, 24, 1, 30, tzinfo=ZoneInfo("UTC"))
        self.assertTrue(always.allows(tuesday))
        self.assertFalse(always.allows(datetime(2026, 11, 24, 2, 15, tzinfo=ZoneInfo("UTC"))))


class ConfigTests(unittest.TestCase):
    def test_reads_mixed_providers_and_configurable_qualification(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg_path = write_test_config(
                Path(tmp) / "config.yaml",
                {
                    "qualification": {
                        "duration_seconds": 15,
                        "required_media_passes": 3,
                        "runner": ["python3", "-m", "dummy_probe"],
                    },
                    "scaling": {"min_warm_nodes": 1, "reserved_inbound_slots": 2},
                    "nodes": [
                        {
                            "id": "node-static",
                            "host": "127.0.0.1",
                            "port": 5091,
                            "scheme": "http",
                            "max_concurrent_calls": 6,
                            "provider": {"type": "static", "machine_type": "dev-4c"},
                        },
                        {
                            "id": "node-gcp",
                            "host": "10.0.0.2",
                            "port": 5091,
                            "scheme": "https",
                            "provider": {
                                "type": "gcp",
                                "project": "sample-project",
                                "zone": "asia-south1-a",
                                "instance": "voice-vm-02",
                            },
                        },
                    ],
                },
            )
            cfg = Config.read(cfg_path)
            self.assertEqual(cfg.qualification.duration_seconds, 15)
            self.assertEqual(cfg.qualification.required_media_passes, 3)
            self.assertEqual(cfg.nodes[0].provider.type, "static")
            self.assertEqual(cfg.nodes[1].provider.identity, ("gcp", "sample-project", "asia-south1-a", "voice-vm-02"))
            info = StaticPowerProvider().describe(cfg.nodes[0])
            self.assertEqual((info.state, info.machine_type), ("RUNNING", "dev-4c"))

    def test_rejects_duplicate_provider_instances(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg_path = write_test_config(
                Path(tmp) / "config.yaml",
                {
                    "qualification": {"runner": ["echo"]},
                    "nodes": [
                        {
                            "id": "n1",
                            "host": "10.0.0.1",
                            "provider": {"type": "gcp", "project": "p1", "zone": "z1", "instance": "vm1"},
                        },
                        {
                            "id": "n2",
                            "host": "10.0.0.2",
                            "provider": {"type": "gcp", "project": "p1", "zone": "z1", "instance": "vm1"},
                        },
                    ],
                },
            )
            with self.assertRaisesRegex(ValueError, "Duplicate provider"):
                Config.read(cfg_path)

    def test_atomic_yaml_writeback_detects_operator_edit(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg_path = write_test_config(
                Path(tmp) / "config.yaml",
                {
                    "qualification": {"runner": ["echo"], "writeback_to_config": True},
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
            cfg = Config.read(cfg_path)
            node = cfg.nodes[0]
            self.assertTrue(cfg.save_capacity(node, 5, "fp-1"))
            updated = Config.read(cfg_path).nodes[0]
            self.assertEqual((updated.requested, updated.verified_concurrency, updated.verified_fingerprint), (6, 5, "fp-1"))

            cfg_path.write_text(cfg_path.read_text().replace("max_concurrent_calls: 6", "max_concurrent_calls: 8"))
            self.assertFalse(cfg.save_capacity(node, 4, "stale"))

    def test_qualification_pacing_and_admission_gate_validation_and_fingerprint(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            node_cfg = {
                "id": "n1",
                "host": "127.0.0.1",
                "port": 5091,
                "scheme": "http",
                "max_concurrent_calls": 10,
                "provider": {"type": "static"},
            }
            health = {"release": "r1", "worker_limit": 10}
            c1 = Config.read(
                write_test_config(
                    root / "c1.yaml",
                    {
                        "qualification": {"runner": ["echo"], "inter_probe_delay_seconds": 15},
                        "nodes": [node_cfg],
                    },
                )
            )
            c2 = Config.read(
                write_test_config(
                    root / "c2.yaml",
                    {
                        "qualification": {"runner": ["echo"], "inter_probe_delay_seconds": 30},
                        "nodes": [node_cfg],
                    },
                )
            )
            c3 = Config.read(
                write_test_config(
                    root / "c3.yaml",
                    {
                        "qualification": {
                            "runner": ["echo"],
                            "inter_probe_delay_seconds": 0,
                            "max_admission_cpu_fraction": 0.85,
                            "max_admission_memory_fraction": 0.85,
                        },
                        "nodes": [node_cfg],
                    },
                )
            )
            self.assertEqual(c1.qualification.inter_probe_delay_seconds, 15.0)
            self.assertIsNone(c1.qualification.max_admission_cpu_fraction)
            self.assertEqual(c3.qualification.max_admission_cpu_fraction, 0.85)
            self.assertEqual(c3.qualification.max_admission_memory_fraction, 0.85)
            # Pacing delay does NOT alter the node capacity fingerprint; admission bounds DO.
            self.assertEqual(c1.fingerprint(c1.nodes[0], health, "m1"), c2.fingerprint(c2.nodes[0], health, "m1"))
            self.assertNotEqual(c1.fingerprint(c1.nodes[0], health, "m1"), c3.fingerprint(c3.nodes[0], health, "m1"))

            for idx, bad_qual in enumerate(
                [
                    {"runner": ["echo"], "inter_probe_delay_seconds": -1},
                    {"runner": ["echo"], "max_admission_cpu_fraction": 0},
                    {"runner": ["echo"], "max_admission_memory_fraction": 1.1},
                ]
            ):
                with self.assertRaises(ValueError):
                    Config.read(write_test_config(root / f"bad_{idx}.yaml", {"qualification": bad_qual, "nodes": [node_cfg]}))
