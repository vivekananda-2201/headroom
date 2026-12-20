import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from headroom.config import Config, QualificationConfig
from headroom.qualification import Probe, qualify, run_probe

from tests.mocks import write_test_config


def make_probe(count: int, *, passes: bool = True) -> Probe:
    return Probe(
        requested=count,
        admitted=count if passes else max(0, count - 1),
        completed=count if passes else max(0, count - 1),
        expected_turns=count * 4,
        audible_replies=count * 4,
        disconnects=0,
        p95_reply_ms=1450.0,
        cpu_fraction=0.52,
        memory_fraction=0.35,
        transcoded_both_directions=True,
    )


class QualificationTests(unittest.IsolatedAsyncioTestCase):
    base_limits = {
        "discovery_ceiling": 15,
        "required_media_passes": 2,
        "inter_probe_delay_seconds": 0.0,
        "p95_reply_ms": 3000.0,
        "max_cpu_fraction": 0.80,
        "max_memory_fraction": 0.80,
    }

    async def test_manual_requested_count_steps_down_until_consecutive_passes(self) -> None:
        seen: list[tuple[int, str]] = []

        async def fake_probe(count: int, phase: str) -> Probe:
            seen.append((count, phase))
            return make_probe(count, passes=(count <= 5))

        measured = await qualify(SimpleNamespace(requested=6), 15, self.base_limits, fake_probe)
        self.assertEqual(measured, 5)
        self.assertEqual(seen, [(6, "media"), (5, "media"), (5, "media")])

    async def test_configurable_required_media_passes(self) -> None:
        seen: list[tuple[int, str]] = []

        async def fake_probe(count: int, phase: str) -> Probe:
            seen.append((count, phase))
            return make_probe(count, passes=True)

        limits_three = {**self.base_limits, "required_media_passes": 3}
        measured = await qualify(SimpleNamespace(requested=4), 10, limits_three, fake_probe)
        self.assertEqual(measured, 4)
        self.assertEqual(seen, [(4, "media"), (4, "media"), (4, "media")])

    async def test_discovery_binary_search_then_media_stepdown(self) -> None:
        seen: list[tuple[int, str]] = []

        async def fake_probe(count: int, phase: str) -> Probe:
            seen.append((count, phase))
            max_ok = 12 if phase == "admission" else 10
            return make_probe(count, passes=(count <= max_ok))

        measured = await qualify(SimpleNamespace(requested=None), 15, self.base_limits, fake_probe)
        self.assertEqual(measured, 10)
        self.assertIn((12, "media"), seen)
        self.assertEqual(seen[-2:], [(10, "media"), (10, "media")])

    async def test_inconclusive_probe_propagates_timeout(self) -> None:
        with self.assertRaises(TimeoutError):
            await qualify(SimpleNamespace(requested=6), 15, self.base_limits, AsyncMock(side_effect=TimeoutError))

    async def test_subprocess_run_probe_executes_and_validates_json(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "probe_stub.py"
            script.write_text(
                "\n".join(
                    [
                        "import argparse, json",
                        "p = argparse.ArgumentParser()",
                        "for f in ('node','endpoint','token-env','phase','reports'): p.add_argument('--'+f, required=True)",
                        "for f in ('calls','setup-timeout','duration'): p.add_argument('--'+f, type=int, required=True)",
                        "a = p.parse_args()",
                        "print(json.dumps({",
                        "  'requested': a.calls, 'admitted': a.calls, 'completed': a.calls,",
                        "  'expected_turns': a.calls * 2, 'audible_replies': a.calls * 2,",
                        "  'disconnects': 0, 'p95_reply_ms': 950.0, 'cpu_fraction': 0.40,",
                        "  'memory_fraction': 0.25, 'transcoded_both_directions': True,",
                        "}))",
                    ]
                ),
                encoding="utf-8",
            )
            cfg_path = write_test_config(
                root / "config.yaml",
                {
                    "qualification": {
                        "duration_seconds": 5,
                        "required_media_passes": 1,
                        "runner": [sys.executable, str(script)],
                        "report_dir": str(root / "reports"),
                    },
                    "nodes": [
                        {
                            "id": "v1",
                            "host": "127.0.0.1",
                            "port": 5091,
                            "scheme": "http",
                            "test_endpoint": "http://127.0.0.1:5093",
                            "provider": {"type": "static"},
                        }
                    ],
                },
            )
            cfg = Config.read(cfg_path)
            probe = await run_probe(cfg.qualification, cfg.nodes[0], 4, "media")
            self.assertEqual(probe.requested, 4)
            self.assertTrue(probe.passes(cfg.qualification))

    async def test_inter_probe_delay_invoked_between_every_probe_without_trailing_sleep(self) -> None:
        seen: list[tuple[int, str]] = []
        sleeps: list[float] = []

        async def fake_probe(count: int, phase: str) -> Probe:
            seen.append((count, phase))
            return make_probe(count, passes=(count <= 6))

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        limits = {**self.base_limits, "inter_probe_delay_seconds": 15.0}
        measured = await qualify(SimpleNamespace(requested=None), 10, limits, fake_probe, sleep=fake_sleep)
        self.assertEqual(measured, 6)
        self.assertEqual(len(sleeps), len(seen) - 1)
        self.assertTrue(all(delay == 15.0 for delay in sleeps))

    async def test_admission_cpu_and_memory_gates_cap_discovery_search(self) -> None:
        async def cpu_heavy_probe(count: int, phase: str) -> Probe:
            cpu = 0.75 if count <= 8 else 0.93
            return Probe(
                requested=count,
                admitted=count,
                completed=count,
                expected_turns=count * 4,
                audible_replies=count * 4,
                disconnects=0,
                p95_reply_ms=1100.0,
                cpu_fraction=cpu,
                memory_fraction=0.40,
                transcoded_both_directions=True,
            )

        cpu_limits = {**self.base_limits, "max_admission_cpu_fraction": 0.85}
        self.assertEqual(await qualify(SimpleNamespace(requested=None), 12, cpu_limits, cpu_heavy_probe), 8)

        async def mem_heavy_probe(count: int, phase: str) -> Probe:
            mem = 0.70 if count <= 6 else 0.91
            return Probe(
                requested=count,
                admitted=count,
                completed=count,
                expected_turns=count * 4,
                audible_replies=count * 4,
                disconnects=0,
                p95_reply_ms=1100.0,
                cpu_fraction=0.50,
                memory_fraction=mem,
                transcoded_both_directions=True,
            )

        mem_limits = {**self.base_limits, "max_admission_memory_fraction": 0.85}
        self.assertEqual(await qualify(SimpleNamespace(requested=None), 10, mem_limits, mem_heavy_probe), 6)

    async def test_run_probe_timeout_scales_with_setup_duration_and_teardown_slack(self) -> None:
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = write_test_config(
                root / "config.yaml",
                {
                    "qualification": {
                        "setup_timeout_seconds": 35,
                        "duration_seconds": 60,
                        "required_media_passes": 1,
                        "runner": [sys.executable, "-c", "pass"],
                        "report_dir": str(root / "reports"),
                    },
                    "nodes": [
                        {
                            "id": "v1",
                            "host": "127.0.0.1",
                            "port": 5091,
                            "scheme": "http",
                            "test_endpoint": "http://127.0.0.1:5093",
                            "provider": {"type": "static"},
                        }
                    ],
                },
            )
            cfg = Config.read(cfg_path)
            seen_timeouts: list[float] = []

            class DummyProcess:
                returncode = 0

                async def communicate(self):
                    return (
                        b'{"requested": 4, "admitted": 4, "completed": 4, "expected_turns": 8, '
                        b'"audible_replies": 8, "disconnects": 0, "p95_reply_ms": 950.0, '
                        b'"cpu_fraction": 0.4, "memory_fraction": 0.25, "transcoded_both_directions": true}',
                        b"",
                    )

            async def fake_wait_for(coro, timeout):
                seen_timeouts.append(timeout)
                return await coro

            with (
                patch("headroom.qualification.asyncio.create_subprocess_exec", AsyncMock(return_value=DummyProcess())),
                patch("headroom.qualification.asyncio.wait_for", fake_wait_for),
            ):
                await run_probe(cfg.qualification, cfg.nodes[0], 4, "media")
            self.assertEqual(seen_timeouts, [185])

    async def test_test_token_and_ca_file_env_excluded_from_identity_and_passed_to_runner(self) -> None:
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_node = {
                "id": "voice-01",
                "host": "127.0.0.1",
                "port": 5097,
                "scheme": "http",
                "token_env": "PRIMARY_NODE_TOKEN",
                "ca_file_env": "PRIMARY_NODE_CA",
                "test_endpoint": "http://127.0.0.1:5093",
                "provider": {"type": "static"},
            }
            qual_block = {"runner": [sys.executable, "-c", "pass"], "report_dir": str(root / "reports")}
            p1 = write_test_config(root / "c1.yaml", {"qualification": qual_block, "nodes": [base_node]})
            p2 = write_test_config(
                root / "c2.yaml",
                {
                    "qualification": qual_block,
                    "nodes": [
                        {
                            **base_node,
                            "test_token_env": "QUAL_TOKEN",
                            "test_ca_file_env": "QUAL_CA",
                        }
                    ]
                },
            )
            c1, c2 = Config.read(p1), Config.read(p2)
            self.assertEqual(c1.nodes[0].identity_hash(), c2.nodes[0].identity_hash())

            seen_cmd: list[str] = []

            class DummyProcess:
                returncode = 0

                async def communicate(self):
                    return (
                        b'{"requested": 2, "admitted": 2, "completed": 2, "expected_turns": 4, '
                        b'"audible_replies": 4, "disconnects": 0, "p95_reply_ms": 800.0, '
                        b'"cpu_fraction": 0.3, "memory_fraction": 0.2, "transcoded_both_directions": true}',
                        b"",
                    )

            async def fake_exec(*cmd, **kwargs):
                seen_cmd.extend(cmd)
                return DummyProcess()

            with patch("headroom.qualification.asyncio.create_subprocess_exec", fake_exec):
                await run_probe(c2.qualification, c2.nodes[0], 2, "admission")
            self.assertEqual(seen_cmd[seen_cmd.index("--token-env") + 1], "QUAL_TOKEN")
            self.assertEqual(seen_cmd[seen_cmd.index("--ca-file-env") + 1], "QUAL_CA")
