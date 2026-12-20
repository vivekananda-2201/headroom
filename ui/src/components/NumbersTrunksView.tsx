import { useState } from "react";
import { Plus, RefreshCw, RotateCcw, ShieldBan, Trash2, X } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { NodeTrunksResponse, OverviewResponse, PlatformNumber } from "../types";

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

export function NumbersTrunksView({ overview, onRefresh, notify }: Props) {
  const [slotStart, setSlotStart] = useState(String(overview.routing_slot_range?.start ?? 770001));
  const [slotCount, setSlotCount] = useState(String(overview.routing_slot_range?.count ?? 30));
  const [trunkNode, setTrunkNode] = useState(overview.nodes[0]?.id ?? "");
  const [trunks, setTrunks] = useState<NodeTrunksResponse | null>(null);
  const [dncInput, setDncInput] = useState("");
  const [dncReason, setDncReason] = useState("");
  const [numModal, setNumModal] = useState<null | { mode: "create" | "edit"; e164: string; app_id: string; label: string; direction: "inbound" | "outbound" | "both"; daily_limit: string; context_webhook_url: string; vobiz_app_id: string; active: boolean }>(null);

  const openEditNum = (n: PlatformNumber) => {
    setNumModal({
      mode: "edit",
      e164: n.e164,
      app_id: n.app_id,
      label: n.label,
      direction: n.direction,
      daily_limit: String(n.daily_limit),
      context_webhook_url: n.context_webhook_url || "",
      vobiz_app_id: n.vobiz_app_id || "",
      active: n.active,
    });
  };

  const submitNum = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!numModal) return;
    const payload = {
      app_id: numModal.app_id,
      label: numModal.label,
      direction: numModal.direction,
      daily_limit: Number(numModal.daily_limit) || 250,
      context_webhook_url: numModal.context_webhook_url.trim(),
      vobiz_app_id: numModal.vobiz_app_id.trim(),
      active: numModal.active,
    };
    try {
      if (numModal.mode === "create") {
        await api.upsertNumber({ e164: numModal.e164.trim(), ...payload });
        notify("ok", `Added DID ${numModal.e164}.`);
      } else {
        await api.updateNumber(numModal.e164, payload);
        notify("ok", `Updated DID ${numModal.e164}.`);
      }
      setNumModal(null);
      await onRefresh();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const inspectTrunks = async () => {
    if (!trunkNode) return;
    try {
      const res = await api.nodeTrunks(trunkNode);
      setTrunks(res);
      notify("ok", `Loaded live LiveKit trunks from ${trunkNode}.`);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const resizeSlots = async () => {
    try {
      const res = await api.resizeSlots(Number(slotStart), Number(slotCount));
      notify("ok", `Slot pool resized (+${res.added.length} / -${res.removed.length}) and synced trunks.`);
      await onRefresh();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  return (
    <div className="space-y-6">
      <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-white">DID Numbers — IST Daily Limits ({overview.numbers.length})</h2>
            <p className="text-[11px] text-slate-400">Assign DIDs to apps, tune daily outbound caps, or reset today&apos;s counter without deleting history.</p>
          </div>
          <button
            onClick={() => setNumModal({
              mode: "create", e164: "", app_id: overview.apps[0]?.app_id || "", label: "",
              direction: "both", daily_limit: "250", context_webhook_url: "", vobiz_app_id: "", active: true,
            })}
            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
          >
            <Plus className="h-3.5 w-3.5" /> Add DID
          </button>
        </div>

        <div className="space-y-3">
          {overview.numbers.map((n) => {
            const pct = n.daily_limit > 0 ? Math.min(100, (n.calls_today / n.daily_limit) * 100) : 0;
            return (
              <div key={n.e164} className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <span className="font-mono font-semibold text-white">{n.e164}</span>
                    <span className="ml-2 text-slate-400">{n.label || n.app_id} &middot; {n.direction} &middot; {n.active ? "active" : "paused"}</span>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="tabular-nums text-slate-300">{n.calls_today} / {n.daily_limit} today</span>
                    <button onClick={() => openEditNum(n)} className="rounded-lg border border-slate-700 px-2 py-0.5 text-[11px] text-slate-200 hover:bg-slate-800">Edit</button>
                    <button
                      onClick={() => void api.resetNumberDaily(n.e164).then(() => { notify("ok", `Reset IST counter for ${n.e164}.`); void onRefresh(); }).catch((err) => notify("err", String(err)))}
                      className="inline-flex items-center gap-1 rounded-lg border border-sky-500/30 bg-sky-500/10 px-2 py-0.5 text-[11px] text-sky-200"
                    >
                      <RotateCcw className="h-3 w-3" /> Reset
                    </button>
                    <button
                      onClick={() => void api.deleteNumber(n.e164).then(() => { notify("ok", `Deleted ${n.e164}.`); void onRefresh(); }).catch((err) => notify("err", String(err)))}
                      className="rounded-lg border border-rose-500/30 bg-rose-500/10 p-1 text-rose-200"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                </div>
                <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-slate-800">
                  <div className="h-full rounded-full bg-emerald-500" style={{ width: `${pct}%` }} />
                </div>
              </div>
            );
          })}
        </div>
      </section>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-sm font-semibold text-white">LiveKit Trunk Inspector</h2>
          <div className="flex flex-wrap gap-2">
            <select value={trunkNode} onChange={(e) => setTrunkNode(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white">
              {overview.nodes.map((n) => <option key={n.id} value={n.id}>{n.id}</option>)}
            </select>
            <button onClick={() => void inspectTrunks()} className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-800">
              Inspect Live
            </button>
            <button onClick={() => void api.syncTrunks(trunkNode).then(() => { notify("ok", `Synced trunks on ${trunkNode}.`); return inspectTrunks(); }).catch((err) => notify("err", String(err)))} className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500">
              <RefreshCw className="h-3.5 w-3.5" /> Sync Trunks
            </button>
          </div>
          {trunks ? (
            <div className="space-y-3 text-xs">
              <div>
                <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">Outbound Trunks ({trunks.outbound.length})</div>
                {trunks.outbound.map((t) => (
                  <div key={t.id} className="mb-1.5 rounded-lg border border-slate-800 bg-slate-950/70 p-2 font-mono text-[11px]">
                    <div className="text-emerald-300">{t.name} ({t.id})</div>
                    <div className="text-slate-300">{t.address} &middot; user: {t.auth_username} &middot; pw: {t.has_password ? `set (${t.password_len})` : "none"}</div>
                    <div className="text-slate-500">{t.numbers.join(", ")}</div>
                  </div>
                ))}
              </div>
              <div>
                <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">Inbound Trunks ({trunks.inbound.length})</div>
                {trunks.inbound.map((t) => (
                  <div key={t.id} className="mb-1.5 rounded-lg border border-slate-800 bg-slate-950/70 p-2 font-mono text-[11px]">
                    <div className="text-sky-300">{t.name} ({t.id}) &middot; {t.numbers.length} nums</div>
                  </div>
                ))}
              </div>
              <div>
                <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">Dispatch Rules ({trunks.dispatch_rules.length})</div>
                {trunks.dispatch_rules.map((r) => (
                  <div key={r.id} className="mb-1.5 rounded-lg border border-slate-800 bg-slate-950/70 p-2 font-mono text-[11px] text-slate-300">
                    {r.name} ({r.id}) &rarr; {r.agents.join(", ")}
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <div className="text-xs text-slate-500">Click Inspect Live to read current LiveKit trunks (passwords redacted).</div>
          )}
        </section>

        <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-sm font-semibold text-white">Routing Slot Pool ({overview.routing_slots.length})</h2>
          <div className="flex flex-wrap items-end gap-2 text-xs text-slate-400">
            <label className="space-y-1">
              <span>Start</span>
              <input type="number" value={slotStart} onChange={(e) => setSlotStart(e.target.value)} className="w-28 rounded-lg border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-white" />
            </label>
            <label className="space-y-1">
              <span>Count</span>
              <input type="number" value={slotCount} onChange={(e) => setSlotCount(e.target.value)} className="w-20 rounded-lg border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-white" />
            </label>
            <button onClick={() => void resizeSlots()} className="rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-200">
              Resize &amp; Sync
            </button>
          </div>
          <div className="grid max-h-56 grid-cols-3 gap-1.5 overflow-y-auto sm:grid-cols-5">
            {overview.routing_slots.map((s) => (
              <button
                key={s.slot_number}
                title={s.state === "free" ? "Free" : `Click to force-release (${s.call_id || s.state})`}
                onClick={() => {
                  if (s.state === "free") return;
                  void api.releaseSlot(s.slot_number).then(() => { notify("ok", `Released slot ${s.slot_number}.`); void onRefresh(); }).catch((err) => notify("err", String(err)));
                }}
                className={`rounded-lg border px-2 py-1 font-mono text-[10px] ${
                  s.state === "free" ? "border-slate-800 bg-slate-950/60 text-slate-400"
                    : "border-amber-500/40 bg-amber-500/15 text-amber-200 hover:bg-amber-500/25"
                }`}
              >
                {s.slot_number}
              </button>
            ))}
          </div>
        </section>
      </div>

      <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex items-center gap-2">
          <ShieldBan className="h-4 w-4 text-rose-400" />
          <h2 className="text-sm font-semibold text-white">Global DNC / Blocklist ({overview.dnc_global.length})</h2>
        </div>
        <div className="flex flex-wrap gap-2">
          <input value={dncInput} onChange={(e) => setDncInput(e.target.value)} placeholder="+9198XXXXXXXX" className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-white" />
          <input value={dncReason} onChange={(e) => setDncReason(e.target.value)} placeholder="Reason (complaint / legal)" className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white" />
          <button
            onClick={() => void api.addDnc({ e164: dncInput.trim(), reason: dncReason.trim() }).then(() => { setDncInput(""); setDncReason(""); notify("ok", "Added to global DNC."); void onRefresh(); }).catch((err) => notify("err", err instanceof Error ? err.message : String(err)))}
            className="rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-rose-500"
          >
            Block Number
          </button>
        </div>
        <div className="space-y-1.5 text-xs">
          {overview.dnc_global.length === 0 ? (
            <div className="text-slate-500">No globally blocked numbers.</div>
          ) : (
            overview.dnc_global.map((d) => (
              <div key={d.e164} className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-1.5">
                <div><span className="font-mono text-rose-200">{d.e164}</span> <span className="text-slate-400">&middot; {d.reason || "blocked"} ({d.added_by})</span></div>
                <button onClick={() => void api.deleteDnc(d.e164).then(() => { notify("ok", `Removed ${d.e164}.`); void onRefresh(); })} className="text-slate-400 hover:text-rose-300"><Trash2 className="h-3.5 w-3.5" /></button>
              </div>
            ))
          )}
        </div>
      </section>

      {numModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <form onSubmit={(e) => void submitNum(e)} className="w-full max-w-md space-y-3 rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-white">{numModal.mode === "create" ? "Add DID Number" : `Edit ${numModal.e164}`}</h3>
              <button type="button" onClick={() => setNumModal(null)} className="text-slate-400 hover:text-white"><X className="h-4 w-4" /></button>
            </div>
            <div className="space-y-2 text-xs text-slate-400">
              {numModal.mode === "create" && (
                <label className="block space-y-1"><span>E.164</span><input required value={numModal.e164} onChange={(e) => setNumModal({ ...numModal, e164: e.target.value })} placeholder="+9180XXXXXXXX" className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" /></label>
              )}
              <label className="block space-y-1"><span>App</span>
                <select value={numModal.app_id} onChange={(e) => setNumModal({ ...numModal, app_id: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white">
                  {overview.apps.map((a) => <option key={a.app_id} value={a.app_id}>{a.app_id}</option>)}
                </select>
              </label>
              <label className="block space-y-1"><span>Label</span><input value={numModal.label} onChange={(e) => setNumModal({ ...numModal, label: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" /></label>
              <div className="grid grid-cols-2 gap-2">
                <label className="space-y-1"><span>Direction</span>
                  <select value={numModal.direction} onChange={(e) => setNumModal({ ...numModal, direction: e.target.value as "inbound" | "outbound" | "both" })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white">
                    <option value="both">both</option><option value="inbound">inbound</option><option value="outbound">outbound</option>
                  </select>
                </label>
                <label className="space-y-1"><span>Daily limit (IST)</span><input type="number" min="1" value={numModal.daily_limit} onChange={(e) => setNumModal({ ...numModal, daily_limit: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" /></label>
              </div>
              <label className="block space-y-1"><span>Inbound Context Webhook URL</span><input value={numModal.context_webhook_url} onChange={(e) => setNumModal({ ...numModal, context_webhook_url: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" /></label>
              <label className="block space-y-1"><span>Vobiz App ID</span><input value={numModal.vobiz_app_id} onChange={(e) => setNumModal({ ...numModal, vobiz_app_id: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" /></label>
              <label className="flex items-center gap-2 text-slate-200"><input type="checkbox" checked={numModal.active} onChange={(e) => setNumModal({ ...numModal, active: e.target.checked })} /> Active</label>
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setNumModal(null)} className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300">Cancel</button>
              <button type="submit" className="rounded-lg bg-emerald-600 px-4 py-1.5 text-xs font-semibold text-white">Save DID</button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
