import { useCallback, useEffect, useState } from "react";
import { Activity, CalendarClock, KeyRound, Radio, RefreshCw, ScrollText, Server } from "lucide-react";
import { ApiError, api, hasMemoryToken, setMemoryToken } from "./lib/api";
import type { OverviewResponse } from "./types";
import { OverviewView } from "./components/OverviewView";
import { ScheduleView } from "./components/ScheduleView";
import { LogsView } from "./components/LogsView";
import { TrafficView } from "./components/TrafficView";

type TabKey = "overview" | "schedule" | "logs" | "traffic";

function modeBadgeClasses(mode: string): string {
  if (mode === "in_service") return "bg-emerald-500/15 text-emerald-300 border-emerald-500/30";
  if (mode === "warmup") return "bg-sky-500/15 text-sky-300 border-sky-500/30";
  if (mode === "full_shutdown") return "bg-rose-500/15 text-rose-300 border-rose-500/30";
  return "bg-amber-500/15 text-amber-300 border-amber-500/30";
}

function modeLabel(mode: string): string {
  if (mode === "in_service") return "IN SERVICE";
  if (mode === "warmup") return "WARMUP";
  if (mode === "full_shutdown") return "FULL SHUTDOWN";
  return "OFF HOURS";
}

export default function App() {
  const [tab, setTab] = useState<TabKey>("overview");
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [error, setError] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(true);
  const [authModalOpen, setAuthModalOpen] = useState<boolean>(false);
  const [tokenInput, setTokenInput] = useState<string>("");
  const [toast, setToast] = useState<{ kind: "ok" | "warn" | "err"; text: string } | null>(null);
  const [lastUpdated, setLastUpdated] = useState<string>("");

  const notify = useCallback((kind: "ok" | "warn" | "err", text: string) => {
    setToast({ kind, text });
    window.setTimeout(() => {
      setToast((cur) => (cur?.text === text ? null : cur));
    }, 5500);
  }, []);

  const refresh = useCallback(async () => {
    try {
      const data = await api.overview();
      setOverview(data);
      setError("");
      setAuthModalOpen(false);
      setLastUpdated(new Date().toLocaleTimeString());
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setAuthModalOpen(true);
        setError("Admin Bearer token required. Enter it in memory below or set HEADROOM_ADMIN_TOKEN in ui/.env.local.");
      } else {
        setError(err instanceof Error ? err.message : "Failed to reach Headroom API");
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      void refresh();
    }, 4000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const handleTokenSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    setMemoryToken(tokenInput);
    setTokenInput("");
    setLoading(true);
    void refresh();
  };

  const navItems: Array<{ key: TabKey; label: string; icon: React.ReactNode }> = [
    { key: "overview", label: "Overview & VMs", icon: <Server className="h-4 w-4" /> },
    { key: "schedule", label: "Schedule & Holidays", icon: <CalendarClock className="h-4 w-4" /> },
    { key: "logs", label: "Live Logs", icon: <ScrollText className="h-4 w-4" /> },
    { key: "traffic", label: "Calls, Leases & Outbox", icon: <Activity className="h-4 w-4" /> },
  ];

  const mode = overview?.policy_state.current_mode ?? "off_hours";

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="sticky top-0 z-30 border-b border-slate-800/80 bg-slate-950/90 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg border border-emerald-500/30 bg-emerald-500/10 text-emerald-400">
              <Radio className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-semibold tracking-tight text-white">Headroom Control Center</h1>
                {overview && (
                  <span className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold tracking-wider ${modeBadgeClasses(mode)}`}>
                    {modeLabel(mode)}
                  </span>
                )}
                {overview?.policy_state.active_holiday_name && (
                  <span className="rounded-full border border-violet-500/30 bg-violet-500/15 px-2 py-0.5 text-[10px] font-medium text-violet-200">
                    {overview.policy_state.active_holiday_name}
                  </span>
                )}
              </div>
              <p className="text-[11px] text-slate-400">
                Local admin console &middot; loopback/tunnel only &middot;{" "}
                {error ? <span className="text-rose-400">disconnected</span> : <span className="text-emerald-400">live {lastUpdated && `(${lastUpdated})`}</span>}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              onClick={() => setAuthModalOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 transition hover:border-slate-700 hover:text-white"
              title="Set in-memory admin token"
            >
              <KeyRound className="h-3.5 w-3.5" />
              {hasMemoryToken() ? "Token set" : "Token"}
            </button>
            <button
              onClick={() => void refresh()}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 transition hover:border-slate-700 hover:text-white"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              Refresh
            </button>
          </div>
        </div>

        <nav className="mx-auto flex max-w-7xl gap-1 overflow-x-auto px-4 pb-2 sm:px-6">
          {navItems.map((item) => {
            const active = tab === item.key;
            return (
              <button
                key={item.key}
                onClick={() => setTab(item.key)}
                className={`inline-flex shrink-0 items-center gap-2 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                  active
                    ? "bg-slate-800 text-white shadow-inner"
                    : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
                }`}
              >
                {item.icon}
                {item.label}
                {item.key === "traffic" && (overview?.outbox.length ?? 0) > 0 && (
                  <span className="rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                    {overview?.outbox.length}
                  </span>
                )}
              </button>
            );
          })}
        </nav>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
        {error && !authModalOpen && (
          <div className="mb-4 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-xs text-rose-200">
            {error}
          </div>
        )}

        {loading && !overview ? (
          <div className="flex h-64 items-center justify-center text-sm text-slate-400">
            Connecting to Headroom control API...
          </div>
        ) : overview ? (
          <>
            {tab === "overview" && <OverviewView overview={overview} onRefresh={refresh} notify={notify} />}
            {tab === "schedule" && <ScheduleView overview={overview} onRefresh={refresh} notify={notify} />}
            {tab === "logs" && <LogsView nodes={overview.nodes} notify={notify} />}
            {tab === "traffic" && <TrafficView overview={overview} onRefresh={refresh} notify={notify} />}
          </>
        ) : (
          <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-8 text-center text-sm text-slate-400">
            Waiting for Headroom connection. Start your SSH tunnel and provide an admin token if prompted.
          </div>
        )}
      </main>

      {authModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <form
            onSubmit={handleTokenSubmit}
            className="w-full max-w-md rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl"
          >
            <div className="mb-3 flex items-center gap-2 text-white">
              <KeyRound className="h-5 w-5 text-emerald-400" />
              <h2 className="text-base font-semibold">Headroom Admin Token</h2>
            </div>
            <p className="mb-4 text-xs leading-relaxed text-slate-400">
              Kept strictly in browser memory (never persisted to <code className="text-slate-200">localStorage</code>).
              Alternatively set <code className="text-slate-200">HEADROOM_ADMIN_TOKEN</code> in <code className="text-slate-200">ui/.env.local</code> for Vite proxy injection.
            </p>
            <input
              type="password"
              autoFocus
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder="Paste HEADROOM_ADMIN_TOKEN"
              className="mb-4 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white outline-none focus:border-emerald-500"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setAuthModalOpen(false)}
                className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
              >
                Close
              </button>
              <button
                type="submit"
                className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500"
              >
                Use in memory
              </button>
            </div>
          </form>
        </div>
      )}

      {toast && (
        <div
          className={`fixed right-4 bottom-4 z-50 max-w-md rounded-xl border px-4 py-2.5 text-xs shadow-xl ${
            toast.kind === "ok"
              ? "border-emerald-500/40 bg-slate-900 text-emerald-200"
              : toast.kind === "warn"
              ? "border-amber-500/40 bg-slate-900 text-amber-200"
              : "border-rose-500/40 bg-slate-900 text-rose-200"
          }`}
        >
          {toast.text}
        </div>
      )}
    </div>
  );
}
