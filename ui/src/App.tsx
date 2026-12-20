import { useCallback, useEffect, useState } from "react";
import { Command, KeyRound, Lock, Menu, PauseOctagon, Radio, RefreshCw } from "lucide-react";
import { ApiError, api, getMemoryActor, hasMemoryToken, setMemoryActor, setMemoryToken } from "./lib/api";
import type { OverviewResponse, TabKey } from "./types";
import { OverviewView } from "./components/OverviewView";
import { CallsView } from "./components/CallsView";
import { ScheduleView } from "./components/ScheduleView";
import { AppsKeysView } from "./components/AppsKeysView";
import { NumbersTrunksView } from "./components/NumbersTrunksView";
import { LogsView } from "./components/LogsView";
import { AuditView } from "./components/AuditView";
import { Sidebar } from "./components/Sidebar";
import { CommandPalette } from "./components/CommandPalette";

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
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [error, setError] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(true);
  const [authModalOpen, setAuthModalOpen] = useState<boolean>(false);
  const [tokenInput, setTokenInput] = useState<string>("");
  const [actorInput, setActorInput] = useState<string>(getMemoryActor());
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

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const handleTokenSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (tokenInput.trim()) setMemoryToken(tokenInput);
    setMemoryActor(actorInput);
    setTokenInput("");
    setLoading(true);
    void refresh();
  };

  const mode = overview?.policy_state.current_mode ?? "off_hours";
  const safeLock = Boolean(overview?.policy?.governance?.read_only_safe_lock);
  const ksOut = Boolean(overview?.policy?.kill_switches?.pause_outbound);
  const ksIn = Boolean(overview?.policy?.kill_switches?.pause_inbound);
  const activeCallsCount = overview
    ? overview.fleet.active_inbound + overview.fleet.active_outbound + overview.fleet.provisional_inbound + overview.fleet.provisional_outbound
    : 0;

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="sticky top-0 z-30 h-14 border-b border-slate-800/80 bg-slate-950/90 backdrop-blur">
        <div className="flex h-full items-center justify-between gap-3 px-4">
          <div className="flex items-center gap-2.5">
            <button
              type="button"
              onClick={() => setSidebarOpen((v) => !v)}
              className="rounded-lg border border-slate-800 p-1.5 text-slate-400 hover:text-white lg:hidden"
            >
              <Menu className="h-4 w-4" />
            </button>
            <div className="flex h-8 w-8 items-center justify-center rounded-lg border border-emerald-500/30 bg-emerald-500/10 text-emerald-400">
              <Radio className="h-4 w-4" />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-sm font-semibold tracking-tight text-white">Headroom Console</h1>
              {overview && (
                <span className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold tracking-wider ${modeBadgeClasses(mode)}`}>
                  {modeLabel(mode)}
                </span>
              )}
              {safeLock && (
                <span className="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-200">
                  <Lock className="h-2.5 w-2.5" /> SAFE LOCK
                </span>
              )}
              {(ksOut || ksIn) && (
                <span className="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 text-[10px] font-semibold text-rose-200">
                  <PauseOctagon className="h-2.5 w-2.5" />
                  {ksOut && ksIn ? "ALL PAUSED" : ksOut ? "OUT PAUSED" : "IN PAUSED"}
                </span>
              )}
              <span className="hidden text-[11px] text-slate-500 sm:inline">
                {error ? "disconnected" : `live ${lastUpdated}`}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              className="hidden items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-400 hover:border-slate-700 hover:text-white sm:inline-flex"
            >
              <Command className="h-3.5 w-3.5" /> Ctrl+K
            </button>
            <button
              onClick={() => setAuthModalOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 transition hover:border-slate-700 hover:text-white"
              title="Set in-memory admin token and audit actor label"
            >
              <KeyRound className="h-3.5 w-3.5" />
              {hasMemoryToken() ? getMemoryActor() : "Token"}
            </button>
            <button
              onClick={() => void refresh()}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 transition hover:border-slate-700 hover:text-white"
            >
              <RefreshCw className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </header>

      <div className="flex">
        <Sidebar
          active={tab}
          onSelect={setTab}
          open={sidebarOpen}
          onClose={() => setSidebarOpen(false)}
          outboxCount={overview?.outbox.length ?? 0}
          activeCallsCount={activeCallsCount}
        />

        <main className="min-w-0 flex-1 px-4 py-6 sm:px-6">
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
            <div className="mx-auto max-w-6xl">
              {tab === "overview" && <OverviewView overview={overview} onRefresh={refresh} notify={notify} />}
              {tab === "calls" && <CallsView overview={overview} onRefresh={refresh} notify={notify} />}
              {tab === "schedule" && <ScheduleView overview={overview} onRefresh={refresh} notify={notify} />}
              {tab === "apps" && <AppsKeysView overview={overview} onRefresh={refresh} notify={notify} />}
              {tab === "numbers" && <NumbersTrunksView overview={overview} onRefresh={refresh} notify={notify} />}
              {tab === "logs" && <LogsView nodes={overview.nodes} notify={notify} />}
              {tab === "audit" && <AuditView overview={overview} onRefresh={refresh} notify={notify} />}
            </div>
          ) : (
            <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-8 text-center text-sm text-slate-400">
              Waiting for Headroom connection. Start your SSH tunnel and provide an admin token if prompted.
            </div>
          )}
        </main>
      </div>

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onNavigate={setTab}
        extraActions={
          overview?.policy
            ? [
                {
                  id: "ks-toggle-out",
                  group: "Emergency",
                  label: ksOut ? "Resume Outbound Calling" : "Pause All Outbound Calling",
                  run: () => {
                    void api.setKillSwitches({ ...overview.policy!.kill_switches, pause_outbound: !ksOut }).then(() => {
                      notify("warn", `Outbound ${!ksOut ? "PAUSED" : "RESUMED"}.`);
                      void refresh();
                    });
                  },
                },
                {
                  id: "lock-toggle",
                  group: "Governance",
                  label: safeLock ? "Disable Read-Only Safe Lock" : "Enable Read-Only Safe Lock",
                  run: () => {
                    void api.setSafeLock(!safeLock).then(() => {
                      notify("ok", `Safe lock ${!safeLock ? "enabled" : "disabled"}.`);
                      void refresh();
                    });
                  },
                },
              ]
            : []
        }
      />

      {authModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <form onSubmit={handleTokenSubmit} className="w-full max-w-md space-y-3 rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl">
            <div className="flex items-center gap-2 text-white">
              <KeyRound className="h-5 w-5 text-emerald-400" />
              <h2 className="text-base font-semibold">Headroom Operator Session</h2>
            </div>
            <p className="text-xs leading-relaxed text-slate-400">
              Kept strictly in browser memory (never persisted to <code className="text-slate-200">localStorage</code>).
            </p>
            <label className="block space-y-1 text-xs text-slate-400">
              <span>Operator Label (logged in Audit Trail)</span>
              <input
                value={actorInput}
                onChange={(e) => setActorInput(e.target.value)}
                placeholder="local-admin"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-white outline-none focus:border-emerald-500"
              />
            </label>
            <label className="block space-y-1 text-xs text-slate-400">
              <span>Admin Token (optional if set in ui/.env.local)</span>
              <input
                type="password"
                value={tokenInput}
                onChange={(e) => setTokenInput(e.target.value)}
                placeholder="Paste HEADROOM_ADMIN_TOKEN"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-white outline-none focus:border-emerald-500"
              />
            </label>
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setAuthModalOpen(false)} className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800">Close</button>
              <button type="submit" className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500">Apply in memory</button>
            </div>
          </form>
        </div>
      )}

      {toast && (
        <div className={`fixed right-4 bottom-4 z-50 max-w-md rounded-xl border px-4 py-2.5 text-xs shadow-xl ${
          toast.kind === "ok" ? "border-emerald-500/40 bg-slate-900 text-emerald-200"
            : toast.kind === "warn" ? "border-amber-500/40 bg-slate-900 text-amber-200"
            : "border-rose-500/40 bg-slate-900 text-rose-200"
        }`}>
          {toast.text}
        </div>
      )}
    </div>
  );
}
