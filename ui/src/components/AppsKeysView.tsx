import { useState } from "react";
import { Copy, KeyRound, PauseCircle, PlayCircle, Plus, RefreshCw, Save, ShieldCheck, X } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { BudgetMode, OverviewResponse, PlatformApp } from "../types";
import { ConfirmModal } from "./ConfirmModal";

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

export function AppsKeysView({ overview, onRefresh, notify }: Props) {
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<PlatformApp | null>(null);
  const [secretModal, setSecretModal] = useState<{ title: string; apiKey?: string; webhookSecret?: string } | null>(null);
  const [confirmState, setConfirmState] = useState<null | {
    title: string;
    description: string;
    requireText?: string;
    action: () => Promise<void>;
  }>(null);
  const [form, setForm] = useState({
    app_id: "",
    name: "",
    allowed_webhook_hosts: "http://127.0.0.1:5095",
    default_complete_url: "",
    rate_limit_cps: "1.0",
    max_concurrent_calls: "3",
    max_call_seconds: "",
    allowed_directions: "both" as "inbound" | "outbound" | "both",
    monthly_budget_inr: "",
    budget_mode: "warn" as BudgetMode,
    default_llm_model: "",
    trai_enforce: true,
  });

  const openEdit = (a: PlatformApp) => {
    setEditing(a);
    setCreating(false);
    setForm({
      app_id: a.app_id,
      name: a.name,
      allowed_webhook_hosts: (a.allowed_webhook_hosts || []).join(", "),
      default_complete_url: a.default_complete_url || "",
      rate_limit_cps: String(a.rate_limit_cps),
      max_concurrent_calls: String(a.max_concurrent_calls),
      max_call_seconds: a.max_call_seconds != null ? String(a.max_call_seconds) : "",
      allowed_directions: a.allowed_directions || "both",
      monthly_budget_inr: a.monthly_budget_inr != null ? String(a.monthly_budget_inr) : "",
      budget_mode: a.budget_mode || "warn",
      default_llm_model: a.default_llm_model || "",
      trai_enforce: a.trai_enforce,
    });
  };

  const openCreate = () => {
    setEditing(null);
    setCreating(true);
    setForm({
      app_id: "",
      name: "",
      allowed_webhook_hosts: "",
      default_complete_url: "",
      rate_limit_cps: "1.0",
      max_concurrent_calls: "3",
      max_call_seconds: "",
      allowed_directions: "both",
      monthly_budget_inr: "",
      budget_mode: "warn",
      default_llm_model: "",
      trai_enforce: true,
    });
  };

  const submitForm = async (e: React.FormEvent) => {
    e.preventDefault();
    const hosts = form.allowed_webhook_hosts.split(",").map((s) => s.trim()).filter(Boolean);
    const payload = {
      name: form.name.trim() || form.app_id.trim(),
      allowed_webhook_hosts: hosts,
      default_complete_url: form.default_complete_url.trim(),
      rate_limit_cps: Number(form.rate_limit_cps) || 1.0,
      max_concurrent_calls: Number(form.max_concurrent_calls) || 3,
      max_call_seconds: form.max_call_seconds ? Number(form.max_call_seconds) : null,
      allowed_directions: form.allowed_directions,
      monthly_budget_inr: form.monthly_budget_inr ? Number(form.monthly_budget_inr) : null,
      budget_mode: form.budget_mode,
      default_llm_model: form.default_llm_model.trim(),
      trai_enforce: form.trai_enforce,
    };
    try {
      if (editing) {
        await api.updateApp(editing.app_id, payload);
        notify("ok", `Updated app ${editing.app_id}.`);
        setEditing(null);
      } else {
        const res = await api.createApp({ app_id: form.app_id.trim().toLowerCase(), ...payload });
        setCreating(false);
        setSecretModal({
          title: `Credentials for ${res.app.app_id} (copy now — shown once!)`,
          apiKey: res.api_key,
          webhookSecret: res.webhook_secret,
        });
      }
      await onRefresh();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  const copy = (label: string, val: string) => {
    void navigator.clipboard.writeText(val);
    notify("ok", `Copied ${label}.`);
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-white">Apps, Quotas &amp; API Keys ({overview.apps.length})</h2>
          <p className="text-[11px] text-slate-400">Manage per-app rate limits, allowed webhook origins (metadata IPs blocked), TRAI enforcement, and key rotation.</p>
        </div>
        <button
          onClick={openCreate}
          className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
        >
          <Plus className="h-3.5 w-3.5" /> Register App
        </button>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {overview.apps.map((a) => (
          <div key={a.app_id} className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <span className="text-base font-semibold text-white">{a.name}</span>
                  <span className="font-mono text-xs text-slate-400">({a.app_id})</span>
                  <span className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${a.active ? "bg-emerald-500/15 text-emerald-300" : "bg-rose-500/15 text-rose-300"}`}>
                    {a.active ? "active" : "paused"}
                  </span>
                </div>
                <p className="mt-1 font-mono text-[11px] text-slate-400">
                  key: {a.api_key_prefix}*** &middot; {a.rate_limit_cps} CPS / {a.max_concurrent_calls} conc &middot; dirs: {a.allowed_directions}
                </p>
              </div>
              <button onClick={() => openEdit(a)} className="rounded-lg border border-slate-700 px-2.5 py-1 text-xs text-slate-200 hover:bg-slate-800">
                Edit
              </button>
            </div>

            <div className="mt-3 space-y-1 text-[11px] text-slate-400">
              <div>TRAI enforce: <strong className={a.trai_enforce ? "text-emerald-300" : "text-amber-300"}>{a.trai_enforce ? "ON" : "OFF"}</strong> &middot; Max call: <strong>{a.max_call_seconds ?? "default"}s</strong> &middot; Budget: <strong>{a.monthly_budget_inr != null ? `₹${a.monthly_budget_inr}/mo (${a.budget_mode})` : "—"}</strong></div>
              <div className="truncate font-mono">Origins: {(a.allowed_webhook_hosts || []).join(", ") || "none"}</div>
            </div>

            <div className="mt-4 flex flex-wrap gap-2">
              <button
                onClick={() => setConfirmState({
                  title: `Rotate API key for ${a.app_id}?`,
                  description: "The previous API key stops working immediately. Copy the new key and update the app env.",
                  requireText: a.app_id,
                  action: async () => {
                    const res = await api.rotateAppKey(a.app_id);
                    setSecretModal({ title: `New API Key for ${a.app_id}`, apiKey: res.api_key });
                    await onRefresh();
                  },
                })}
                className="inline-flex items-center gap-1 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-[11px] text-amber-200 hover:bg-amber-500/20"
              >
                <KeyRound className="h-3 w-3" /> Rotate Key
              </button>
              <button
                onClick={() => setConfirmState({
                  title: `Rotate webhook secret for ${a.app_id}?`,
                  description: "All signed webhook deliveries immediately switch to the new HMAC secret.",
                  requireText: a.app_id,
                  action: async () => {
                    const res = await api.rotateWebhookSecret(a.app_id);
                    setSecretModal({ title: `New Webhook Secret for ${a.app_id}`, webhookSecret: res.webhook_secret });
                    await onRefresh();
                  },
                })}
                className="inline-flex items-center gap-1 rounded-lg border border-sky-500/30 bg-sky-500/10 px-2.5 py-1 text-[11px] text-sky-200 hover:bg-sky-500/20"
              >
                <RefreshCw className="h-3 w-3" /> Rotate HMAC
              </button>
              <button
                onClick={() => void (async () => {
                  try {
                    if (a.active) await api.deactivateApp(a.app_id);
                    else await api.activateApp(a.app_id);
                    notify("ok", `${a.app_id} ${a.active ? "paused" : "activated"}.`);
                    await onRefresh();
                  } catch (err) {
                    notify("err", err instanceof ApiError ? err.message : String(err));
                  }
                })()}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1 text-[11px] text-slate-300 hover:bg-slate-800"
              >
                {a.active ? <><PauseCircle className="h-3 w-3" /> Pause</> : <><PlayCircle className="h-3 w-3" /> Resume</>}
              </button>
            </div>
          </div>
        ))}
      </div>

      {(creating || editing) && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <form onSubmit={(e) => void submitForm(e)} className="w-full max-w-lg space-y-3 rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-white">{editing ? `Edit App: ${editing.app_id}` : "Register New App"}</h3>
              <button type="button" onClick={() => { setCreating(false); setEditing(null); }} className="text-slate-400 hover:text-white"><X className="h-4 w-4" /></button>
            </div>
            <div className="grid grid-cols-2 gap-3 text-xs text-slate-400">
              {!editing && (
                <label className="space-y-1">
                  <span>App ID</span>
                  <input required value={form.app_id} onChange={(e) => setForm({ ...form, app_id: e.target.value })} placeholder="ordering" className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" />
                </label>
              )}
              <label className={`space-y-1 ${editing ? "col-span-2" : ""}`}>
                <span>Display Name</span>
                <input required value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
              </label>
              <label className="col-span-2 space-y-1">
                <span>Allowed Webhook Origins (comma-separated)</span>
                <input value={form.allowed_webhook_hosts} onChange={(e) => setForm({ ...form, allowed_webhook_hosts: e.target.value })} placeholder="http://127.0.0.1:5095" className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" />
              </label>
              <label className="col-span-2 space-y-1">
                <span>Default Complete Webhook URL</span>
                <input value={form.default_complete_url} onChange={(e) => setForm({ ...form, default_complete_url: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-white" />
              </label>
              <label className="space-y-1">
                <span>Rate limit (CPS)</span>
                <input type="number" step="0.1" min="0.1" value={form.rate_limit_cps} onChange={(e) => setForm({ ...form, rate_limit_cps: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
              </label>
              <label className="space-y-1">
                <span>Max concurrent calls</span>
                <input type="number" min="1" value={form.max_concurrent_calls} onChange={(e) => setForm({ ...form, max_concurrent_calls: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
              </label>
              <label className="space-y-1">
                <span>Allowed directions</span>
                <select value={form.allowed_directions} onChange={(e) => setForm({ ...form, allowed_directions: e.target.value as "inbound" | "outbound" | "both" })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white">
                  <option value="both">both</option>
                  <option value="inbound">inbound only</option>
                  <option value="outbound">outbound only</option>
                </select>
              </label>
              <label className="space-y-1">
                <span>Max call sec (optional)</span>
                <input type="number" min="30" value={form.max_call_seconds} onChange={(e) => setForm({ ...form, max_call_seconds: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
              </label>
              <label className="space-y-1">
                <span>Monthly budget INR</span>
                <input type="number" min="0" value={form.monthly_budget_inr} onChange={(e) => setForm({ ...form, monthly_budget_inr: e.target.value })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white" />
              </label>
              <label className="space-y-1">
                <span>Budget mode</span>
                <select value={form.budget_mode} onChange={(e) => setForm({ ...form, budget_mode: e.target.value as BudgetMode })} className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white">
                  <option value="warn">warn</option>
                  <option value="block">block</option>
                </select>
              </label>
              <label className="col-span-2 flex items-center gap-2 text-slate-200">
                <input type="checkbox" checked={form.trai_enforce} onChange={(e) => setForm({ ...form, trai_enforce: e.target.checked })} />
                Enforce TRAI outbound calling schedule
              </label>
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => { setCreating(false); setEditing(null); }} className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300">Cancel</button>
              <button type="submit" className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500">
                <Save className="h-3.5 w-3.5" /> Save App
              </button>
            </div>
          </form>
        </div>
      )}

      {secretModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/85 p-4 backdrop-blur-sm">
          <div className="w-full max-w-lg space-y-3 rounded-2xl border border-emerald-500/40 bg-slate-900 p-6 shadow-2xl">
            <div className="flex items-center gap-2 text-emerald-300">
              <ShieldCheck className="h-5 w-5" />
              <h3 className="text-sm font-semibold text-white">{secretModal.title}</h3>
            </div>
            <p className="text-xs text-slate-400">Store these securely in the app&apos;s env file. They are never displayed again after closing.</p>
            {secretModal.apiKey && (
              <div className="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 font-mono text-xs text-emerald-200">
                <span className="break-all">{secretModal.apiKey}</span>
                <button onClick={() => copy("API key", secretModal.apiKey!)} className="shrink-0 text-slate-400 hover:text-white"><Copy className="h-4 w-4" /></button>
              </div>
            )}
            {secretModal.webhookSecret && (
              <div className="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 font-mono text-xs text-sky-200">
                <span className="break-all">{secretModal.webhookSecret}</span>
                <button onClick={() => copy("webhook secret", secretModal.webhookSecret!)} className="shrink-0 text-slate-400 hover:text-white"><Copy className="h-4 w-4" /></button>
              </div>
            )}
            <div className="flex justify-end">
              <button onClick={() => setSecretModal(null)} className="rounded-lg bg-emerald-600 px-4 py-1.5 text-xs font-semibold text-white">Done</button>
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
            void fn().catch((err) => notify("err", err instanceof Error ? err.message : String(err)));
          }}
        />
      )}
    </div>
  );
}
