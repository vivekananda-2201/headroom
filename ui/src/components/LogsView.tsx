import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Download, Pause, Play, RefreshCw, Search } from "lucide-react";
import { ApiError, api, streamPrimaryLogs } from "../lib/api";
import type { FleetNode, LogEntry } from "../types";

interface Props {
  nodes: FleetNode[];
  notify: (kind: "ok" | "warn" | "err", text: string) => void;
}

const LEVELS = ["ALL", "INFO", "WARNING", "ERROR"] as const;

export function LogsView({ nodes, notify }: Props) {
  const sources = useMemo(() => {
    const list: Array<{ id: string; label: string; kind: "primary" | "node"; nodeId?: string; service?: string }> = [
      { id: "primary", label: "Primary: headroom", kind: "primary" },
    ];
    for (const n of nodes) {
      for (const svc of ["headroom-node", "headroom-voice", "livekit-sip"]) {
        list.push({ id: `${n.id}:${svc}`, label: `${n.id}: ${svc}`, kind: "node", nodeId: n.id, service: svc });
      }
    }
    return list;
  }, [nodes]);

  const [sourceId, setSourceId] = useState<string>("primary");
  const [level, setLevel] = useState<string>("ALL");
  const [search, setSearch] = useState<string>("");
  const [paused, setPaused] = useState<boolean>(false);
  const [live, setLive] = useState<boolean>(true);
  const [autoScroll, setAutoScroll] = useState<boolean>(true);
  const [primaryEntries, setPrimaryEntries] = useState<LogEntry[]>([]);
  const [nodeLines, setNodeLines] = useState<string[]>([]);
  const [nodeError, setNodeError] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(false);
  const boxRef = useRef<HTMLDivElement | null>(null);

  const activeSource = sources.find((s) => s.id === sourceId) || sources[0];

  const loadNodeLogs = useCallback(async () => {
    if (!activeSource || activeSource.kind !== "node" || !activeSource.nodeId || !activeSource.service) return;
    setLoading(true);
    try {
      const res = await api.nodeLogs(activeSource.nodeId, activeSource.service, 250);
      setNodeLines(res.lines || []);
      setNodeError("");
    } catch (err) {
      setNodeLines([]);
      setNodeError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [activeSource]);

  useEffect(() => {
    if (activeSource.kind !== "primary") {
      void loadNodeLogs();
      if (!live || paused) return;
      const t = window.setInterval(() => void loadNodeLogs(), 3000);
      return () => window.clearInterval(t);
    }

    let cancelled = false;
    setLoading(true);
    void api
      .primaryLogs({ limit: 300, level, search })
      .then((res) => {
        if (!cancelled) setPrimaryEntries(res.logs || []);
      })
      .catch((err) => {
        if (!cancelled) notify("err", err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    if (!live || paused) {
      return () => {
        cancelled = true;
      };
    }

    const controller = new AbortController();
    void streamPrimaryLogs(
      { level, search },
      (entry) => {
        setPrimaryEntries((prev) => [...prev.slice(-999), entry]);
      },
      (err) => {
        if (!controller.signal.aborted) {
          notify("warn", `SSE stream interrupted: ${err.message}`);
        }
      },
      controller.signal
    );

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [activeSource, level, search, live, paused, loadNodeLogs, notify]);

  useEffect(() => {
    if (autoScroll && !paused && boxRef.current) {
      boxRef.current.scrollTop = boxRef.current.scrollHeight;
    }
  }, [primaryEntries, nodeLines, autoScroll, paused]);

  const displayedNodeLines = useMemo(() => {
    const q = search.trim().toLowerCase();
    return nodeLines.filter((line) => {
      if (level !== "ALL" && !line.toUpperCase().includes(level)) return false;
      if (q && !line.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [nodeLines, level, search]);

  const downloadSnapshot = () => {
    const content =
      activeSource.kind === "primary"
        ? primaryEntries.map((e) => `${e.ts} ${e.level} ${e.logger}: ${e.message}`).join("\n")
        : displayedNodeLines.join("\n");
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `headroom-${activeSource.id.replace(":", "-")}.log`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const levelColor = (lvl: string) => {
    const u = lvl.toUpperCase();
    if (u.includes("ERROR") || u.includes("CRIT")) return "text-rose-400";
    if (u.includes("WARN")) return "text-amber-300";
    return "text-emerald-400";
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2 rounded-2xl border border-slate-800 bg-slate-900/70 p-3">
        <select
          value={sourceId}
          onChange={(e) => setSourceId(e.target.value)}
          className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white"
        >
          {sources.map((s) => (
            <option key={s.id} value={s.id}>
              {s.label}
            </option>
          ))}
        </select>

        <div className="flex gap-1">
          {LEVELS.map((l) => (
            <button
              key={l}
              onClick={() => setLevel(l)}
              className={`rounded-md px-2 py-1 text-[11px] font-medium ${
                level === l ? "bg-slate-700 text-white" : "bg-slate-950 text-slate-400 hover:text-slate-200"
              }`}
            >
              {l}
            </button>
          ))}
        </div>

        <div className="relative min-w-44 flex-1">
          <Search className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5 text-slate-500" />
          <input
            type="text"
            placeholder="Filter logs..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 py-1.5 pr-2.5 pl-8 text-xs text-white outline-none focus:border-slate-500"
          />
        </div>

        <button
          onClick={() => setPaused((p) => !p)}
          className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
        >
          {paused ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
          {paused ? "Resume" : "Pause"}
        </button>

        <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-300">
          <input type="checkbox" checked={live} onChange={(e) => setLive(e.target.checked)} />
          {activeSource.kind === "primary" ? "SSE live" : "Auto-refresh"}
        </label>
        <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-300">
          <input type="checkbox" checked={autoScroll} onChange={(e) => setAutoScroll(e.target.checked)} />
          Tail
        </label>
        {activeSource.kind === "node" && (
          <button
            onClick={() => void loadNodeLogs()}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        )}
        <button
          onClick={downloadSnapshot}
          className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
        >
          <Download className="h-3.5 w-3.5" />
          .log
        </button>
      </div>

      <div
        ref={boxRef}
        className="h-[62vh] overflow-auto rounded-2xl border border-slate-800 bg-slate-950 p-4 font-mono text-[11.5px] leading-relaxed"
      >
        {activeSource.kind === "node" && nodeError ? (
          <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-4 text-xs text-amber-200">
            {nodeError}
          </div>
        ) : activeSource.kind === "primary" ? (
          primaryEntries.length === 0 ? (
            <div className="text-slate-500">{loading ? "Loading logs..." : "No matching log entries in buffer."}</div>
          ) : (
            primaryEntries.map((entry) => (
              <div key={entry.seq} className="whitespace-pre-wrap break-words border-b border-slate-900/80 py-0.5">
                <span className="text-slate-500">{entry.ts.replace("T", " ").slice(0, 19)}</span>{" "}
                <span className={`font-semibold ${levelColor(entry.level)}`}>{entry.level.padEnd(7)}</span>{" "}
                <span className="text-sky-400/90">{entry.logger}</span>{" "}
                <span className="text-slate-200">{entry.message}</span>
              </div>
            ))
          )
        ) : displayedNodeLines.length === 0 ? (
          <div className="text-slate-500">{loading ? "Fetching remote logs..." : "No matching log lines."}</div>
        ) : (
          displayedNodeLines.map((line, i) => (
            <div key={i} className="whitespace-pre-wrap break-words border-b border-slate-900/80 py-0.5 text-slate-200">
              {line}
            </div>
          ))
        )}
      </div>
    </div>
  );
}
