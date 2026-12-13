"""Elastic voice fleet lifecycle controller."""

import asyncio
from datetime import datetime, timedelta
import logging
import threading
from typing import Any

import httpx

from .config import Config, NodeConfig
from .leases import NodeBusyError, NodeNotFoundError, utc_now
from .node_client import NodeClient
from .power import FleetPowerRouter, PowerProvider
from .qualification import ProbeCallable, qualify, run_probe
from .store import StateStore

log = logging.getLogger(__name__)


class FleetController:
    """Reconciles VM power states, empirical qualification, draining, and orphan leases."""

    def __init__(
        self,
        config: Config,
        store: StateStore,
        *,
        power: PowerProvider | None = None,
        node_client: NodeClient | None = None,
        probe: ProbeCallable | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.power: Any = power or FleetPowerRouter()
        self.nodes = node_client or NodeClient(timeout_seconds=config.server.request_timeout_seconds)
        self.probe_fn = probe or (lambda node, count, phase: run_probe(self.config.qualification, node, count, phase))
        self._qual_tasks: dict[str, asyncio.Task[tuple[int, str]]] = {}
        self._manual_qual_nodes: set[str] = set()
        self._wake_event = asyncio.Event()
        self._urgent_lock = threading.Lock()
        self._pending_urgent_wake = False

    def request_urgent_wake(self) -> None:
        """Signal controller from HTTP handlers to wake sleeping capacity immediately."""
        with self._urgent_lock:
            self._pending_urgent_wake = True
        try:
            loop = asyncio.get_running_loop()
            if not loop.is_closed():
                self._wake_event.set()
        except RuntimeError:
            pass

    def _consume_urgent_wake(self) -> bool:
        with self._urgent_lock:
            flag = self._pending_urgent_wake
            self._pending_urgent_wake = False
            return flag

    async def wait_next_tick(self, timeout_seconds: float) -> None:
        """Sleep until next periodic tick OR immediate urgent wake notification."""
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            self._wake_event.clear()

    async def restore(self, now: datetime | None = None) -> None:
        """Ensure schema and sync configured nodes into StateStore."""
        current = now or utc_now()
        await asyncio.to_thread(self.store.ensure_schema)
        await asyncio.to_thread(self.store.sync_config_nodes, self.config.nodes, current)

    async def shutdown(self) -> None:
        """Cancel background qualification tasks cleanly."""
        tasks = [task for task in self._qual_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._qual_tasks.clear()
        self._manual_qual_nodes.clear()

    def _launch_qualification(
        self,
        node: NodeConfig,
        worker_limit: int,
        fingerprint: str,
        started_at: datetime,
        *,
        manual: bool = False,
    ) -> asyncio.Task[tuple[int, str]]:
        async def _measure() -> tuple[int, str]:
            cooldown_until = started_at + timedelta(minutes=self.config.scaling.cooldown_minutes)
            try:
                measured = await qualify(
                    node,
                    worker_limit,
                    self.config.qualification,
                    lambda count, phase: self.probe_fn(node, count, phase),
                )
                committed = measured > 0
                if committed and self.config.qualification.writeback_to_config:
                    committed = await asyncio.to_thread(self.config.save_capacity, node, measured, fingerprint)
                if committed:
                    await asyncio.to_thread(
                        self.store.finish_qualification,
                        node.id,
                        capacity=measured,
                        fingerprint=fingerprint,
                        retry_after=None,
                        now=utc_now(),
                    )
                else:
                    await asyncio.to_thread(
                        self.store.finish_qualification,
                        node.id,
                        capacity=None,
                        fingerprint=None,
                        retry_after=cooldown_until,
                        now=utc_now(),
                    )
                return measured, fingerprint
            except asyncio.CancelledError:
                await asyncio.to_thread(
                    self.store.finish_qualification,
                    node.id,
                    capacity=None,
                    fingerprint=None,
                    retry_after=None,
                    now=utc_now(),
                )
                raise
            except Exception:
                log.exception("Qualification probe failed for node %s", node.id)
                await asyncio.to_thread(
                    self.store.finish_qualification,
                    node.id,
                    capacity=None,
                    fingerprint=None,
                    retry_after=cooldown_until,
                    now=utc_now(),
                )
                return 0, fingerprint
            finally:
                current_task = self._qual_tasks.get(node.id)
                if current_task is asyncio.current_task():
                    self._qual_tasks.pop(node.id, None)
                    self._manual_qual_nodes.discard(node.id)

        if manual:
            self._manual_qual_nodes.add(node.id)
        else:
            self._manual_qual_nodes.discard(node.id)
        task = asyncio.create_task(_measure(), name=f"qualify-{node.id}")
        self._qual_tasks[node.id] = task
        return task

    async def _harvest_completed_qualification(self, node: NodeConfig) -> None:
        task = self._qual_tasks.get(node.id)
        if task is None or not task.done():
            return
        self._qual_tasks.pop(node.id, None)
        try:
            task.result()
        except Exception:
            pass

    async def trigger_manual_qualification(self, node_id: str, now: datetime | None = None) -> None:
        """Validate node readiness and atomically start a qualification task (or raise 404/409)."""
        current = now or utc_now()
        node = self.config.node(node_id)
        if node is None:
            raise NodeNotFoundError(f"Unknown node {node_id!r}")

        node_state = await asyncio.to_thread(self.store.get_node, node_id)
        if node_state is None or node_state.power_state != "RUNNING":
            raise NodeBusyError(f"Node '{node_id}' must be RUNNING before manual qualification")

        try:
            health_obj = await self.nodes.ready(node)
        except Exception as exc:
            raise NodeBusyError(f"Node '{node_id}' ready endpoint unavailable: {exc}") from exc

        health = health_obj.to_health_dict()
        if not health["usable"]:
            raise NodeBusyError(f"Node '{node_id}' reported usable=false")

        machine_type = node_state.machine_type or "unknown"
        fingerprint = self.config.fingerprint(node, health, machine_type)
        await asyncio.to_thread(
            self.store.update_node_running,
            node.id,
            machine_type=machine_type,
            health=health,
            computed_fingerprint=fingerprint,
            now=current,
        )
        await asyncio.to_thread(
            self.store.begin_qualification,
            node.id,
            current,
            remote_active_calls=health["active_calls"],
        )
        self._launch_qualification(node, health["worker_limit"], fingerprint, current, manual=True)

    async def set_admin_drain(self, node_id: str, drain: bool, now: datetime | None = None) -> dict[str, Any]:
        """Set or clear persistent operator admin_draining without touching auto-drain semantics."""
        current = now or utc_now()
        node = self.config.node(node_id)
        if node is None:
            raise NodeNotFoundError(f"Unknown node {node_id!r}")
        state = await asyncio.to_thread(self.store.get_node, node_id)
        remote_draining: bool | None = None
        active_calls = 0
        if state is not None and state.power_state == "RUNNING":
            try:
                res = await self.nodes.drain(node, drain=drain)
                remote_draining = res.draining
                active_calls = res.active_calls
            except Exception:
                log.warning("Node %s unreachable during admin drain=%s; persisting DB state", node_id, drain)
        updated = await asyncio.to_thread(
            self.store.set_admin_drain,
            node_id,
            drain,
            current,
            remote_draining=remote_draining,
        )
        return {
            "node_id": updated.node_id,
            "admin_draining": updated.admin_draining,
            "draining": updated.effective_draining,
            "active_calls": active_calls,
        }

    async def refresh_node(self, node: NodeConfig, now: datetime, in_service: bool) -> dict[str, Any] | None:
        """Sync VM power state, health, fingerprint validity, and drain parity with node."""
        await self._harvest_completed_qualification(node)

        power_info = await asyncio.to_thread(self.power.describe, node)
        if power_info.state != "RUNNING":
            await asyncio.to_thread(self.store.update_node_offline, node.id, power_info.state, power_info.machine_type, now)
            return None

        health: dict[str, Any] | None = None
        try:
            health = (await self.nodes.ready(node)).to_health_dict()
        except Exception:
            log.warning("Node %s ready check failed while power=RUNNING", node.id)

        computed_fp = (
            self.config.fingerprint(node, health, power_info.machine_type)
            if (health and health["usable"])
            else None
        )
        node_state, expired_by_reboot = await asyncio.to_thread(
            self.store.update_node_running,
            node.id,
            machine_type=power_info.machine_type,
            health=health,
            computed_fingerprint=computed_fp,
            now=now,
        )
        if expired_by_reboot:
            log.warning("Expired %d stale lease(s) on %s after boot_id change", expired_by_reboot, node.id)

        if health is None or not health["usable"]:
            return health

        # Keep remote drain state aligned with admin_draining without ever clearing admin_draining automatically.
        if node_state.admin_draining:
            if not health["draining"]:
                try:
                    res = await self.nodes.drain(node, drain=True)
                    await asyncio.to_thread(
                        self.store.set_node_timers,
                        node.id,
                        now,
                        node_draining=res.draining,
                        ready=False,
                    )
                    health["draining"] = res.draining
                    health["ready"] = False
                except Exception:
                    log.warning("Failed to enforce admin_draining on %s", node.id)
        elif not node_state.draining and not node_state.qualifying and health["draining"]:
            try:
                res = await self.nodes.drain(node, drain=False)
                await asyncio.to_thread(
                    self.store.set_node_timers,
                    node.id,
                    now,
                    node_draining=res.draining,
                    ready=bool(health["usable"] and not res.draining),
                )
                health["draining"] = res.draining
                health["ready"] = bool(health["usable"] and not res.draining)
            except Exception:
                log.warning("Failed to clear auto-drain on %s", node.id)

        # Launch automatic empirical qualification if node needs capacity measurement.
        should_qualify = (
            in_service
            and self.config.qualification.auto_qualify
            and not node_state.admin_draining
            and node_state.verified_capacity == 0
            and not node_state.qualifying
            and (node_state.retry_after is None or now >= node_state.retry_after)
            and computed_fp is not None
        )
        if should_qualify:
            try:
                await asyncio.to_thread(
                    self.store.begin_qualification,
                    node.id,
                    now,
                    remote_active_calls=health["active_calls"],
                )
                assert computed_fp is not None
                self._launch_qualification(node, health["worker_limit"], computed_fp, now)
            except NodeBusyError:
                pass

        return health

    async def reconcile_leases(self, now: datetime) -> None:
        """Expire elapsed provisional leases and verify expired active leases against live node jobs."""
        await asyncio.to_thread(self.store.expire_stale_provisional, now)
        expired_active = await asyncio.to_thread(self.store.list_expired_active_leases, now)
        if not expired_active:
            return

        nodes_by_id = {n.node_id: n for n in await asyncio.to_thread(self.store.list_nodes, tuple(n.id for n in self.config.nodes))}
        for lease in expired_active:
            node_cfg = nodes_by_id.get(lease.node_id)
            node_cfg_obj = self.config.node(lease.node_id)
            if node_cfg is None or node_cfg_obj is None or node_cfg.power_state != "RUNNING" or not node_cfg.usable:
                await asyncio.to_thread(self.store.expire_lease, lease.lease_id, now)
                continue

            age_seconds = (now - lease.created_at).total_seconds()
            if age_seconds >= self.config.scaling.max_lease_lifetime_seconds:
                await asyncio.to_thread(self.store.expire_lease, lease.lease_id, now)
                continue

            try:
                still_active = await self.nodes.job_active(node_cfg_obj, lease.external_id)
                if not still_active:
                    await asyncio.to_thread(self.store.expire_lease, lease.lease_id, now)
                else:
                    await asyncio.to_thread(
                        self.store.extend_reconciled_lease,
                        lease.lease_id,
                        min(60, lease.active_ttl_seconds),
                        now,
                    )
            except httpx.HTTPError:
                log.warning("Failed to reconcile active lease %s on %s", lease.lease_id, lease.node_id)

    async def ensure_started(self, node: NodeConfig, now: datetime, *, urgent: bool = False) -> bool:
        """Boot a TERMINATED VM if manage_power is enabled and cooldown/boot guard allows."""
        if not self.config.server.manage_power:
            return False
        state = await asyncio.to_thread(self.store.get_node, node.id)
        if state is None or state.power_state != "TERMINATED":
            return False
        if state.boot_since and now < state.boot_since + timedelta(seconds=self.config.scaling.boot_timeout_seconds):
            return False
        if state.cooldown_until and now < state.cooldown_until and not urgent:
            return False

        await asyncio.to_thread(
            self.store.set_node_timers,
            node.id,
            now,
            boot_since=now,
            idle_since=now,
            power_state="STARTING",
        )
        await asyncio.to_thread(self.power.start, node)
        return True

    async def stop_idle(self, node: NodeConfig, now: datetime) -> bool:
        """Atomically lock draining=True when live_leases==0, verify remote active_calls==0, then stop VM."""
        if not self.config.server.manage_power:
            return False

        locked_for_drain = await asyncio.to_thread(self.store.begin_auto_drain_for_stop, node.id, now)
        if not locked_for_drain:
            return False

        state = await asyncio.to_thread(self.store.get_node, node.id)
        preserve_admin_drain = bool(state and state.admin_draining)

        try:
            drain_res = await self.nodes.drain(node, drain=True)
        except Exception:
            await asyncio.to_thread(
                self.store.rollback_auto_drain,
                node.id,
                now,
                remote_draining=preserve_admin_drain,
            )
            return False

        if drain_res.active_calls > 0:
            remote_state = True
            if not preserve_admin_drain:
                try:
                    undrain = await self.nodes.drain(node, drain=False)
                    remote_state = undrain.draining
                except Exception:
                    pass
            await asyncio.to_thread(self.store.rollback_auto_drain, node.id, now, remote_draining=remote_state)
            return False

        try:
            await asyncio.to_thread(self.power.stop, node)
        except Exception:
            remote_state = drain_res.draining
            if not preserve_admin_drain:
                try:
                    undrain = await self.nodes.drain(node, drain=False)
                    remote_state = undrain.draining
                except Exception:
                    pass
            await asyncio.to_thread(self.store.rollback_auto_drain, node.id, now, remote_draining=remote_state)
            raise

        cooldown_until = now + timedelta(minutes=self.config.scaling.cooldown_minutes)
        await asyncio.to_thread(self.store.mark_node_stopped, node.id, cooldown_until, now)
        return True

    async def tick(self, now: datetime | None = None) -> dict[str, Any]:
        """Execute one full fleet reconciliation, commissioning, scaling, and cleanup cycle."""
        current = now or utc_now()
        node_order = tuple(n.id for n in self.config.nodes)
        in_service = self.config.schedule.allows(current, warmup=True)
        effective_min_warm = (
            self.config.scaling.min_warm_nodes if in_service else self.config.scaling.off_hours_min_warm_nodes
        )

        health_by_id: dict[str, dict[str, Any] | None] = {}
        for node in self.config.nodes:
            try:
                health_by_id[node.id] = await self.refresh_node(node, current, in_service)
            except Exception:
                log.exception("Failed refreshing node %s", node.id)
                health_by_id[node.id] = None

        await self.reconcile_leases(current)

        urgent_demanded = self._consume_urgent_wake()
        node_states = {s.node_id: s for s in await asyncio.to_thread(self.store.list_nodes, node_order)}
        snapshot = await asyncio.to_thread(
            self.store.fleet_snapshot,
            node_order,
            self.config.scaling.reserved_inbound_slots,
            current,
        )
        occupancy = {row["id"]: int(row["occupied_slots"]) for row in snapshot.nodes}

        # Update idle_since timestamps across nodes.
        for node in self.config.nodes:
            state = node_states.get(node.id)
            if state is None:
                continue
            remote_active = int((health_by_id.get(node.id) or {}).get("active_calls", 0))
            busy = occupancy.get(node.id, 0) > 0 or remote_active > 0
            if busy and state.idle_since is not None:
                await asyncio.to_thread(self.store.set_node_timers, node.id, current, idle_since=None)
            elif not busy and state.power_state == "RUNNING" and state.idle_since is None:
                await asyncio.to_thread(self.store.set_node_timers, node.id, current, idle_since=current)

        node_states = {s.node_id: s for s in await asyncio.to_thread(self.store.list_nodes, node_order)}

        # 1) Warm floor startup (fixes legacy break bug).
        if in_service or effective_min_warm > 0:
            for warm_node in self.config.nodes[:effective_min_warm]:
                st = node_states.get(warm_node.id)
                if st and st.power_state == "TERMINATED":
                    await self.ensure_started(warm_node, current, urgent=False)

        # 2) Commission at most one unverified overflow node during service hours.
        if in_service and not any(t and not t.done() for t in self._qual_tasks.values()):
            unverified_overflow = [
                n for n in self.config.nodes[effective_min_warm:]
                if node_states.get(n.id) and not node_states[n.id].verified_fingerprint
            ]
            if unverified_overflow and not any(
                node_states[n.id].power_state in {"RUNNING", "STARTING"} for n in unverified_overflow
            ):
                await self.ensure_started(unverified_overflow[0], current, urgent=False)

        # 3) Urgent wake when capacity ran short or inbound consumed into headroom.
        if urgent_demanded and (in_service or self.config.scaling.allow_off_hours_wake):
            for node in self.config.nodes:
                st = node_states.get(node.id)
                if st and st.power_state == "TERMINATED":
                    if await self.ensure_started(node, current, urgent=True):
                        break

        # 4) Reactive fleet-wide inbound headroom check + pairwise prewarm/emergency hysteresis.
        total_live = (
            snapshot.active_inbound
            + snapshot.active_outbound
            + snapshot.provisional_inbound
            + snapshot.provisional_outbound
        )
        headroom_low = (
            in_service
            and total_live > 0
            and snapshot.available_inbound_headroom < self.config.scaling.reserved_inbound_slots
        )
        if headroom_low:
            for node in self.config.nodes:
                st = node_states.get(node.id)
                if st and st.power_state == "TERMINATED":
                    if await self.ensure_started(node, current, urgent=True):
                        break

        urgent_targets: set[str] = set()
        prewarm_keep_targets: set[str] = set()

        for idx, node in enumerate(self.config.nodes):
            state = node_states.get(node.id)
            if state is None:
                continue

            if not in_service and state.qualifying and node.id in self._qual_tasks and node.id not in self._manual_qual_nodes:
                self._qual_tasks[node.id].cancel()

            if in_service and idx > 0:
                prev = self.config.nodes[idx - 1]
                prev_state = node_states.get(prev.id)
                if prev_state and prev_state.verified_capacity > 0:
                    normal, emergency = prev.thresholds(prev_state.verified_capacity)
                    pressure = occupancy.get(prev.id, 0)
                    if pressure < normal and not state.armed:
                        await asyncio.to_thread(self.store.set_node_timers, node.id, current, armed=True)
                        state = await asyncio.to_thread(self.store.get_node, node.id) or state

                    urgent = prev_state.is_schedulable and pressure >= emergency
                    prewarm_needed = prev_state.is_schedulable and state.armed and pressure >= normal
                    if urgent or pressure >= normal:
                        urgent_targets.add(node.id)
                        prewarm_keep_targets.add(node.id)

                    if state.power_state == "TERMINATED" and (urgent or prewarm_needed):
                        started = await self.ensure_started(node, current, urgent=urgent)
                        if started:
                            await asyncio.to_thread(self.store.set_node_timers, node.id, current, armed=False)

        # 5) Drain-before-stop for idle nodes beyond effective warm floor.
        for idx, node in enumerate(self.config.nodes):
            if idx < effective_min_warm:
                continue
            state = node_states.get(node.id)
            if state is None or state.power_state != "RUNNING" or state.qualifying:
                continue
            if occupancy.get(node.id, 0) > 0:
                continue

            if not in_service:
                await self.stop_idle(node, current)
                continue

            if node.id in prewarm_keep_targets or node.id in urgent_targets:
                continue
            if not state.idle_since:
                continue
            idle_elapsed = current - state.idle_since
            if idle_elapsed < timedelta(minutes=self.config.scaling.idle_minutes):
                continue

            # Preserve headroom when active traffic exists on earlier nodes.
            free_without_node = snapshot.available_inbound_headroom - (
                state.verified_capacity if state.is_schedulable else 0
            )
            if total_live > 0 and free_without_node < self.config.scaling.reserved_inbound_slots:
                continue

            await self.stop_idle(node, current)

        final_snap = await asyncio.to_thread(
            self.store.fleet_snapshot,
            node_order,
            self.config.scaling.reserved_inbound_slots,
            current,
        )
        return {
            "in_service": in_service,
            "schedule": self.config.schedule.label,
            "min_warm_nodes": effective_min_warm,
            "total_capacity": final_snap.total_capacity,
            "ready_nodes": final_snap.ready_nodes,
            "active_inbound": final_snap.active_inbound,
            "active_outbound": final_snap.active_outbound,
            "provisional_inbound": final_snap.provisional_inbound,
            "provisional_outbound": final_snap.provisional_outbound,
            "available_inbound_headroom": final_snap.available_inbound_headroom,
            "available_outbound_slots": final_snap.available_outbound_slots,
            "nodes_waking": final_snap.nodes_waking,
        }
