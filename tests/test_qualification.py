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
