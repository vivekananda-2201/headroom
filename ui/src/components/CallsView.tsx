import { useCallback, useEffect, useState } from "react";
import { Download, PhoneOff, PhoneForwarded, RotateCcw, Search, Skull, Trash2, Volume2, X } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { CallRecord, OverviewResponse } from "../types";
import { ConfirmModal } from "./ConfirmModal";

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

const LIVE_STATES = new Set(["queued", "dialing", "ringing", "live"]);

export function CallsView({ overview, onRefresh, notify }: Props) {
  const [items, setItems] = useState<CallRecord[]>(overview.calls);
  const [total, setTotal] = useState<number>(overview.calls.length);
  const [offset, setOffset] = useState(0);
  const [appFilter, setAppFilter] = useState("");
  const [dirFilter, setDirFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [search, setSearch] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [selected, setSelected] = useState<CallRecord | null>(null);
  const [audioUrl, setAudioUrl] = useState<string>("");
  const [audioError, setAudioError] = useState<string>("");
  const [transferDest, setTransferDest] = useState("");
  const [busy, setBusy] = useState("");
  const [confirmState, setConfirmState] = useState<null | {
    title: string;
    description: string;
    requireText?: string;
    action: () => Promise<void>;
  }>(null);

  const loadCalls = useCallback(async (nextOffset = offset) => {
    try {
      const res = await api.queryCalls({
        limit: 30,
        offset: nextOffset,
        app_id: appFilter || undefined,
        direction: dirFilter || undefined,
        status: statusFilter || undefined,
        date_from: dateFrom || undefined,
        date_to: dateTo || undefined,
        search: search.trim() || undefined,
      });
      setItems(res.items);
      setTotal(res.total);
      setOffset(res.offset);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  }, [offset, appFilter, dirFilter, statusFilter, dateFrom, dateTo, search, notify]);

  useEffect(() => {
    void loadCalls(0);
  }, [appFilter, dirFilter, statusFilter, dateFrom, dateTo]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    setAudioUrl("");
    setAudioError("");
    if (!selected?.has_recording) return;
    let cancelled = false;
    api.recordingUrl(selected.call_id)
      .then((res) => {
        if (!cancelled) setAudioUrl(res.url);
      })
      .catch((err) => {
        if (!cancelled) setAudioError(err instanceof Error ? err.message : "Could not load recording URL");
      });
    return () => {
      cancelled = true;
    };
  }, [selected]);

  const exportCsv = async () => {
    try {
      const blob = await api.downloadCallsCsv({
        app_id: appFilter || undefined,
        direction: dirFilter || undefined,
        status: statusFilter || undefined,
        date_from: dateFrom || undefined,
        date_to: dateTo || undefined,
        search: search.trim() || undefined,
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "headroom-calls.csv";
      a.click();
      URL.revokeObjectURL(url);
      notify("ok", "Exported calls CSV.");
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const runHangup = async (callId: string) => {
    setBusy(`hangup:${callId}`);
    try {
      await api.hangupCall(callId);
      notify("ok", `Clean hangup requested for ${callId} (LiveKit room deleted; worker finalizes call).`);
      await onRefresh();
      await loadCalls(offset);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy("");
    }
  };

  const runForceFail = async (callId: string) => {
    setBusy(`ff:${callId}`);
    try {
      await api.forceFailCall(callId, "force_failed_from_control_center");
      notify("warn", `Force-failed ${callId} and released lease/slot.`);
      setSelected(null);
      await onRefresh();
      await loadCalls(offset);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy("");
    }
  };

  const runTransfer = async (callId: string) => {
    if (!transferDest.trim()) return;
    setBusy(`tr:${callId}`);
    try {
      await api.transferCall(callId, transferDest.trim());
      notify("ok", `Transferred ${callId} to ${transferDest.trim()}.`);
      setTransferDest("");
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy("");
    }
  };

  return (
    <div className="space-y-6">
      <section className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-white">Calls &amp; Media ({total})</h2>
            <p className="text-[11px] text-slate-400">Filter, stream .ogg recordings (signed 10m Range URL), hang up cleanly, or force-fail wedged calls.</p>
          </div>
          <button
            onClick={() => void exportCsv()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
          >
            <Download className="h-3.5 w-3.5" />
            Export CSV
          </button>
        </div>

        <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-6">
          <div className="relative lg:col-span-2">
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && void loadCalls(0)}
              placeholder="Search call ID, phone, outcome..."
              className="w-full rounded-lg border border-slate-700 bg-slate-950 py-1.5 pl-8 pr-3 text-xs text-white"
            />
          </div>
          <select value={appFilter} onChange={(e) => setAppFilter(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white">
            <option value="">All apps</option>
            {overview.apps.map((a) => (
              <option key={a.app_id} value={a.app_id}>{a.app_id}</option>
            ))}
          </select>
          <select value={dirFilter} onChange={(e) => setDirFilter(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white">
            <option value="">All dirs</option>
            <option value="inbound">inbound</option>
            <option value="outbound">outbound</option>
          </select>
          <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white">
            <option value="">All statuses</option>
            {["queued", "dialing", "ringing", "live", "completed", "transferred", "no_answer", "busy", "failed", "rejected"].map((s) => (
              <option key={s} value={s}>{s}</option>
            ))}
          </select>
          <button
            onClick={() => void loadCalls(0)}
            className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500"
          >
            Apply
          </button>
          <input type="date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white" />
          <input type="date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white" />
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
              {items.length === 0 ? (
                <tr><td colSpan={9} className="py-8 text-center text-slate-500">No calls match these filters.</td></tr>
              ) : (
                items.map((c) => (
                  <tr key={c.call_id} onClick={() => setSelected(c)} className="cursor-pointer transition hover:bg-slate-800/50">
                    <td className="py-2 pr-3 font-mono text-slate-200">{c.call_id}</td>
                    <td className="py-2 pr-3 text-slate-300">{c.app_id}</td>
                    <td className="py-2 pr-3 text-slate-400">{c.direction}</td>
                    <td className="py-2 pr-3 font-mono text-[11px] text-slate-300">{c.from_number} &rarr; {c.to_number}</td>
                    <td className="py-2 pr-3">
                      <span className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                        c.status === "completed" ? "bg-emerald-500/15 text-emerald-300"
                          : c.status === "failed" || c.status === "rejected" ? "bg-rose-500/15 text-rose-300"
                          : "bg-sky-500/15 text-sky-300"
                      }`}>{c.status}</span>
                    </td>
                    <td className="py-2 pr-3 text-slate-300">{c.outcome || "—"}</td>
                    <td className="py-2 pr-3 text-right tabular-nums text-slate-300">{c.duration_seconds}s</td>
                    <td className="py-2 pr-3 text-right tabular-nums text-slate-300">{c.avg_latency_ms != null ? `${Math.round(c.avg_latency_ms)}ms` : "—"}</td>
                    <td className="py-2 text-right tabular-nums text-emerald-300">{c.usage ? `₹${c.usage.estimated_cost_inr.toFixed(2)}` : "—"}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="flex items-center justify-between text-xs text-slate-400">
          <span>Showing {items.length === 0 ? 0 : offset + 1}–{offset + items.length} of {total}</span>
          <div className="flex gap-2">
            <button disabled={offset === 0} onClick={() => void loadCalls(Math.max(0, offset - 30))} className="rounded-lg border border-slate-700 px-2.5 py-1 disabled:opacity-40">Prev</button>
            <button disabled={offset + 30 >= total} onClick={() => void loadCalls(offset + 30)} className="rounded-lg border border-slate-700 px-2.5 py-1 disabled:opacity-40">Next</button>
          </div>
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
                    <div className="text-[11px] text-slate-400">{l.node_id} &middot; {l.direction} &middot; {l.state} &middot; ext: {l.external_id}</div>
                  </div>
                  <button
                    disabled={busy === l.lease_id}
                    onClick={() => setConfirmState({
                      title: `Release lease ${l.lease_id}?`,
                      description: "Only force-release orphaned leases whose worker has exited.",
                      action: async () => {
                        setBusy(l.lease_id);
                        try {
                          await api.releaseLease(l.lease_id);
                          notify("ok", `Lease ${l.lease_id} released.`);
                          await onRefresh();
                        } finally {
                          setBusy("");
                        }
                      },
                    })}
                    className="inline-flex items-center gap-1 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2 py-1 text-[11px] text-rose-200 hover:bg-rose-500/20 disabled:opacity-40"
                  >
                    <Trash2 className="h-3 w-3" /> Release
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
                    <div className="truncate font-mono text-slate-200">{ev.event_type} &middot; {ev.call_id} ({ev.status})</div>
                    <div className="truncate text-[11px] text-slate-400">attempts {ev.attempts}/{ev.max_attempts} &middot; HTTP {ev.last_http_status ?? "—"} {ev.last_error}</div>
                  </div>
                  <button
                    disabled={busy === ev.id}
                    onClick={() => void (async () => {
                      setBusy(ev.id);
                      try {
                        await api.retryOutbox(ev.id);
                        notify("ok", `Outbox delivery ${ev.id} queued for retry.`);
                        await onRefresh();
                      } catch (err) {
                        notify("err", err instanceof ApiError ? err.message : String(err));
                      } finally {
                        setBusy("");
                      }
                    })()}
                    className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-sky-500/30 bg-sky-500/10 px-2 py-1 text-[11px] text-sky-200 hover:bg-sky-500/20 disabled:opacity-40"
                  >
                    <RotateCcw className="h-3 w-3" /> Retry
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>

      {selected && (
        <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/75 backdrop-blur-sm" onClick={() => setSelected(null)}>
          <div className="h-full w-full max-w-xl overflow-y-auto border-l border-slate-800 bg-slate-900 p-6 shadow-2xl" onClick={(e) => e.stopPropagation()}>
            <div className="mb-4 flex items-start justify-between gap-3">
              <div>
                <h3 className="font-mono text-sm font-semibold text-white">{selected.call_id}</h3>
                <p className="text-[11px] text-slate-400">{selected.app_id} &middot; {selected.tenant_id} &middot; {selected.direction} &middot; {selected.status}</p>
              </div>
              <button onClick={() => setSelected(null)} className="rounded-lg p-1 text-slate-400 hover:bg-slate-800 hover:text-white"><X className="h-4 w-4" /></button>
            </div>

            <div className="mb-4 grid grid-cols-2 gap-2 rounded-xl border border-slate-800 bg-slate-950/70 p-3 text-xs">
              <div><span className="text-slate-500">From:</span> <span className="font-mono text-slate-200">{selected.from_number}</span></div>
              <div><span className="text-slate-500">To:</span> <span className="font-mono text-slate-200">{selected.to_number}</span></div>
              <div><span className="text-slate-500">Duration:</span> {selected.duration_seconds}s</div>
              <div><span className="text-slate-500">Latency:</span> {selected.avg_latency_ms != null ? `${Math.round(selected.avg_latency_ms)}ms` : "—"}</div>
              <div><span className="text-slate-500">Node:</span> {selected.node_id || "—"}</div>
              <div><span className="text-slate-500">Slot:</span> {selected.routing_slot || "—"}</div>
              <div className="col-span-2"><span className="text-slate-500">Outcome:</span> {selected.outcome || "—"} {selected.failure_reason && <span className="text-rose-300">({selected.failure_reason})</span>}</div>
            </div>

            {selected.has_recording && (
              <div className="mb-4 rounded-xl border border-slate-800 bg-slate-950/70 p-3">
                <div className="mb-2 flex items-center gap-1.5 text-[11px] font-medium text-slate-300">
                  <Volume2 className="h-3.5 w-3.5 text-emerald-400" /> Recording (.ogg, Range seeking)
                </div>
                {audioUrl ? (
                  <audio controls preload="metadata" src={audioUrl} className="w-full" />
                ) : audioError ? (
                  <div className="text-xs text-rose-300">{audioError}</div>
                ) : (
                  <div className="text-xs text-slate-500">Signing playback URL...</div>
                )}
              </div>
            )}

            {LIVE_STATES.has(selected.status) && (
              <div className="mb-4 space-y-2 rounded-xl border border-amber-500/30 bg-amber-500/5 p-3">
                <div className="text-[11px] font-semibold uppercase tracking-wider text-amber-200">Live Call Controls</div>
                <div className="flex flex-wrap gap-2">
                  <button
                    disabled={busy !== ""}
                    onClick={() => void runHangup(selected.call_id)}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-100 hover:bg-amber-500/25 disabled:opacity-40"
                  >
                    <PhoneOff className="h-3.5 w-3.5" /> Clean Hangup
                  </button>
                  <button
                    disabled={busy !== ""}
                    onClick={() => setConfirmState({
                      title: `Force-Fail ${selected.call_id}?`,
                      description: "Emergency path ONLY for dead/wedged workers.\nMarks call failed immediately, releases lease/slot, and enqueues call.completed with ₹0 billing.",
                      requireText: "FORCE-FAIL",
                      action: () => runForceFail(selected.call_id),
                    })}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs font-medium text-rose-100 hover:bg-rose-500/25 disabled:opacity-40"
                  >
                    <Skull className="h-3.5 w-3.5" /> Force-Fail
                  </button>
                </div>
                <div className="flex gap-2 pt-1">
                  <input
                    value={transferDest}
                    onChange={(e) => setTransferDest(e.target.value)}
                    placeholder="+9198XXXXXXXX"
                    className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-white"
                  />
                  <button
                    disabled={!transferDest.trim() || busy !== ""}
                    onClick={() => void runTransfer(selected.call_id)}
                    className="inline-flex items-center gap-1 rounded-lg border border-sky-500/40 bg-sky-500/15 px-3 py-1 text-xs text-sky-200 disabled:opacity-40"
                  >
                    <PhoneForwarded className="h-3.5 w-3.5" /> Transfer
                  </button>
                </div>
              </div>
            )}

            <div className="space-y-2">
              <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Transcript ({selected.turns.length} turns)</div>
              {selected.turns.length === 0 ? (
                <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs text-slate-500">No turns captured.</div>
              ) : (
                selected.turns.map((t, idx) => (
                  <div key={idx} className={`rounded-xl border px-3 py-2 text-xs ${t.speaker === "agent" ? "border-emerald-500/20 bg-emerald-500/5" : "border-slate-800 bg-slate-950/60"}`}>
                    <div className="mb-0.5 flex items-center justify-between text-[10px] text-slate-400">
                      <span className="font-semibold text-slate-200">{t.label || t.speaker}</span>
                      <span>{t.language} {t.ttft_ms ? `· ${Math.round(t.ttft_ms)}ms` : ""} {t.interrupted ? "· interrupted" : ""}</span>
                    </div>
                    <div className="text-slate-200">{t.text}</div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {confirmState && (
        <ConfirmModal
          title={confirmState.title}
          description={confirmState.description}
          requireText={confirmState.requireText}
          danger
          onCancel={() => setConfirmState(null)}
          onConfirm={() => {
            const fn = confirmState.action;
            setConfirmState(null);
            void fn();
          }}
        />
      )}
    </div>
  );
}
