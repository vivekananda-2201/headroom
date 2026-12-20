export type HolidayMode = "off_hours" | "full_shutdown";
export type MaintenanceMode = "drain_only" | "off_hours" | "full_shutdown";
export type ForceMode = null | "force_in_service" | "force_off_hours" | "force_full_shutdown";
export type CurrentMode = "in_service" | "warmup" | "off_hours" | "full_shutdown";
export type CallerIdStrategy = "least_used" | "round_robin" | "sticky_tenant";
export type BudgetMode = "warn" | "block";

export interface HolidayEntry {
  date: string;
  name: string;
  mode: HolidayMode;
}

export interface MaintenanceWindow {
  id: string;
  label: string;
  start_iso: string;
  end_iso: string;
  mode: MaintenanceMode;
}

export interface KillSwitches {
  pause_outbound: boolean;
  pause_inbound: boolean;
  maintenance_message: string;
}

export interface VobizXmlConfig {
  language: string;
  off_hours_message: string;
  full_capacity_message: string;
  unconfigured_message: string;
  maintenance_message: string;
}

export interface GovernanceConfig {
  read_only_safe_lock: boolean;
  global_daily_budget_inr: number | null;
  global_monthly_budget_inr: number | null;
  budget_mode: BudgetMode;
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
  maintenance_windows: MaintenanceWindow[];
  kill_switches: KillSwitches;
  vobiz_xml: VobizXmlConfig;
  governance: GovernanceConfig;
  scaling: {
    manage_power: boolean;
    min_warm_nodes: number;
    off_hours_min_warm_nodes: number;
    reserved_inbound_slots: number;
    idle_minutes: number;
    allow_off_hours_wake: boolean;
    cooldown_minutes: number;
    boot_timeout_seconds: number;
    tick_seconds: number;
    request_timeout_seconds: number;
    default_lease_ttl_seconds: number;
    default_provisional_ttl_seconds: number;
    max_lease_lifetime_seconds: number;
    retry_after_seconds: number;
  };
  pacing: {
    vobiz_max_cps: number;
    vobiz_max_concurrent_calls: number;
    default_max_call_seconds: number;
    outbound_ringing_timeout_seconds: number;
    inbound_reserved_cps: number;
    caller_id_strategy: CallerIdStrategy;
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

export interface NodeOverride {
  node_id: string;
  cordoned: boolean;
  requested_cap: number | null;
  prewarm_at: number | null;
  emergency_at: number | null;
  sip_public_ip: string | null;
  manual_verified_capacity: number | null;
  manual_capacity_note: string;
  updated_at?: string;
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
  override: NodeOverride | null;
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
  allowed_webhook_hosts: string[];
  rate_limit_cps: number;
  max_concurrent_calls: number;
  trai_enforce: boolean;
  active: boolean;
  default_complete_url: string;
  max_call_seconds: number | null;
  allowed_directions: "inbound" | "outbound" | "both";
  monthly_budget_inr: number | null;
  budget_mode: BudgetMode;
  default_llm_model: string;
}

export interface PlatformNumber {
  e164: string;
  app_id: string;
  label: string;
  direction: "inbound" | "outbound" | "both";
  daily_limit: number;
  calls_today: number;
  raw_calls_today?: number;
  reset_offset?: number;
  ist_date: string;
  context_webhook_url: string;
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

export interface GlobalDncItem {
  e164: string;
  reason: string;
  added_by: string;
  expires_at: string | null;
  created_at: string;
}

export interface TestAllowlistItem {
  e164: string;
  label: string;
  app_id: string | null;
  max_calls_per_hour: number;
  expires_at: string;
  added_by: string;
  created_at: string;
}

export interface AuditLogItem {
  id: string;
  ts_utc: string;
  actor: string;
  action: string;
  target_type: string;
  target_id: string;
  before: unknown;
  after: unknown;
  note: string;
  status: string;
}

export interface NodeTrunksResponse {
  ok: boolean;
  node_id: string;
  inbound: Array<{ id: string; name: string; numbers: string[]; krisp_enabled: boolean }>;
  outbound: Array<{ id: string; name: string; address: string; numbers: string[]; auth_username: string; has_password: boolean; password_len: number }>;
  dispatch_rules: Array<{ id: string; name: string; trunk_ids: string[]; agents: string[] }>;
}

export interface UsageSummary {
  totals?: {
    events?: number;
    duration_seconds?: number;
    stt_audio_seconds?: number;
    llm_input_tokens?: number;
    llm_cached_tokens?: number;
    llm_output_tokens?: number;
    tts_characters?: number;
    sip_minutes_billed?: number;
    estimated_cost_inr?: number;
  };
  buckets?: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface DiagnosticsResponse {
  uptime_seconds: number;
  pid: number;
  config_read_only: boolean;
  store_backend: string;
  db_bytes: number;
  routing_slot_range: { start: number; count: number };
  running: boolean;
  is_leader: boolean;
  auth_required: boolean;
  safe_lock: boolean;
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
  routing_slot_range: { start: number; count: number };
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
  dnc_global: GlobalDncItem[];
  test_allowlist: TestAllowlistItem[];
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

export type TabKey = "overview" | "calls" | "schedule" | "apps" | "numbers" | "logs" | "audit";
