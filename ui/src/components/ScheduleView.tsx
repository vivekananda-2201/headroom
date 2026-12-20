import { useEffect, useState } from "react";
import { CalendarPlus, Download, PauseOctagon, Save, ShieldCheck, Trash2, Upload } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { CallerIdStrategy, ForceMode, HolidayMode, MaintenanceMode, OverviewResponse, RuntimePolicy } from "../types";

const WEEKDAYS: Array<{ key: string; label: string }> = [
  { key: "mon", label: "Mon" },
  { key: "tue", label: "Tue" },
  { key: "wed", label: "Wed" },
  { key: "thu", label: "Thu" },
  { key: "fri", label: "Fri" },
  { key: "sat", label: "Sat" },
  { key: "sun", label: "Sun" },
];

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

export function ScheduleView({ overview, onRefresh, notify }: Props) {
  const [draft, setDraft] = useState<RuntimePolicy | null>(overview.policy);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [hDate, setHDate] = useState("");
  const [hName, setHName] = useState("");
  const [hMode, setHMode] = useState<HolidayMode>("off_hours");
  const [mwLabel, setMwLabel] = useState("");
  const [mwStart, setMwStart] = useState("");
  const [mwEnd, setMwEnd] = useState("");
  const [mwMode, setMwMode] = useState<MaintenanceMode>("off_hours");
  const [alPhone, setAlPhone] = useState("");
  const [alLabel, setAlLabel] = useState("QA test");
  const [alTtl, setAlTtl] = useState("60");
  const [alMax, setAlMax] = useState("5");
  const [alApp, setAlApp] = useState("");
  const [importText, setImportText] = useState("");

  useEffect(() => {
    if (!dirty && overview.policy) {
      setDraft(overview.policy);
    }
  }, [overview.policy, dirty]);

  if (!draft) {
    return <div className="rounded-xl border border-slate-800 bg-slate-900 p-6 text-sm text-slate-400">Policy manager unavailable.</div>;
  }

  const update = (mutator: (prev: RuntimePolicy) => RuntimePolicy) => {
    setDirty(true);
    setDraft((prev) => (prev ? mutator(prev) : prev));
  };

  const toggleDayOff = (day: string) => {
    update((prev) => {
      const exists = prev.days_off.includes(day);
      return { ...prev, days_off: exists ? prev.days_off.filter((d) => d !== day) : [...prev.days_off, day] };
    });
  };

  const addHoliday = () => {
    if (!hDate || !hName.trim()) {
      notify("warn", "Enter both holiday date (YYYY-MM-DD) and name.");
      return;
    }
    update((prev) => {
      const filtered = prev.holidays.filter((h) => h.date !== hDate);
      return {
        ...prev,
        holidays: [...filtered, { date: hDate, name: hName.trim(), mode: hMode }].sort((a, b) => a.date.localeCompare(b.date)),
      };
    });
    setHDate("");
    setHName("");
  };

  const savePolicy = async () => {
    setSaving(true);
    try {
      const res = await api.putPolicy(draft);
      setDraft(res.policy);
      setDirty(false);
      await onRefresh();
      notify("ok", `Policy saved live (mode: ${res.policy_state.current_mode}, no restart).`);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const setExpiryPreset = (minutes: number | "next_08" | null) => {
    if (minutes === null) {
      update((p) => ({ ...p, force_mode_expires_at: null }));
      return;
    }
    if (minutes === "next_08") {
      const now = new Date();
      const istOffsetMs = 5.5 * 60 * 60 * 1000;
      const istNow = new Date(now.getTime() + istOffsetMs);
      const target = new Date(Date.UTC(istNow.getUTCFullYear(), istNow.getUTCMonth(), istNow.getUTCDate(), 8, 0, 0));
      if (target.getTime() <= istNow.getTime()) target.setUTCDate(target.getUTCDate() + 1);
      const utcTarget = new Date(target.getTime() - istOffsetMs);
      update((p) => ({ ...p, force_mode_expires_at: utcTarget.toISOString() }));
      return;
    }
    update((p) => ({ ...p, force_mode_expires_at: new Date(Date.now() + minutes * 60_000).toISOString() }));
  };

  const addMaintWindow = () => {
    if (!mwLabel.trim() || !mwStart || !mwEnd) {
      notify("warn", "Enter label, start, and end timestamps for maintenance window.");
      return;
    }
    const id = `mw_${Date.now().toString(36)}`;
    const sIso = new Date(mwStart).toISOString();
    const eIso = new Date(mwEnd).toISOString();
    update((p) => ({
      ...p,
      maintenance_windows: [...(p.maintenance_windows || []), { id, label: mwLabel.trim(), start_iso: sIso, end_iso: eIso, mode: mwMode }],
    }));
    setMwLabel("");
    setMwStart("");
    setMwEnd("");
  };

  const toggleKillSwitch = async (field: "pause_outbound" | "pause_inbound") => {
    const nextKs = { ...draft.kill_switches, [field]: !draft.kill_switches[field] };
    try {
      const res = await api.setKillSwitches(nextKs);
      setDraft(res.policy);
      await onRefresh();
      notify("warn", `${field} is now ${nextKs[field] ? "PAUSED" : "RESUMED"}.`);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const exportPolicy = async () => {
    try {
      const data = await api.exportPolicy();
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "headroom-policy-export.json";
      a.click();
      URL.revokeObjectURL(url);
      notify("ok", "Exported policy snapshot (zero secrets).");
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const importPolicy = async () => {
    try {
      const parsed = JSON.parse(importText) as Record<string, unknown>;
      const res = await api.importPolicy(parsed, "UI policy import");
      setDraft(res.policy);
      setDirty(false);
      setImportText("");
      await onRefresh();
      notify("ok", "Validated and imported runtime policy live.");
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const forceOptions: Array<{ value: ForceMode; label: string; tone: string }> = [
    { value: null, label: "Auto (Schedule)", tone: "border-slate-700 text-slate-200" },
    { value: "force_in_service", label: "Force In-Service", tone: "border-emerald-500/40 bg-emerald-500/15 text-emerald-200" },
    { value: "force_off_hours", label: "Force Off-Hours", tone: "border-amber-500/40 bg-amber-500/15 text-amber-200" },
    { value: "force_full_shutdown", label: "Full Shutdown", tone: "border-rose-500/40 bg-rose-500/15 text-rose-200" },
  ];

  const ps = overview.policy_state;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-4">
        <div className="space-y-0.5">
          <div className="text-xs font-medium text-slate-400">Live Evaluated State (SQLite hot-reload)</div>
          <div className="text-sm text-white">
            Mode: <strong className="text-emerald-300">{ps.current_mode}</strong> ({ps.reason}) &middot; Warm floor:{" "}
            <strong>{ps.effective_min_warm_nodes}</strong> &middot; Outbound:{" "}
            <strong>{ps.outbound_allowed ? "allowed" : ps.outbound_block_reason || "blocked"}</strong>
          </div>
        </div>
        <button
          disabled={saving || !dirty}
          onClick={() => void savePolicy()}
          className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white transition hover:bg-emerald-500 disabled:opacity-40"
        >
          <Save className="h-3.5 w-3.5" />
          {saving ? "Saving..." : dirty ? "Save Policy (Hot Reload)" : "Saved"}
        </button>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <div>
            <h2 className="text-sm font-semibold text-white">VM Power Window &amp; Outer API Guard ({draft.timezone})</h2>
            <p className="mt-0.5 text-[11px] text-slate-400">
              Controls Voice VM warm hours and Headroom&apos;s outer API safety gate only. Collection and Marketing manage their own dialer hours in their respective Admin Panels.
            </p>
          </div>
          <div className="grid grid-cols-3 gap-3">
            <label className="space-y-1 text-xs text-slate-400">
              <span>Start (HH:MM)</span>
              <input
                type="time"
                value={draft.service_start}
                onChange={(e) => update((p) => ({ ...p, service_start: e.target.value }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1 text-xs text-slate-400">
              <span>End (HH:MM)</span>
              <input
                type="time"
                value={draft.service_end === "24:00" ? "23:59" : draft.service_end}
                onChange={(e) => update((p) => ({ ...p, service_end: e.target.value }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1 text-xs text-slate-400">
              <span>Warmup (min)</span>
              <input
                type="number"
                min={0}
                max={180}
                value={draft.warmup_minutes_before}
                onChange={(e) => update((p) => ({ ...p, warmup_minutes_before: Number(e.target.value) || 0 }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
          </div>

          <div className="space-y-2 pt-2">
            <div className="text-xs font-medium text-slate-300">Recurring Days Off</div>
            <div className="flex flex-wrap gap-2">
              {WEEKDAYS.map((d) => {
                const off = draft.days_off.includes(d.key);
                return (
                  <button
                    key={d.key}
                    type="button"
                    onClick={() => toggleDayOff(d.key)}
                    className={`rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
                      off
                        ? "border-amber-500/40 bg-amber-500/15 text-amber-200"
                        : "border-slate-800 bg-slate-950 text-slate-400 hover:border-slate-700"
                    }`}
                  >
                    {d.label}
                  </button>
                );
              })}
            </div>
            <div className="flex flex-wrap items-center gap-4 pt-1 text-xs text-slate-300">
              <label className="inline-flex items-center gap-2">
                <span className="text-slate-400">Days-off mode:</span>
                <select
                  value={draft.days_off_mode}
                  onChange={(e) => update((p) => ({ ...p, days_off_mode: e.target.value as HolidayMode }))}
                  className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-white"
                >
                  <option value="off_hours">off_hours (keep warm floor)</option>
                  <option value="full_shutdown">full_shutdown (0 VMs)</option>
                </select>
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={draft.block_outbound_on_holiday}
                  onChange={(e) => update((p) => ({ ...p, block_outbound_on_holiday: e.target.checked }))}
                  className="rounded border-slate-700 bg-slate-950"
                />
                Block outbound on holidays / days off
              </label>
            </div>
          </div>

          <div className="space-y-2 border-t border-slate-800 pt-4">
            <div className="text-xs font-medium text-slate-300">Manual Override Switch</div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              {forceOptions.map((opt) => {
                const selected = draft.force_mode === opt.value;
                return (
                  <button
                    key={String(opt.value)}
                    type="button"
                    onClick={() => update((p) => ({ ...p, force_mode: opt.value, force_mode_expires_at: opt.value ? p.force_mode_expires_at : null }))}
                    className={`rounded-lg border px-2 py-2 text-[11px] font-medium transition ${
                      selected ? opt.tone : "border-slate-800 bg-slate-950 text-slate-400 hover:border-slate-700"
                    }`}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
            {draft.force_mode && (
              <div className="space-y-2 pt-2">
                <div className="flex flex-wrap gap-1.5">
                  <button type="button" onClick={() => setExpiryPreset(30)} className="rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800">+30m</button>
                  <button type="button" onClick={() => setExpiryPreset(60)} className="rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800">+1h</button>
                  <button type="button" onClick={() => setExpiryPreset(120)} className="rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800">+2h</button>
                  <button type="button" onClick={() => setExpiryPreset("next_08")} className="rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800">Until 08:00 IST</button>
                  <button type="button" onClick={() => setExpiryPreset(null)} className="rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800">Indefinite</button>
                </div>
                <label className="block text-xs text-slate-400">
                  <span>Timezone / expiry ISO UTC</span>
                  <input
                    type="text"
                    placeholder="2026-12-20T18:30:00Z"
                    value={draft.force_mode_expires_at || ""}
                    onChange={(e) => update((p) => ({ ...p, force_mode_expires_at: e.target.value.trim() || null }))}
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-white"
                  />
                </label>
              </div>
            )}
            <label className="block pt-2 text-xs text-slate-400">
              <span>Timezone (IANA)</span>
              <select
                value={draft.timezone}
                onChange={(e) => update((p) => ({ ...p, timezone: e.target.value }))}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white"
              >
                <option value="Asia/Kolkata">Asia/Kolkata (IST)</option>
                <option value="UTC">UTC</option>
                <option value="Asia/Dubai">Asia/Dubai</option>
                <option value="Asia/Singapore">Asia/Singapore</option>
              </select>
            </label>
          </div>
        </section>

        <section className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-sm font-semibold text-white">Scaling &amp; Vobiz Pacing</h2>
          <div className="grid grid-cols-2 gap-3 text-xs text-slate-400">
            <label className="col-span-2 flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2 text-slate-200">
              <span>Automatic VM power management (manage_power)</span>
              <input
                type="checkbox"
                checked={draft.scaling.manage_power}
                onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, manage_power: e.target.checked } }))}
              />
            </label>
            <label className="space-y-1">
              <span>In-service min warm VMs</span>
              <input
                type="number"
                min={0}
                value={draft.scaling.min_warm_nodes}
                onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, min_warm_nodes: Number(e.target.value) || 0 } }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1">
              <span>Off-hours min warm VMs</span>
              <input
                type="number"
                min={0}
                value={draft.scaling.off_hours_min_warm_nodes}
                onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, off_hours_min_warm_nodes: Number(e.target.value) || 0 } }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1">
              <span>Reserved inbound slots</span>
              <input
                type="number"
                min={0}
                value={draft.scaling.reserved_inbound_slots}
                onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, reserved_inbound_slots: Number(e.target.value) || 0 } }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1">
              <span>Idle shutdown cooldown (min)</span>
              <input
                type="number"
                min={0}
                value={draft.scaling.idle_minutes}
                onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, idle_minutes: Number(e.target.value) || 0 } }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1">
              <span>Vobiz max CPS</span>
              <input
                type="number"
                step="0.1"
                min={0.1}
                max={50}
                value={draft.pacing.vobiz_max_cps}
                onChange={(e) => update((p) => ({ ...p, pacing: { ...p.pacing, vobiz_max_cps: Number(e.target.value) || 1.0 } }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1">
              <span>Vobiz max concurrent calls</span>
              <input
                type="number"
                min={1}
                max={500}
                value={draft.pacing.vobiz_max_concurrent_calls}
                onChange={(e) => update((p) => ({ ...p, pacing: { ...p.pacing, vobiz_max_concurrent_calls: Number(e.target.value) || 3 } }))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white"
              />
            </label>
            <label className="space-y-1">
              <span>Default max call (s)</span>
              <input type="number" min={30} max={7200} value={draft.pacing.default_max_call_seconds} onChange={(e) => update((p) => ({ ...p, pacing: { ...p.pacing, default_max_call_seconds: Number(e.target.value) || 600 } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white" />
            </label>
            <label className="space-y-1">
              <span>Caller-ID strategy</span>
              <select value={draft.pacing.caller_id_strategy} onChange={(e) => update((p) => ({ ...p, pacing: { ...p.pacing, caller_id_strategy: e.target.value as CallerIdStrategy } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white">
                <option value="least_used">least_used</option>
                <option value="round_robin">round_robin</option>
                <option value="sticky_tenant">sticky_tenant</option>
              </select>
            </label>
            <label className="space-y-1">
              <span>Provisional TTL (s)</span>
              <input type="number" min={5} value={draft.scaling.default_provisional_ttl_seconds} onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, default_provisional_ttl_seconds: Number(e.target.value) || 25 } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white" />
            </label>
            <label className="space-y-1">
              <span>Max lease lifetime (s)</span>
              <input type="number" min={60} value={draft.scaling.max_lease_lifetime_seconds} onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, max_lease_lifetime_seconds: Number(e.target.value) || 3600 } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm text-white" />
            </label>
            <label className="col-span-2 flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2 text-slate-200">
              <span>Allow off-hours VM wake on demand</span>
              <input type="checkbox" checked={draft.scaling.allow_off_hours_wake} onChange={(e) => update((p) => ({ ...p, scaling: { ...p.scaling, allow_off_hours_wake: e.target.checked } }))} />
            </label>
          </div>
        </section>
      </div>

      <section className="space-y-3 rounded-2xl border border-rose-500/30 bg-rose-500/5 p-5">
        <div className="flex items-center gap-2 text-sm font-semibold text-rose-200">
          <PauseOctagon className="h-4 w-4" /> Emergency Kill Switches (Apply Immediately — Bypass Safe Lock)
        </div>
        <div className="flex flex-wrap gap-3">
          <button
            type="button"
            onClick={() => void toggleKillSwitch("pause_outbound")}
            className={`rounded-lg border px-4 py-2 text-xs font-semibold ${draft.kill_switches.pause_outbound ? "border-rose-500 bg-rose-600 text-white" : "border-slate-700 bg-slate-950 text-slate-200"}`}
          >
            {draft.kill_switches.pause_outbound ? "OUTBOUND PAUSED — Click to Resume" : "Pause All Outbound"}
          </button>
          <button
            type="button"
            onClick={() => void toggleKillSwitch("pause_inbound")}
            className={`rounded-lg border px-4 py-2 text-xs font-semibold ${draft.kill_switches.pause_inbound ? "border-rose-500 bg-rose-600 text-white" : "border-slate-700 bg-slate-950 text-slate-200"}`}
          >
            {draft.kill_switches.pause_inbound ? "INBOUND PAUSED — Click to Resume" : "Pause All Inbound"}
          </button>
        </div>
      </section>

      <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex items-center gap-2 text-sm font-semibold text-white">
          <ShieldCheck className="h-4 w-4 text-emerald-400" /> Off-Hours Test-Number Bypass Allowlist ({overview.test_allowlist.length})
        </div>
        <p className="text-xs text-slate-400">Permits single QA test calls outside calling hours ONLY to exact allowlisted E.164 numbers with mandatory expiry &amp; hourly cap.</p>
        <div className="flex flex-wrap items-end gap-2 text-xs">
          <input value={alPhone} onChange={(e) => setAlPhone(e.target.value)} placeholder="+9162XXXXXXXX" className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" />
          <input value={alLabel} onChange={(e) => setAlLabel(e.target.value)} placeholder="QA owner" className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
          <select value={alApp} onChange={(e) => setAlApp(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white">
            <option value="">Any app</option>
            {overview.apps.map((a) => <option key={a.app_id} value={a.app_id}>{a.app_id}</option>)}
          </select>
          <input type="number" min={5} max={1440} value={alTtl} onChange={(e) => setAlTtl(e.target.value)} className="w-20 rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-white" title="TTL minutes" />
          <input type="number" min={1} max={60} value={alMax} onChange={(e) => setAlMax(e.target.value)} className="w-16 rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-white" title="Max calls/hr" />
          <button
            type="button"
            onClick={() => void api.addAllowlist({ e164: alPhone.trim(), label: alLabel.trim(), app_id: alApp || null, ttl_minutes: Number(alTtl) || 60, max_calls_per_hour: Number(alMax) || 5 }).then(() => { setAlPhone(""); notify("ok", "Added test allowlist entry."); void onRefresh(); }).catch((err) => notify("err", err instanceof Error ? err.message : String(err)))}
            className="rounded-lg bg-emerald-600 px-3 py-1.5 font-medium text-white hover:bg-emerald-500"
          >
            Allow Test #
          </button>
        </div>
        <div className="space-y-1.5 text-xs">
          {overview.test_allowlist.map((it) => (
            <div key={it.e164} className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-1.5">
              <div><span className="font-mono text-emerald-200">{it.e164}</span> <span className="text-slate-400">&middot; {it.label} &middot; {it.app_id || "any app"} &middot; {it.max_calls_per_hour}/hr &middot; exp {new Date(it.expires_at).toLocaleString()}</span></div>
              <button onClick={() => void api.deleteAllowlist(it.e164).then(() => { notify("ok", `Removed ${it.e164}.`); void onRefresh(); })} className="text-slate-400 hover:text-rose-300"><Trash2 className="h-3.5 w-3.5" /></button>
            </div>
          ))}
        </div>
      </section>

      <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <h2 className="text-sm font-semibold text-white">Maintenance Windows ({(draft.maintenance_windows || []).length})</h2>
        <div className="flex flex-wrap items-end gap-2 text-xs">
          <input value={mwLabel} onChange={(e) => setMwLabel(e.target.value)} placeholder="e.g. LiveKit upgrade" className="min-w-44 flex-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
          <input type="datetime-local" value={mwStart} onChange={(e) => setMwStart(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
          <input type="datetime-local" value={mwEnd} onChange={(e) => setMwEnd(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
          <select value={mwMode} onChange={(e) => setMwMode(e.target.value as MaintenanceMode)} className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white">
            <option value="off_hours">off_hours</option>
            <option value="drain_only">drain_only</option>
            <option value="full_shutdown">full_shutdown</option>
          </select>
          <button type="button" onClick={addMaintWindow} className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 font-medium text-emerald-200">Add Window</button>
        </div>
        {(draft.maintenance_windows || []).map((mw) => (
          <div key={mw.id} className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs">
            <div><strong className="text-white">{mw.label}</strong> <span className="ml-2 font-mono text-slate-400">{mw.start_iso} &rarr; {mw.end_iso}</span> <span className="ml-2 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-200">{mw.mode}</span></div>
            <button type="button" onClick={() => update((p) => ({ ...p, maintenance_windows: p.maintenance_windows.filter((x) => x.id !== mw.id) }))} className="text-slate-400 hover:text-rose-300"><Trash2 className="h-3.5 w-3.5" /></button>
          </div>
        ))}
      </section>

      <section className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-white">Holiday Calendar</h2>
          <span className="text-[11px] text-slate-400">{draft.holidays.length} scheduled</span>
        </div>

        <div className="flex flex-wrap items-end gap-2">
          <label className="text-xs text-slate-400">
            <span className="block pb-1">Date</span>
            <input
              type="date"
              value={hDate}
              onChange={(e) => setHDate(e.target.value)}
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white"
            />
          </label>
          <label className="min-w-48 flex-1 text-xs text-slate-400">
            <span className="block pb-1">Holiday Name</span>
            <input
              type="text"
              placeholder="e.g. Republic Day"
              value={hName}
              onChange={(e) => setHName(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white"
            />
          </label>
          <label className="text-xs text-slate-400">
            <span className="block pb-1">Mode</span>
            <select
              value={hMode}
              onChange={(e) => setHMode(e.target.value as HolidayMode)}
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white"
            >
              <option value="off_hours">off_hours</option>
              <option value="full_shutdown">full_shutdown</option>
            </select>
          </label>
          <button
            type="button"
            onClick={addHoliday}
            className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-xs font-medium text-emerald-200 hover:bg-emerald-500/25"
          >
            <CalendarPlus className="h-3.5 w-3.5" />
            Add
          </button>
        </div>

        {draft.holidays.length === 0 ? (
          <div className="rounded-lg border border-dashed border-slate-800 py-6 text-center text-xs text-slate-500">
            No holidays configured. Add dates above and click Save Policy.
          </div>
        ) : (
          <div className="divide-y divide-slate-800 rounded-xl border border-slate-800">
            {draft.holidays.map((h) => (
              <div key={h.date} className="flex items-center justify-between gap-3 px-4 py-2.5 text-xs">
                <div className="flex items-center gap-3">
                  <span className="font-mono text-slate-300">{h.date}</span>
                  <span className="font-medium text-white">{h.name}</span>
                  <span
                    className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                      h.mode === "full_shutdown"
                        ? "border-rose-500/30 bg-rose-500/15 text-rose-200"
                        : "border-amber-500/30 bg-amber-500/15 text-amber-200"
                    }`}
                  >
                    {h.mode}
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => update((p) => ({ ...p, holidays: p.holidays.filter((x) => x.date !== h.date) }))}
                  className="rounded-lg p-1 text-slate-500 hover:bg-slate-800 hover:text-rose-300"
                  title="Remove holiday"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 text-xs">
          <h2 className="text-sm font-semibold text-white">Vobiz Fallback XML Messages</h2>
          <label className="block space-y-1 text-slate-400"><span>Language</span><input value={draft.vobiz_xml.language} onChange={(e) => update((p) => ({ ...p, vobiz_xml: { ...p.vobiz_xml, language: e.target.value } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" /></label>
          <label className="block space-y-1 text-slate-400"><span>Full capacity message</span><input value={draft.vobiz_xml.full_capacity_message} onChange={(e) => update((p) => ({ ...p, vobiz_xml: { ...p.vobiz_xml, full_capacity_message: e.target.value } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" /></label>
          <label className="block space-y-1 text-slate-400"><span>Maintenance / paused message</span><input value={draft.vobiz_xml.maintenance_message} onChange={(e) => update((p) => ({ ...p, vobiz_xml: { ...p.vobiz_xml, maintenance_message: e.target.value } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" /></label>
          <label className="block space-y-1 text-slate-400"><span>Unconfigured DID message</span><input value={draft.vobiz_xml.unconfigured_message} onChange={(e) => update((p) => ({ ...p, vobiz_xml: { ...p.vobiz_xml, unconfigured_message: e.target.value } }))} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" /></label>
        </section>

        <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 text-xs">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-white">Policy Export / Import</h2>
            <button type="button" onClick={() => void exportPolicy()} className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-800">
              <Download className="h-3.5 w-3.5" /> Export JSON
            </button>
          </div>
          <textarea
            rows={5}
            value={importText}
            onChange={(e) => setImportText(e.target.value)}
            placeholder='Paste exported runtime_policy JSON (strictly validated; zero secrets accepted)...'
            className="w-full rounded-lg border border-slate-700 bg-slate-950 p-2.5 font-mono text-[11px] text-white"
          />
          <button
            type="button"
            disabled={!importText.trim()}
            onClick={() => void importPolicy()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-40"
          >
            <Upload className="h-3.5 w-3.5" /> Validate &amp; Import
          </button>
        </section>
      </div>
    </div>
  );
}
