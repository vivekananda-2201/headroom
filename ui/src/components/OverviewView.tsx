import { useState } from "react";
import { AlertTriangle, Cpu, Gauge, HardDrive, MemoryStick, Play, Power, RefreshCw, ShieldAlert, Square, Wrench } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { FleetNode, OverviewResponse } from "../types";

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

function MeterBar({ label, icon, valuePct, detail }: { label: string; icon: React.ReactNode; valuePct: number | null; detail: string }) {
  const pct = valuePct === null ? 0 : Math.max(0, Math.min(100, valuePct));
  const color = pct >= 85 ? "bg-rose-500" : pct >= 70 ? "bg-amber-400" : "bg-emerald-500";
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-[11px] text-slate-400">
        <span className="inline-flex items-center gap-1">{icon}{label}</span>
        <span className="tabular-nums text-slate-200">{detail}</span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-slate-800">
        <div className={`h-full rounded-full transition-all ${valuePct === null ? "bg-slate-700" : color}`} style={{ width: `${valuePct === null ? 0 : pct}%` }} />
      </div>
    </div>
  );
}

export function OverviewView({ overview, onRefresh, notify }: Props) {
  const [busyKey, setBusyKey] = useState<string>("");
  const { fleet, pacer, policy_state: ps, usage_summary_today: usage, nodes, routing_slots: slots } = overview;

  const costInr = Number(usage.totals?.estimated_cost_inr ?? 0);
  const eventsToday = Number(usage.totals?.events ?? 0);
  const activeTotal = fleet.active_inbound + fleet.active_outbound + fleet.provisional_inbound + fleet.provisional_outbound;
  const occupiedSlots = slots.filter((s) => s.state !== "free").length;

  const runAction = async (key: string, fn: () => Promise<void>) => {
    setBusyKey(key);
    try {
      await fn();
      await onRefresh();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusyKey("");
    }
  };

  const handleStop = (node: FleetNode, idx: number) => {
    const willReboot = ps.manage_power && idx < ps.effective_min_warm_nodes;
    const warning = willReboot
      ? `\n\nWARNING: manage_power is ON and effective_min_warm_nodes=${ps.effective_min_warm_nodes}. The next controller tick will re-boot ${node.id} unless you switch to Force Full Shutdown or disable manage_power.`
      : "";
    if (!window.confirm(`Stop VM "${node.id}"?${warning}`)) return;

    void runAction(`stop:${node.id}`, async () => {
      try {
        const res = await api.stopNode(node.id, false);
        notify(res.warning ? "warn" : "ok", res.warning ? `${node.id}: ${res.status}. ${res.warning}` : `${node.id}: ${res.status}`);
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          const drainConfirm = window.confirm(`${err.message}\n\nDrain ${node.id} now so live calls finish before shutdown?`);
          if (drainConfirm) {
            const dr = await api.stopNode(node.id, true);
            notify(dr.warning ? "warn" : "ok", dr.warning ? `${node.id} draining. ${dr.warning}` : `${node.id} draining before stop.`);
          }
          return;
        }
        throw err;
      }
    });
  };

  const fmtNext = ps.next_transition_at_ist
    ? new Date(ps.next_transition_at_ist).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", weekday: "short", hour: "2-digit", minute: "2-digit" }) + " IST"
    : "—";

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Schedule Mode</div>
          <div className="mt-1 text-lg font-semibold text-white">{ps.current_mode.replace("_", " ")}</div>
          <div className="mt-1 text-[11px] text-slate-400">Next: {fmtNext}</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Ready VMs</div>
          <div className="mt-1 tabular-nums text-lg font-semibold text-emerald-300">
            {fleet.ready_nodes} <span className="text-sm font-normal text-slate-500">/ {nodes.length}</span>
          </div>
          <div className="mt-1 text-[11px] text-slate-400">Warm floor: {ps.effective_min_warm_nodes} &middot; Power: {ps.manage_power ? "Auto" : "Manual"}</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Fleet Capacity</div>
          <div className="mt-1 tabular-nums text-lg font-semibold text-white">
            {activeTotal} <span className="text-sm font-normal text-slate-500">/ {fleet.total_capacity}</span>
          </div>
          <div className="mt-1 text-[11px] text-slate-400">
            In: {fleet.active_inbound + fleet.provisional_inbound} &middot; Out: {fleet.active_outbound + fleet.provisional_outbound} &middot; Rsv: {ps.reserved_inbound_slots}
          </div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="flex items-center justify-between text-[11px] uppercase tracking-wider text-slate-400">
            <span>Vobiz Pacer</span>
            <Gauge className="h-3.5 w-3.5 text-sky-400" />
          </div>
          <div className="mt-1 tabular-nums text-lg font-semibold text-sky-300">
            {pacer.effective_inflight} <span className="text-sm font-normal text-slate-500">/ {pacer.max_concurrent}</span>
          </div>
          <div className="mt-1 text-[11px] text-slate-400">{pacer.max_cps} CPS cap &middot; {pacer.recent_1s_starts} last 1s</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Today&apos;s Cost ({overview.ist_date})</div>
          <div className="mt-1 tabular-nums text-lg font-semibold text-white">₹{costInr.toFixed(2)}</div>
          <div className="mt-1 text-[11px] text-slate-400">{eventsToday} events &middot; Out: {ps.outbound_allowed ? <span className="text-emerald-400">open</span> : <span className="text-amber-300">{ps.outbound_block_reason || "closed"}</span>}</div>
        </div>
      </div>

      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-white">Voice VMs</h2>
          <button
            disabled={busyKey === "sync-trunks"}
            onClick={() =>
              void runAction("sync-trunks", async () => {
                await api.syncTrunks();
                notify("ok", "Synced LiveKit SIP trunks across active nodes.");
              })
            }
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${busyKey === "sync-trunks" ? "animate-spin" : ""}`} />
            Sync Trunks
          </button>
        </div>

        <div className="grid gap-4 lg:grid-cols-2">
          {nodes.map((node, idx) => {
            const tel = node.telemetry;
            const ramPct = tel && tel.ram_total_mb && tel.ram_used_mb !== null ? (tel.ram_used_mb / tel.ram_total_mb) * 100 : null;
            const isRunning = node.power_state === "RUNNING";
            const willReboot = ps.manage_power && idx < ps.effective_min_warm_nodes;

            return (
              <div key={node.id} className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
                <div className="flex items-start justify-between gap-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-base font-semibold text-white">{node.id}</span>
                      <span
                        className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase ${
                          isRunning
                            ? node.schedulable
                              ? "border-emerald-500/30 bg-emerald-500/15 text-emerald-300"
                              : "border-amber-500/30 bg-amber-500/15 text-amber-300"
                            : "border-slate-700 bg-slate-800 text-slate-400"
                        }`}
                      >
                        {node.power_state}
                      </span>
                      {node.admin_draining && (
                        <span className="rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-200">
                          ADMIN DRAIN
                        </span>
                      )}
                      {node.qualifying && (
                        <span className="rounded-full border border-sky-500/40 bg-sky-500/15 px-2 py-0.5 text-[10px] font-semibold text-sky-200">
                          QUALIFYING
                        </span>
                      )}
                    </div>
                    <p className="mt-1 font-mono text-[11px] text-slate-400">
                      {node.instance || node.provider_type} {node.zone && `· ${node.zone}`} {node.machine_type && `· ${node.machine_type}`}
                    </p>
                  </div>
                  <div className="text-right">
                    <div className="tabular-nums text-lg font-semibold text-white">
                      {node.occupied_slots} / {node.verified_capacity}
                    </div>
                    <div className="text-[11px] text-slate-400">{node.free_slots} free</div>
                  </div>
                </div>

                <div className="mt-4 grid gap-3 sm:grid-cols-2">
                  <MeterBar
                    label="CPU"
                    icon={<Cpu className="h-3 w-3" />}
                    valuePct={tel?.cpu_percent ?? null}
                    detail={tel?.cpu_percent != null ? `${tel.cpu_percent.toFixed(1)}% · load ${tel.load_1m ?? "—"}` : "offline"}
                  />
                  <MeterBar
                    label="RAM"
                    icon={<MemoryStick className="h-3 w-3" />}
                    valuePct={ramPct}
                    detail={tel?.ram_used_mb != null && tel?.ram_total_mb != null ? `${tel.ram_used_mb} / ${tel.ram_total_mb} MB` : "offline"}
                  />
                </div>

                <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[11px] text-slate-400">
                  <span className="inline-flex items-center gap-1">
                    <HardDrive className="h-3 w-3" />
                    Disk free: <strong className="text-slate-200">{tel?.disk_free_gb != null ? `${tel.disk_free_gb} GB` : "—"}</strong>
                  </span>
                  <span>v{tel?.version || node.release || "—"}</span>
                  <span>boot: {node.boot_id ? node.boot_id.slice(0, 8) : "—"}</span>
                  {node.cooldown_remaining_seconds > 0 && (
                    <span className="text-amber-300">cooldown: {node.cooldown_remaining_seconds}s</span>
                  )}
                </div>

                {willReboot && isRunning && (
                  <div className="mt-3 flex items-center gap-1.5 rounded-lg border border-amber-500/20 bg-amber-500/5 px-2.5 py-1.5 text-[11px] text-amber-200/90">
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                    Pinned by warm floor ({ps.effective_min_warm_nodes}); auto-power restarts it if stopped directly.
                  </div>
                )}

                <div className="mt-4 flex flex-wrap gap-2">
                  <button
                    disabled={isRunning || busyKey !== ""}
                    onClick={() =>
                      void runAction(`start:${node.id}`, async () => {
                        await api.startNode(node.id);
                        notify("ok", `Boot requested for ${node.id}.`);
                      })
                    }
                    className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1.5 text-xs font-medium text-emerald-200 hover:bg-emerald-500/20 disabled:opacity-40"
                  >
                    <Play className="h-3.5 w-3.5" />
                    Start
                  </button>
                  <button
                    disabled={busyKey !== ""}
                    onClick={() => {
                      const nextDrain = !node.admin_draining;
                      void runAction(`drain:${node.id}`, async () => {
                        await api.drainNode(node.id, nextDrain);
                        notify("ok", `${node.id} admin drain ${nextDrain ? "enabled" : "cleared"}.`);
                      });
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-xs font-medium text-amber-200 hover:bg-amber-500/20 disabled:opacity-40"
                  >
                    <ShieldAlert className="h-3.5 w-3.5" />
                    {node.admin_draining ? "Undrain" : "Drain"}
                  </button>
                  <button
                    disabled={!isRunning || busyKey !== ""}
                    onClick={() => handleStop(node, idx)}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-xs font-medium text-rose-200 hover:bg-rose-500/20 disabled:opacity-40"
                  >
                    <Square className="h-3.5 w-3.5" />
                    Stop
                  </button>
                  <button
                    disabled={!isRunning || busyKey !== ""}
                    onClick={() => {
                      if (!window.confirm(`Run empirical re-qualification benchmark on ${node.id}?`)) return;
                      void runAction(`qual:${node.id}`, async () => {
                        await api.qualifyNode(node.id);
                        notify("ok", `Qualification started for ${node.id}.`);
                      });
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800/80 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-40"
                  >
                    <Wrench className="h-3.5 w-3.5" />
                    Re-Qualify
                  </button>
                  <button
                    disabled={busyKey !== ""}
                    onClick={() =>
                      void runAction(`cordon:${node.id}`, async () => {
                        const nextCordon = !(node.override?.cordoned ?? false);
                        await api.updateNodeOverrides(node.id, { cordoned: nextCordon });
                        notify("ok", `${node.id} ${nextCordon ? "cordoned" : "uncordoned"}.`);
                      })
                    }
                    className={`rounded-lg border px-2.5 py-1.5 text-xs font-medium ${
                      node.override?.cordoned
                        ? "border-amber-500/40 bg-amber-500/15 text-amber-200"
                        : "border-slate-700 bg-slate-950 text-slate-300 hover:bg-slate-800"
                    }`}
                  >
                    {node.override?.cordoned ? "Uncordon" : "Cordon"}
                  </button>
                  <span className="ml-auto inline-flex items-center gap-1 text-[11px] text-slate-500">
                    <Power className="h-3 w-3" />
                    {node.unified_node_port ? `:${node.unified_node_port}` : "legacy"}
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      </section>

      <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <h2 className="text-sm font-semibold text-white">Inbound Routing Slots ({slots.length})</h2>
            <p className="text-[11px] text-slate-400">770001–770030 pool &middot; {occupiedSlots} in use</p>
          </div>
          <div className="flex items-center gap-3 text-[11px] text-slate-400">
            <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-slate-700" />free</span>
            <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-amber-400" />reserved</span>
            <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-emerald-400" />claimed</span>
          </div>
        </div>
        <div className="grid grid-cols-5 gap-2 sm:grid-cols-6 md:grid-cols-10">
          {slots.map((slot) => {
            const cls =
              slot.state === "claimed"
                ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-200"
                : slot.state === "reserved"
                ? "border-amber-500/40 bg-amber-500/15 text-amber-200"
                : "border-slate-800 bg-slate-950/60 text-slate-500";
            return (
              <div
                key={slot.slot_number}
                title={`${slot.slot_number}: ${slot.state}${slot.call_id ? ` · ${slot.call_id}` : ""}${slot.node_id ? ` · ${slot.node_id}` : ""}`}
                className={`rounded-lg border px-2 py-1.5 text-center font-mono text-[11px] ${cls}`}
              >
                {slot.slot_number}
              </div>
            );
          })}
        </div>
      </section>
    </div>
  );
}
