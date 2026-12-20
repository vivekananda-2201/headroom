import { useCallback, useEffect, useState } from "react";
import { Lock, LockOpen, ShieldCheck } from "lucide-react";
import { ApiError, api } from "../lib/api";
import type { AuditLogItem, DiagnosticsResponse, OverviewResponse } from "../types";

interface Props {
  overview: OverviewResponse;
  onRefresh: () => Promise<void>;
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

export function AuditView({ overview, onRefresh, notify }: Props) {
  const [diag, setDiag] = useState<DiagnosticsResponse | null>(null);
  const [items, setItems] = useState<AuditLogItem[]>([]);
  const [total, setTotal] = useState(0);
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<string>("");

  const load = useCallback(async () => {
    try {
      const [d, a] = await Promise.all([
        api.diagnostics(),
        api.listAudit({ limit: 50, search: search.trim() || undefined }),
      ]);
      setDiag(d);
      setItems(a.items);
      setTotal(a.total);
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  }, [search, notify]);

  useEffect(() => {
    void load();
  }, [load]);

  const safeLock = Boolean(overview.policy?.governance?.read_only_safe_lock);

  const toggleLock = async () => {
    try {
      await api.setSafeLock(!safeLock, !safeLock ? "Enabled safe lock" : "Disabled safe lock");
      notify(safeLock ? "ok" : "warn", `Read-only safe lock ${!safeLock ? "ENABLED" : "disabled"}.`);
      await onRefresh();
      await load();
    } catch (err) {
      notify("err", err instanceof ApiError ? err.message : String(err));
    }
  };

  return (
    <div className="space-y-6">
      <div className="grid gap-4 lg:grid-cols-2">
        <section className="flex items-center justify-between gap-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <div>
            <div className="flex items-center gap-2 text-sm font-semibold text-white">
              {safeLock ? <Lock className="h-4 w-4 text-amber-400" /> : <LockOpen className="h-4 w-4 text-emerald-400" />}
              Read-Only Safe Lock
            </div>
            <p className="mt-1 text-xs text-slate-400">
              Blocks configuration edits with HTTP 423 during peak traffic while keeping emergency kill switches and clean hangup unlocked.
            </p>
          </div>
          <button
            onClick={() => void toggleLock()}
            className={`shrink-0 rounded-lg px-4 py-2 text-xs font-semibold text-white ${safeLock ? "bg-emerald-600 hover:bg-emerald-500" : "bg-amber-600 hover:bg-amber-500"}`}
          >
            {safeLock ? "Unlock Edits" : "Enable Lock"}
          </button>
        </section>

        <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="mb-2 flex items-center gap-2 text-sm font-semibold text-white">
            <ShieldCheck className="h-4 w-4 text-sky-400" /> Process Diagnostics
          </div>
          {diag ? (
            <div className="grid grid-cols-2 gap-y-1 font-mono text-[11px] text-slate-300">
              <div>PID: {diag.pid}</div>
              <div>Uptime: {Math.floor(diag.uptime_seconds / 60)}m {diag.uptime_seconds % 60}s</div>
              <div>DB size: {(diag.db_bytes / 1024).toFixed(1)} KB</div>
              <div>config.yaml: {diag.config_read_only ? "read-only" : "writable"}</div>
              <div>Slots: {diag.routing_slot_range.start}+{diag.routing_slot_range.count}</div>
              <div>Auth: {diag.auth_required ? "enforced" : "off"}</div>
            </div>
          ) : (
            <div className="text-xs text-slate-500">Loading diagnostics...</div>
          )}
        </section>
      </div>

      <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-white">Immutable Audit Log ({total})</h2>
          <div className="flex gap-2">
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && void load()}
              placeholder="Filter action, target, note..."
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-white"
            />
            <button onClick={() => void load()} className="rounded-lg border border-slate-700 px-3 py-1 text-xs text-slate-200 hover:bg-slate-800">Refresh</button>
          </div>
        </div>
        <div className="space-y-2 text-xs">
          {items.length === 0 ? (
            <div className="py-6 text-center text-slate-500">No audit entries yet.</div>
          ) : (
            items.map((row) => {
              const open = expanded === row.id;
              return (
                <div key={row.id} className="rounded-xl border border-slate-800 bg-slate-950/60">
                  <button
                    type="button"
                    onClick={() => setExpanded(open ? "" : row.id)}
                    className="flex w-full flex-wrap items-center justify-between gap-2 px-3 py-2 text-left"
                  >
                    <div className="space-x-2">
                      <span className="font-mono text-emerald-300">{row.action}</span>
                      <span className="font-mono text-slate-300">{row.target_type}:{row.target_id}</span>
                      <span className="text-slate-500">by {row.actor}</span>
                    </div>
                    <span className="font-mono text-[10px] text-slate-500">{row.ts_utc}</span>
                  </button>
                  {open && (
                    <div className="grid gap-2 border-t border-slate-800 p-3 font-mono text-[10px] text-slate-300 sm:grid-cols-2">
                      <div>
                        <div className="mb-1 text-slate-500">BEFORE</div>
                        <pre className="max-h-48 overflow-auto rounded bg-slate-900 p-2">{JSON.stringify(row.before, null, 2)}</pre>
                      </div>
                      <div>
                        <div className="mb-1 text-slate-500">AFTER</div>
                        <pre className="max-h-48 overflow-auto rounded bg-slate-900 p-2">{JSON.stringify(row.after, null, 2)}</pre>
                      </div>
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </section>
    </div>
  );
}
