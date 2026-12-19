import { useState } from "react";
import { RotateCcw, Trash2, X } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { CallRecord, OverviewResponse } from "../types";

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

export function TrafficView({ overview, onRefresh, notify }: Props) {
  const [selectedCall, setSelectedCall] = useState<CallRecord | null>(null);
  const [busyId, setBusyId] = useState<string>("");

  const releaseLease = async (leaseId: string) => {
    if (!window.confirm(`Force-release lease "${leaseId}"? Only do this for orphaned leases.`)) return;
    setBusyId(leaseId);
    try {
      await api.releaseLease(leaseId);
      notify("ok", `Lease ${leaseId} released.`);
      await onRefresh();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusyId("");
    }
  };

  const retryOutbox = async (deliveryId: string) => {
    setBusyId(deliveryId);
    try {
      await api.retryOutbox(deliveryId);
      notify("ok", `Outbox delivery ${deliveryId} queued for retry.`);
      await onRefresh();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusyId("");
    }
  };

  return (
    <div className="space-y-6">
      <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-sm font-semibold text-white">Active &amp; Recent Calls ({overview.calls.length})</h2>
          <span className="text-[11px] text-slate-400">Click any row to inspect turns, latency &amp; usage</span>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-800 text-[11px] uppercase tracking-wider text-slate-400">
              <tr>
                <th className="py-2 pr-3">Call ID</th>
                <th className="py-2 pr-3">App</th>
                <th className="py-2 pr-3">Dir</th>
                <th className="py-2 pr-3">From / To</th>
                <th className="py-2 pr-3">Status</th>
                <th className="py-2 pr-3">Outcome</th>
                <th className="py-2 pr-3 text-right">Dur</th>
                <th className="py-2 pr-3 text-right">Latency</th>
                <th className="py-2 text-right">Cost</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/70">
              {overview.calls.length === 0 ? (
                <tr>
                  <td colSpan={9} className="py-6 text-center text-slate-500">
                    No calls recorded yet.
                  </td>
                </tr>
              ) : (
                overview.calls.map((c) => (
                  <tr
                    key={c.call_id}
                    onClick={() => setSelectedCall(c)}
                    className="cursor-pointer transition hover:bg-slate-800/50"
                  >
                    <td className="py-2 pr-3 font-mono text-slate-200">{c.call_id}</td>
                    <td className="py-2 pr-3 text-slate-300">{c.app_id}</td>
                    <td className="py-2 pr-3 text-slate-400">{c.direction}</td>
                    <td className="py-2 pr-3 font-mono text-[11px] text-slate-300">
                      {c.from_number} &rarr; {c.to_number}
                    </td>
                    <td className="py-2 pr-3">
                      <span
                        className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                          c.status === "completed"
                            ? "bg-emerald-500/15 text-emerald-300"
                            : c.status === "failed" || c.status === "rejected"
                            ? "bg-rose-500/15 text-rose-300"
                            : "bg-sky-500/15 text-sky-300"
                        }`}
                      >
                        {c.status}
                      </span>
                    </td>
                    <td className="py-2 pr-3 text-slate-300">{c.outcome || "—"}</td>
                    <td className="py-2 pr-3 text-right tabular-nums text-slate-300">{c.duration_seconds}s</td>
                    <td className="py-2 pr-3 text-right tabular-nums text-slate-300">
                      {c.avg_latency_ms != null ? `${Math.round(c.avg_latency_ms)}ms` : "—"}
                    </td>
                    <td className="py-2 text-right tabular-nums text-emerald-300">
                      {c.usage ? `₹${c.usage.estimated_cost_inr.toFixed(2)}` : "—"}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </section>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="mb-3 text-sm font-semibold text-white">Active Leases ({overview.leases.length})</h2>
          {overview.leases.length === 0 ? (
            <div className="py-4 text-xs text-slate-500">Zero active leases.</div>
          ) : (
            <div className="space-y-2">
              {overview.leases.map((l) => (
                <div key={l.lease_id} className="flex items-center justify-between gap-2 rounded-xl border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs">
                  <div>
                    <div className="font-mono text-slate-200">{l.lease_id} &middot; {l.workload}</div>
                    <div className="text-[11px] text-slate-400">
                      {l.node_id} &middot; {l.direction} &middot; {l.state} &middot; ext: {l.external_id}
                    </div>
                  </div>
                  <button
                    disabled={busyId === l.lease_id}
                    onClick={() => void releaseLease(l.lease_id)}
                    className="inline-flex items-center gap-1 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2 py-1 text-[11px] text-rose-200 hover:bg-rose-500/20 disabled:opacity-40"
                  >
                    <Trash2 className="h-3 w-3" />
                    Release
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="mb-3 text-sm font-semibold text-white">Webhook Outbox Attention ({overview.outbox.length})</h2>
          {overview.outbox.length === 0 ? (
            <div className="py-4 text-xs text-slate-500">All webhooks delivered cleanly.</div>
          ) : (
            <div className="space-y-2">
              {overview.outbox.map((ev) => (
                <div key={ev.id} className="flex items-center justify-between gap-2 rounded-xl border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs">
                  <div className="min-w-0">
                    <div className="truncate font-mono text-slate-200">
                      {ev.event_type} · {ev.call_id} ({ev.status})
                    </div>
                    <div className="truncate text-[11px] text-slate-400">
                      attempts {ev.attempts}/{ev.max_attempts} · HTTP {ev.last_http_status ?? "—"} {ev.last_error}
                    </div>
                  </div>
                  <button
                    disabled={busyId === ev.id}
                    onClick={() => void retryOutbox(ev.id)}
                    className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-sky-500/30 bg-sky-500/10 px-2 py-1 text-[11px] text-sky-200 hover:bg-sky-500/20 disabled:opacity-40"
                  >
                    <RotateCcw className="h-3 w-3" />
                    Retry
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="mb-3 text-sm font-semibold text-white">Registered Apps ({overview.apps.length})</h2>
          <div className="space-y-2">
            {overview.apps.map((a) => (
              <div key={a.app_id} className="flex items-center justify-between rounded-xl border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs">
                <div>
                  <div className="font-medium text-white">
                    {a.name} <span className="font-mono text-[11px] text-slate-400">({a.app_id})</span>
                  </div>
                  <div className="text-[11px] text-slate-400">
                    key: {a.api_key_prefix}*** &middot; {a.rate_limit_cps} CPS / {a.max_concurrent_calls} conc &middot; TRAI: {a.trai_enforce ? "on" : "off"}
                  </div>
                </div>
                <span className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${a.active ? "bg-emerald-500/15 text-emerald-300" : "bg-slate-800 text-slate-400"}`}>
                  {a.active ? "active" : "inactive"}
                </span>
              </div>
            ))}
          </div>
        </section>

        <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="mb-3 text-sm font-semibold text-white">DID Numbers — IST Daily Limits ({overview.numbers.length})</h2>
          <div className="space-y-3">
            {overview.numbers.map((n) => {
              const pct = n.daily_limit > 0 ? Math.min(100, (n.calls_today / n.daily_limit) * 100) : 0;
              return (
                <div key={n.e164} className="space-y-1 rounded-xl border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-mono text-white">
                      {n.e164} <span className="text-slate-400">· {n.app_id} ({n.direction})</span>
                    </span>
                    <span className="tabular-nums text-slate-300">
                      {n.calls_today} / {n.daily_limit}
                    </span>
                  </div>
                  <div className="h-1.5 overflow-hidden rounded-full bg-slate-800">
                    <div className={`h-full rounded-full ${pct >= 90 ? "bg-rose-500" : pct >= 70 ? "bg-amber-400" : "bg-emerald-500"}`} style={{ width: `${pct}%` }} />
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      </div>

      {selectedCall && (
        <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/70 backdrop-blur-xs">
          <div className="flex h-full w-full max-w-xl flex-col border-l border-slate-800 bg-slate-900 shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 px-5 py-4">
              <div>
                <h3 className="font-mono text-sm font-semibold text-white">{selectedCall.call_id}</h3>
                <p className="text-[11px] text-slate-400">
                  {selectedCall.app_id} &middot; {selectedCall.direction} &middot; {selectedCall.language} &middot; {selectedCall.duration_seconds}s
                </p>
              </div>
              <button onClick={() => setSelectedCall(null)} className="rounded-lg p-1 text-slate-400 hover:bg-slate-800 hover:text-white">
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
              {selectedCall.usage && (
                <div className="grid grid-cols-2 gap-2 rounded-xl border border-slate-800 bg-slate-950/70 p-3 font-mono text-[11px]">
                  <div>Model: <span className="text-white">{selectedCall.usage.model}</span></div>
                  <div>Cost: <span className="text-emerald-300">₹{selectedCall.usage.estimated_cost_inr.toFixed(4)}</span></div>
                  <div>STT: <span className="text-white">{selectedCall.usage.stt_audio_seconds}s</span></div>
                  <div>TTS: <span className="text-white">{selectedCall.usage.tts_characters} chars</span></div>
                  <div>LLM In/Cached: <span className="text-white">{selectedCall.usage.llm_input_tokens} / {selectedCall.usage.llm_cached_tokens}</span></div>
                  <div>LLM Out: <span className="text-white">{selectedCall.usage.llm_output_tokens}</span></div>
                </div>
              )}

              <div>
                <h4 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-slate-400">Extracted Data</h4>
                <pre className="overflow-auto rounded-xl border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-300">
                  {JSON.stringify(selectedCall.extracted_data || {}, null, 2)}
                </pre>
              </div>

              <div>
                <h4 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-slate-400">Transcript Turns ({selectedCall.turns.length})</h4>
                <div className="space-y-2">
                  {selectedCall.turns.length === 0 ? (
                    <div className="text-slate-500">No turns captured.</div>
                  ) : (
                    selectedCall.turns.map((t, i) => (
                      <div key={i} className="rounded-xl border border-slate-800 bg-slate-950/70 px-3 py-2">
                        <div className="mb-0.5 flex items-center justify-between text-[10px] text-slate-400">
                          <span className="font-semibold text-slate-200">{t.label || t.speaker || "speaker"}</span>
                          <span className="font-mono">
                            {t.ttft_ms ? `${Math.round(t.ttft_ms)}ms` : ""}
                            {t.interrupted ? " · interrupted" : ""}
                          </span>
                        </div>
                        <p className="text-slate-200">{t.text || ""}</p>
                      </div>
                    ))
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
