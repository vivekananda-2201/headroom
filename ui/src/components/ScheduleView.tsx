import { useEffect, useState } from "react";
import { CalendarPlus, Save, Trash2 } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { ForceMode, HolidayMode, OverviewResponse, RuntimePolicy } from "../types";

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
          <h2 className="text-sm font-semibold text-white">Service Window ({draft.timezone})</h2>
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
              <label className="block pt-2 text-xs text-slate-400">
                <span>Optional expiry (ISO UTC or empty for indefinite)</span>
                <input
                  type="text"
                  placeholder="2026-12-20T18:30:00Z"
                  value={draft.force_mode_expires_at || ""}
                  onChange={(e) => update((p) => ({ ...p, force_mode_expires_at: e.target.value.trim() || null }))}
                  className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-white"
                />
              </label>
            )}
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
          </div>
        </section>
      </div>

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
    </div>
  );
}
