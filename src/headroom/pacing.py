"""Global Vobiz CPS and concurrency pacer shared safely across unified calls and legacy leases."""

from __future__ import annotations

from collections import deque
import threading
import time


class GlobalPacer:
    """In-process CPS sliding-window gate (single-worker --workers 1 invariant).

    Guard 1: Concurrency is NEVER computed by summing active `headroom_calls` and
    `headroom_leases`, because unified calls also hold an in-process lease.
    Instead callers pass:
      effective_inflight = live_leases_count + queued_unleased_calls_count
    """

    def __init__(self, *, max_cps: float = 1.0, max_concurrent: int = 3) -> None:
        self.max_cps = max(0.1, float(max_cps))
        self.max_concurrent = max(1, int(max_concurrent))
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    def _prune(self, now_mono: float) -> None:
        cutoff = now_mono - 1.0
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def update_limits(self, *, max_cps: float, max_concurrent: int) -> None:
        """Hot-update global pacing bounds atomically under lock."""
        with self._lock:
            self.max_cps = max(0.1, float(max_cps))
            self.max_concurrent = max(1, int(max_concurrent))

    def snapshot(self, *, effective_inflight: int, now_mono: float | None = None) -> dict[str, float | int]:
        """Return live pacer gauge metrics for Control Center overview."""
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            self._prune(now)
            return {
                "max_cps": self.max_cps,
                "max_concurrent": self.max_concurrent,
                "effective_inflight": int(effective_inflight),
                "recent_1s_starts": len(self._timestamps),
            }

    def check_and_reserve_cps(
        self,
        *,
        effective_inflight: int,
        app_inflight: int = 0,
        app_max_concurrent: int | None = None,
        app_max_cps: float | None = None,
        now_mono: float | None = None,
    ) -> tuple[bool, str, int]:
        """Atomically test concurrency + CPS limits; returns (allowed, reason, retry_after_s)."""
        if effective_inflight >= self.max_concurrent:
            return False, "pacing_limit", 5
        if app_max_concurrent is not None and app_inflight >= app_max_concurrent:
            return False, "app_concurrency_limit", 5

        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            self._prune(now)
            effective_cps = self.max_cps
            if app_max_cps is not None:
                effective_cps = min(effective_cps, max(0.1, float(app_max_cps)))
            cap = max(1, int(effective_cps)) if effective_cps >= 1.0 else 1
            min_interval = 1.0 / max(0.1, effective_cps)
            if len(self._timestamps) >= cap:
                wait = max(1, int(1.0 - (now - self._timestamps[0]) + 0.99))
                return False, "pacing_limit", wait
            if effective_cps < 1.0 and self._timestamps and (now - self._timestamps[-1]) < min_interval:
                wait = max(1, int(min_interval - (now - self._timestamps[-1]) + 0.99))
                return False, "pacing_limit", wait
            self._timestamps.append(now)
            return True, "", 0
