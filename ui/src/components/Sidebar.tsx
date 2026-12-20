import {
  Activity,
  AppWindow,
  CalendarClock,
  ClipboardList,
  PhoneCall,
  ScrollText,
  Server,
} from "lucide-react";
import type { TabKey } from "../types";

interface Props {
  active: TabKey;
  onSelect: (tab: TabKey) => void;
  open: boolean;
  onClose: () => void;
  outboxCount: number;
  activeCallsCount: number;
}

const GROUPS: Array<{
  title: string;
  items: Array<{ key: TabKey; label: string; icon: React.ReactNode }>;
}> = [
  {
    title: "Monitor",
    items: [
      { key: "overview", label: "Overview & VMs", icon: <Server className="h-4 w-4" /> },
      { key: "calls", label: "Calls & Media", icon: <Activity className="h-4 w-4" /> },
    ],
  },
  {
    title: "Operations",
    items: [
      { key: "schedule", label: "Schedule & Rules", icon: <CalendarClock className="h-4 w-4" /> },
      { key: "apps", label: "Apps & Keys", icon: <AppWindow className="h-4 w-4" /> },
      { key: "numbers", label: "Numbers & Trunks", icon: <PhoneCall className="h-4 w-4" /> },
    ],
  },
  {
    title: "Governance",
    items: [
      { key: "logs", label: "Live Logs", icon: <ScrollText className="h-4 w-4" /> },
      { key: "audit", label: "Audit & Safe Lock", icon: <ClipboardList className="h-4 w-4" /> },
    ],
  },
];

export function Sidebar({ active, onSelect, open, onClose, outboxCount, activeCallsCount }: Props) {
  return (
    <>
      {open && (
        <div
          className="fixed inset-0 z-30 bg-slate-950/70 backdrop-blur-sm lg:hidden"
          onClick={onClose}
        />
      )}
      <aside
        className={`fixed inset-y-0 left-0 z-40 w-60 shrink-0 border-r border-slate-800/80 bg-slate-950/95 px-3 py-4 transition-transform lg:sticky lg:top-14 lg:h-[calc(100vh-3.5rem)] lg:translate-x-0 ${
          open ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <nav className="space-y-5">
          {GROUPS.map((group) => (
            <div key={group.title} className="space-y-1">
              <div className="px-2.5 text-[10px] font-semibold uppercase tracking-widest text-slate-500">
                {group.title}
              </div>
              {group.items.map((item) => {
                const isActive = active === item.key;
                return (
                  <button
                    key={item.key}
                    type="button"
                    onClick={() => {
                      onSelect(item.key);
                      onClose();
                    }}
                    className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-xs font-medium transition ${
                      isActive
                        ? "bg-emerald-500/15 text-emerald-200 ring-1 ring-emerald-500/30"
                        : "text-slate-400 hover:bg-slate-900 hover:text-slate-100"
                    }`}
                  >
                    <span className="inline-flex items-center gap-2.5">
                      {item.icon}
                      {item.label}
                    </span>
                    {item.key === "calls" && (outboxCount > 0 || activeCallsCount > 0) && (
                      <span className="rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                        {activeCallsCount > 0 ? `${activeCallsCount} live` : outboxCount}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          ))}
        </nav>
      </aside>
    </>
  );
}
