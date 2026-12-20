"""Empirical voice node admission and sustained-media qualification."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
from typing import Any

from .config import NodeConfig, QualificationConfig


@dataclass(frozen=True)
class Probe:
    """Normalized JSON output contract returned by external probe runners."""

    requested: int
    admitted: int
    completed: int
    expected_turns: int
    audible_replies: int
    disconnects: int
    p95_reply_ms: float
    cpu_fraction: float
    memory_fraction: float
    transcoded_both_directions: bool

    def passes(self, limits: QualificationConfig | dict[str, Any]) -> bool:
        p95_limit = _limit_value(limits, "p95_reply_ms")
        cpu_limit = _limit_value(limits, "max_cpu_fraction")
        mem_limit = _limit_value(limits, "max_memory_fraction")
        return (
            self.admitted == self.completed == self.requested
            and self.expected_turns > 0
            and self.expected_turns == self.audible_replies
            and self.disconnects == 0
            and 0 < self.p95_reply_ms <= float(p95_limit)
            and 0 < self.cpu_fraction <= float(cpu_limit)
            and 0 < self.memory_fraction <= float(mem_limit)
            and self.transcoded_both_directions
        )

    def passes_admission(self, limits: QualificationConfig | dict[str, Any]) -> bool:
        """Return True when admission setup succeeded within optional admission resource limits."""
        if self.admitted != self.requested or self.disconnects != 0:
            return False
        adm_cpu = _limit_value(limits, "max_admission_cpu_fraction", None)
        if adm_cpu is not None and not (0 < self.cpu_fraction <= float(adm_cpu)):
            return False
        adm_mem = _limit_value(limits, "max_admission_memory_fraction", None)
        if adm_mem is not None and not (0 < self.memory_fraction <= float(adm_mem)):
            return False
        return True


ProbeCallable = Callable[[int, str], Awaitable[Probe]]


def _limit_value(limits: QualificationConfig | dict[str, Any], attr: str, default: Any = None) -> Any:
    if isinstance(limits, dict):
        return limits.get(attr, default)
    return getattr(limits, attr, default)


def _limit_int(limits: QualificationConfig | dict[str, Any], attr: str, default: int) -> int:
    value = _limit_value(limits, attr, default)
    return int(default if value is None else value)


async def qualify(
    node: Any,
    worker_limit: int,
    limits: QualificationConfig | dict[str, Any],
    probe: ProbeCallable,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> int:
    """Measure maximum sustainable concurrency via admission binary search + consecutive media verification."""
    delay_seconds = max(0.0, float(_limit_value(limits, "inter_probe_delay_seconds", 15.0)))
    has_probed = False

    async def run_paced_probe(count: int, phase: str) -> Probe:
        nonlocal has_probed
        if has_probed and delay_seconds > 0:
            await sleep(delay_seconds)
        has_probed = True
        return await probe(count, phase)

    requested = getattr(node, "requested", None)
    if requested:
        if int(requested) > int(worker_limit):
            raise RuntimeError("Requested count exceeds the node's configured worker_limit")
        candidate = int(requested)
    else:
        ceiling = _limit_int(limits, "discovery_ceiling", 15)
        high = min(ceiling, int(worker_limit))
        low = 0
        while low < high:
            middle = (low + high + 1) // 2
            result = await run_paced_probe(middle, "admission")
            if result.passes_admission(limits):
                low = middle
            else:
                high = middle - 1
        candidate = low

    required_passes = max(1, _limit_int(limits, "required_media_passes", 2))
    while candidate > 0:
        passed_all = True
        for _ in range(required_passes):
            result = await run_paced_probe(candidate, "media")
            if not result.passes(limits):
                passed_all = False
                break
        if passed_all:
            return candidate
        candidate -= 1
    return 0


async def run_probe(limits: QualificationConfig, node: NodeConfig, count: int, phase: str) -> Probe:
    """Invoke configured external probe runner subprocess and parse Probe JSON."""
    if not node.test_endpoint:
        raise RuntimeError(f"Missing isolated qualification test_endpoint for node {node.id!r}")

    limits.report_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        *limits.runner,
        "--node",
        node.id,
        "--endpoint",
        node.test_endpoint,
        "--token-env",
        node.effective_test_token_env or "",
        "--calls",
        str(count),
        "--phase",
        phase,
        "--setup-timeout",
        str(limits.setup_timeout_seconds),
        "--duration",
        str(limits.duration_seconds),
        "--reports",
        str(limits.report_dir),
    ]
    if node.effective_test_ca_file_env:
        cmd.extend(["--ca-file-env", node.effective_test_ca_file_env])
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    timeout_seconds = limits.setup_timeout_seconds + max(
        limits.duration_seconds + 90,
        limits.duration_seconds * 2,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        process.kill()
        await process.wait()
        raise

    if process.returncode:
        stderr_hint = err.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"Qualification probe for {node.id} was inconclusive (exit {process.returncode}): {stderr_hint}"
        )

    payload = json.loads(out.decode("utf-8"))
    result = Probe(**payload)
    if result.requested != count or not 0 <= result.admitted <= count:
        raise RuntimeError("Qualification runner returned unexpected call counters")
    return result
