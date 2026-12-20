import { useEffect, useMemo, useState } from "react";
import { Command, Search } from "lucide-react";
import type { TabKey } from "../types";

export interface PaletteAction {
  id: string;
  group: string;
  label: string;
  run: () => void;
}

interface Props {
  open: boolean;
  onClose: () => void;
  onNavigate: (tab: TabKey) => void;
  extraActions?: PaletteAction[];
}

export function CommandPalette({ open, onClose, onNavigate, extraActions = [] }: Props) {
  const [query, setQuery] = useState("");

  useEffect(() => {
    if (open) setQuery("");
  }, [open]);

  const actions = useMemo<PaletteAction[]>(() => {
    const nav: PaletteAction[] = [
      { id: "nav-overview", group: "Navigate", label: "Overview & VMs", run: () => onNavigate("overview") },
      { id: "nav-calls", group: "Navigate", label: "Calls & Media", run: () => onNavigate("calls") },
      { id: "nav-schedule", group: "Navigate", label: "Schedule & Rules", run: () => onNavigate("schedule") },
      { id: "nav-apps", group: "Navigate", label: "Apps & Keys", run: () => onNavigate("apps") },
      { id: "nav-numbers", group: "Navigate", label: "Numbers & Trunks", run: () => onNavigate("numbers") },
      { id: "nav-logs", group: "Navigate", label: "Live Logs", run: () => onNavigate("logs") },
      { id: "nav-audit", group: "Navigate", label: "Audit & Safe Lock", run: () => onNavigate("audit") },
    ];
    return [...nav, ...extraActions];
  }, [onNavigate, extraActions]);

  const filtered = actions.filter((a) =>
    `${a.group} ${a.label}`.toLowerCase().includes(query.trim().toLowerCase())
  );

  if (!open) return null;
  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-slate-950/75 px-4 pt-24 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        className="w-full max-w-lg overflow-hidden rounded-2xl border border-slate-700 bg-slate-900 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 border-b border-slate-800 px-3 py-2.5">
          <Search className="h-4 w-4 text-slate-400" />
          <input
            autoFocus
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Jump to view or run quick action..."
            className="w-full bg-transparent text-sm text-white outline-none placeholder:text-slate-500"
          />
          <kbd className="inline-flex items-center gap-0.5 rounded border border-slate-700 bg-slate-950 px-1.5 py-0.5 text-[10px] text-slate-400">
            <Command className="h-2.5 w-2.5" />K
          </kbd>
        </div>
        <div className="max-h-72 overflow-y-auto p-2">
          {filtered.length === 0 ? (
            <div className="py-6 text-center text-xs text-slate-500">No matching commands.</div>
          ) : (
            filtered.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  item.run();
                  onClose();
                }}
                className="flex w-full items-center justify-between rounded-lg px-3 py-2 text-left text-xs text-slate-200 hover:bg-slate-800"
              >
                <span>{item.label}</span>
                <span className="text-[10px] uppercase tracking-wider text-slate-500">{item.group}</span>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
