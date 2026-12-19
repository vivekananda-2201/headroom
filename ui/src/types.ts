export type HolidayMode = "off_hours" | "full_shutdown";
export type ForceMode = null | "force_in_service" | "force_off_hours" | "force_full_shutdown";
export type CurrentMode = "in_service" | "warmup" | "off_hours" | "full_shutdown";

export interface HolidayEntry {
  date: string;
  name: string;
  mode: HolidayMode;
}

export interface RuntimePolicy {
  timezone: string;
  service_start: string;
  service_end: string;
  warmup_minutes_before: number;
  days_off: string[];
  days_off_mode: HolidayMode;
  block_outbound_on_holiday: boolean;
  holidays: HolidayEntry[];
  scaling: {
    manage_power: boolean;
    min_warm_nodes: number;
    off_hours_min_warm_nodes: number;
    reserved_inbound_slots: number;
    idle_minutes: number;
  };
  pacing: {
    vobiz_max_cps: number;
    vobiz_max_concurrent_calls: number;
  };
  force_mode: ForceMode;
  force_mode_expires_at: string | null;
}

export interface PolicyState {
  current_mode: CurrentMode;
  in_service: boolean;
  reason: string;
  active_holiday_name: string | null;
  effective_min_warm_nodes: number;
  manage_power: boolean;
  reserved_inbound_slots: number;
  idle_minutes: number;
  outbound_allowed: boolean;
  outbound_block_reason: string | null;
  next_transition_at_ist: string | null;
  schedule_label: string;
}

export interface NodeTelemetry {
  cpu_percent: number | null;
  ram_used_mb: number | null;
  ram_total_mb: number | null;
  disk_free_gb: number | null;
  load_1m: number | null;
  version?: string | null;
  sip_public_ip?: string | null;
  unified_active_calls?: number | null;
  source?: string;
}

export interface FleetNode {
  id: string;
  power_state: string;
  machine_type: string;
  provider_type: string;
  instance: string;
  zone: string;
  ready: boolean;
  schedulable: boolean;
  draining: boolean;
  admin_draining: boolean;
  node_draining: boolean;
  qualifying: boolean;
  boot_id: string | null;
  release?: string | null;
  verified_capacity: number;
  occupied_slots: number;
  free_slots: number;
  active_inbound?: number;
  active_outbound?: number;
  idle_since: string | null;
  cooldown_until: string | null;
  cooldown_remaining_seconds: number;
  unified_node_port: number | null;
  telemetry: NodeTelemetry | null;
}

export interface LeaseItem {
  lease_id: string;
  node_id: string;
  direction: "inbound" | "outbound";
  workload: string;
  external_id: string;
  state: string;
  created_at: string;
  expires_at: string;
}

export interface RoutingSlot {
  slot_number: string;
  state: "free" | "reserved" | "claimed";
  call_id: string | null;
  lease_id: string | null;
  node_id: string | null;
  expires_at: string | null;
}

export interface CallTurn {
  speaker?: string;
  label?: string;
  language?: string;
  text?: string;
  interrupted?: boolean;
  t?: number;
  d?: number;
  ttft_ms?: number;
}

export interface CallUsage {
  model: string;
  stt_audio_seconds: number;
  llm_input_tokens: number;
  llm_cached_tokens: number;
  llm_output_tokens: number;
  tts_characters: number;
  sip_minutes_billed: number;
  estimated_cost_inr: number;
  metrics?: Record<string, unknown>;
}

export interface CallRecord {
  call_id: string;
  app_id: string;
  tenant_id: string;
  external_call_id: string;
  direction: "inbound" | "outbound";
  status: string;
  from_number: string;
  to_number: string;
  node_id: string | null;
  lease_id: string | null;
  routing_slot: string | null;
  room_name: string | null;
  ist_date: string;
  language: string;
  outcome: string;
  failure_reason: string;
  extracted_data: Record<string, unknown>;
  turns: CallTurn[];
  has_recording: boolean;
  duration_seconds: number;
  avg_latency_ms: number | null;
  interrupted_turns: number;
  false_interrupts: number;
  answered_at: string | null;
  ended_at: string | null;
  created_at: string;
  usage: CallUsage | null;
}

export interface PlatformApp {
  app_id: string;
  name: string;
  api_key_prefix: string;
  rate_limit_cps: number;
  max_concurrent_calls: number;
  trai_enforce: boolean;
  active: boolean;
  default_complete_url: string;
}

export interface PlatformNumber {
  e164: string;
  app_id: string;
  label: string;
  direction: "inbound" | "outbound" | "both";
  daily_limit: number;
  calls_today: number;
  ist_date: string;
  vobiz_app_id: string;
  active: boolean;
}

export interface OutboxItem {
  id: string;
  app_id: string;
  call_id: string;
  event_type: string;
  target_url: string;
  status: "pending" | "dead" | "delivered";
  attempts: number;
  max_attempts: number;
  next_attempt_at: string;
  last_http_status: number | null;
  last_error: string;
  created_at: string;
}

export interface UsageSummary {
  total_calls?: number;
  total_minutes?: number;
  total_cost_inr?: number;
  estimated_cost_inr?: number;
  llm_input_tokens?: number;
  llm_cached_tokens?: number;
  llm_output_tokens?: number;
  stt_audio_seconds?: number;
  tts_characters?: number;
  by_kind?: Record<string, { count?: number; cost_inr?: number; estimated_cost_inr?: number }>;
  [key: string]: unknown;
}

export interface OverviewResponse {
  server_time_utc: string;
  ist_date: string;
  policy_state: PolicyState;
  policy: RuntimePolicy | null;
  pacer: {
    max_cps: number;
    max_concurrent: number;
    effective_inflight: number;
    recent_1s_starts: number;
  };
  fleet: {
    total_capacity: number;
    ready_nodes: number;
    active_inbound: number;
    active_outbound: number;
    provisional_inbound: number;
    provisional_outbound: number;
    available_inbound_headroom: number;
    available_outbound_slots: number;
    nodes_waking: number;
  };
  nodes: FleetNode[];
  leases: LeaseItem[];
  routing_slots: RoutingSlot[];
  calls: CallRecord[];
  apps: PlatformApp[];
  numbers: PlatformNumber[];
  usage_summary_today: UsageSummary;
  outbox: OutboxItem[];
}

export interface LogEntry {
  seq: number;
  ts: string;
  level: string;
  logger: string;
  message: string;
}
