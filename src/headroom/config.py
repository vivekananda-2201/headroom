"""Fleet configuration loader, validation, fingerprinting, and atomic YAML writeback."""

from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from ruamel.yaml import YAML

from .power import ProviderSpec, validate_provider_spec
from .schedule import Schedule

_NODE_ID_RE = re.compile(r"^[a-z0-9-]+$")
_HOST_RE = re.compile(r"^[a-zA-Z0-9.-]+$")


def _require_int(raw: dict[str, Any], key: str, default: int | None = None, *, minimum: int = 1) -> int | None:
    value = raw.get(key, default)
    if value is None:
        return None
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid integer for '{key}' (must be >= {minimum})")
    return value


def _require_number(raw: dict[str, Any], key: str, default: float, *, minimum: float = 0.0, exclusive_min: bool = False) -> float:
    value = raw.get(key, default)
    if type(value) not in (int, float) or type(value) is bool:
        raise ValueError(f"Invalid number for '{key}'")
    num = float(value)
    if not math.isfinite(num) or ((num <= minimum) if exclusive_min else (num < minimum)):
        raise ValueError(f"Invalid range for '{key}'")
    return num


def _require_unit_fraction(
    raw: dict[str, Any],
    key: str,
    default: float | None = None,
    *,
    optional: bool = False,
) -> float | None:
    """Validate an open-closed fraction in (0.0, 1.0], optionally allowing null/omitted."""
    if optional and raw.get(key) is None:
        return None
    fallback = 0.0 if default is None else default
    value = _require_number(raw, key, fallback, minimum=0.0, exclusive_min=True)
    if value > 1.0:
        raise ValueError(f"qualification.{key} must be <= 1.0")
    return value


def _require_bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"'{key}' must be true or false")
    return value


def _resolve_path(base_dir: Path, value: str | None) -> Path | None:
    if value is None:
        return None
    path = Path(str(value))
    return path if path.is_absolute() else (base_dir / path)


@dataclass(frozen=True)
class TlsConfig:
    cert_file: Path | None
    key_file: Path | None


@dataclass(frozen=True)
class AuthConfig:
    require_auth: bool
    admin_token_env: str | None
    workload_token_envs: dict[str, str]


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int
    status_path: str
    tick_seconds: float
    request_timeout_seconds: float
    manage_power: bool
    tls: TlsConfig
    auth: AuthConfig


@dataclass(frozen=True)
class StoreConfig:
    backend: str
    sqlite_path: str
    postgres_dsn_env: str
    advisory_lock_name: str


@dataclass(frozen=True)
class ScalingConfig:
    min_warm_nodes: int
    off_hours_min_warm_nodes: int
    reserved_inbound_slots: int
    allow_off_hours_wake: bool
    default_lease_ttl_seconds: int
    default_provisional_ttl_seconds: int
    max_lease_lifetime_seconds: int
    retry_after_seconds: int
    idle_minutes: int
    cooldown_minutes: int
    boot_timeout_seconds: int


@dataclass(frozen=True)
class QualificationConfig:
    discovery_ceiling: int
    setup_timeout_seconds: int
    duration_seconds: int
    required_media_passes: int
    p95_reply_ms: float
    max_cpu_fraction: float
    max_memory_fraction: float
    auto_qualify: bool
    writeback_to_config: bool
    runner: tuple[str, ...]
    report_dir: Path
    inter_probe_delay_seconds: float = 15.0
    max_admission_cpu_fraction: float | None = None
    max_admission_memory_fraction: float | None = None

    def criteria_dict(self) -> dict[str, Any]:
        """Return qualification pass/fail bounds included in the node fingerprint."""
        criteria: dict[str, Any] = {
            "discovery_ceiling": self.discovery_ceiling,
            "setup_timeout_seconds": self.setup_timeout_seconds,
            "duration_seconds": self.duration_seconds,
            "required_media_passes": self.required_media_passes,
            "p95_reply_ms": self.p95_reply_ms,
            "max_cpu_fraction": self.max_cpu_fraction,
            "max_memory_fraction": self.max_memory_fraction,
            "runner": list(self.runner),
        }
        if self.max_admission_cpu_fraction is not None:
            criteria["max_admission_cpu_fraction"] = self.max_admission_cpu_fraction
        if self.max_admission_memory_fraction is not None:
            criteria["max_admission_memory_fraction"] = self.max_admission_memory_fraction
        return criteria


@dataclass(frozen=True)
class PlatformConfig:
    enabled: bool = True
    public_base_url: str = ""
    recordings_dir: Path = Path("./data/recordings")
    gcs_bucket_env: str = "GCS_RECORDINGS_BUCKET"
    worker_token_env: str = "HEADROOM_WORKER_TOKEN"
    recording_url_ttl_seconds: int = 3600
    webhook_timeout_seconds: float = 8.0
    inbound_context_timeout_seconds: float = 3.0
    routing_slot_start: int = 770001
    routing_slot_count: int = 30
    routing_slot_ttl_seconds: int = 30
    default_max_call_seconds: int = 600
    trai_window_start: str = "08:00"
    trai_window_end: str = "19:00"
    outbox_batch_size: int = 20


@dataclass(frozen=True)
class TelephonyConfig:
    vobiz_max_cps: float = 1.0
    vobiz_max_concurrent_calls: int = 3
    vobiz_webhook_token_env: str = "VOBIZ_WEBHOOK_TOKEN"
    vobiz_default_sip_port: int = 5060
    trai_override_env: str = "HEADROOM_ALLOW_OFF_HOURS_OUTBOUND"


@dataclass(frozen=True)
class AiConfig:
    openai_api_key_env: str = "OPENAI_API_KEY"
    openai_base_url: str = "https://api.openai.com/v1"
    default_studio_model: str = "gpt-6-luna"
    default_analyzer_model: str = "gpt-6-luna"
    request_timeout_seconds: float = 45.0


@dataclass(frozen=True)
class PricingConfig:
    usd_to_inr: float = 85.0
    llm_input_per_1m_usd: float = 0.40
    llm_cached_per_1m_usd: float = 0.10
    llm_output_per_1m_usd: float = 1.60
    stt_per_min_usd: float = 0.006
    tts_per_10k_chars_usd: float = 0.195
    vobiz_sip_per_min_inr: float = 0.38


@dataclass(frozen=True)
class NodeConfig:
    id: str
    host: str
    port: int
    scheme: str
    dispatch_url: str | None
    ca_file_env: str | None
    token_env: str | None
    requested: int | None
    verified_concurrency: int | None
    verified_fingerprint: str | None
    prewarm_at: int | None
    emergency_at: int | None
    test_endpoint: str | None
    provider: ProviderSpec
    unified_node_port: int | None = None
    unified_node_scheme: str | None = None
    unified_node_token_env: str | None = None
    unified_node_ca_file_env: str | None = None
    sip_public_ip: str | None = None
    test_token_env: str | None = None
    test_ca_file_env: str | None = None

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def unified_url(self) -> str:
        scheme = self.unified_node_scheme or self.scheme
        port = self.unified_node_port if self.unified_node_port is not None else self.port
        return f"{scheme}://{self.host}:{port}"

    @property
    def unified_token_env(self) -> str | None:
        return self.unified_node_token_env or self.token_env

    @property
    def unified_ca_file_env(self) -> str | None:
        return self.unified_node_ca_file_env or self.ca_file_env

    @property
    def effective_test_token_env(self) -> str | None:
        return self.test_token_env or self.token_env

    @property
    def effective_test_ca_file_env(self) -> str | None:
        return self.test_ca_file_env or self.ca_file_env

    @property
    def lease_url(self) -> str:
        return self.dispatch_url or self.url

    def identity(self) -> list[Any]:
        # Intentionally excludes unified_node_* and sip_public_ip so adding unified
        # dispatch settings never invalidates already-qualified node fingerprints.
        return [
            self.id,
            list(self.provider.identity),
            self.url,
            self.requested,
            self.test_endpoint,
        ]

    def identity_hash(self) -> str:
        encoded = json.dumps(self.identity(), sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def thresholds(self, capacity: int) -> tuple[int, int]:
        if capacity <= 0:
            return 0, 0
        normal = self.prewarm_at if self.prewarm_at is not None else max(1, capacity * 11 // 15)
        urgent = self.emergency_at if self.emergency_at is not None else max(1, capacity - 1)
        bounded_normal = min(max(1, normal), capacity)
        bounded_urgent = min(max(bounded_normal, urgent), capacity)
        return bounded_normal, bounded_urgent


def _parse_server(raw: dict[str, Any], base_dir: Path) -> ServerConfig:
    host = str(raw.get("host", "127.0.0.1")).strip()
    if not host:
        raise ValueError("server.host must be non-empty")
    port = _require_int(raw, "port", 8090, minimum=1)
    assert port is not None
    if port > 65535:
        raise ValueError("server.port must be <= 65535")
    status_path = str(raw.get("status_path", "/health")).strip()
    if not status_path.startswith("/"):
        raise ValueError("server.status_path must start with '/'")

    tls_raw = raw.get("tls") or {}
    if not isinstance(tls_raw, dict):
        raise ValueError("server.tls must be a mapping")
    cert_file = _resolve_path(base_dir, tls_raw.get("cert_file"))
    key_file = _resolve_path(base_dir, tls_raw.get("key_file"))
    if (cert_file is None) != (key_file is None):
        raise ValueError("server.tls.cert_file and server.tls.key_file must both be set or both null")

    auth_raw = raw.get("auth") or {}
    if not isinstance(auth_raw, dict):
        raise ValueError("server.auth must be a mapping")
    require_auth = _require_bool(auth_raw, "require_auth", True)
    admin_env = auth_raw.get("admin_token_env", "HEADROOM_ADMIN_TOKEN")
    if admin_env is not None and (not isinstance(admin_env, str) or not admin_env.strip()):
        raise ValueError("server.auth.admin_token_env must be a non-empty string or null")
    workload_envs_raw = auth_raw.get("workload_token_envs") or {}
    if not isinstance(workload_envs_raw, dict):
        raise ValueError("server.auth.workload_token_envs must be a mapping")
    workload_token_envs: dict[str, str] = {}
    for workload, env_var in workload_envs_raw.items():
        if not isinstance(workload, str) or not workload.strip() or not isinstance(env_var, str) or not env_var.strip():
            raise ValueError("server.auth.workload_token_envs entries must map non-empty workload -> env var name")
        workload_token_envs[workload.strip()] = env_var.strip()

    return ServerConfig(
        host=host,
        port=port,
        status_path=status_path,
        tick_seconds=_require_number(raw, "tick_seconds", 2.0, minimum=0.0, exclusive_min=True),
        request_timeout_seconds=_require_number(raw, "request_timeout_seconds", 5.0, minimum=0.0, exclusive_min=True),
        manage_power=_require_bool(raw, "manage_power", False),
        tls=TlsConfig(cert_file=cert_file, key_file=key_file),
        auth=AuthConfig(
            require_auth=require_auth,
            admin_token_env=admin_env.strip() if isinstance(admin_env, str) else None,
            workload_token_envs=workload_token_envs,
        ),
    )


def _parse_store(raw: dict[str, Any], base_dir: Path) -> StoreConfig:
    backend = str(raw.get("backend", "sqlite")).strip().lower()
    if backend not in {"sqlite", "postgres"}:
        raise ValueError("store.backend must be 'sqlite' or 'postgres'")
    sqlite_raw = str(raw.get("sqlite_path", "./data/headroom.db")).strip()
    if sqlite_raw != ":memory:":
        sqlite_path = str(_resolve_path(base_dir, sqlite_raw))
    else:
        sqlite_path = ":memory:"
    postgres_dsn_env = str(raw.get("postgres_dsn_env", "HEADROOM_DATABASE_URL")).strip()
    lock_name = str(raw.get("advisory_lock_name", "headroom-orchestrator")).strip()
    if not postgres_dsn_env or not lock_name:
        raise ValueError("store.postgres_dsn_env and store.advisory_lock_name must be non-empty")
    return StoreConfig(
        backend=backend,
        sqlite_path=sqlite_path,
        postgres_dsn_env=postgres_dsn_env,
        advisory_lock_name=lock_name,
    )


def _parse_scaling(raw: dict[str, Any], node_count: int) -> ScalingConfig:
    min_warm = _require_int(raw, "min_warm_nodes", 1, minimum=0)
    off_warm = _require_int(raw, "off_hours_min_warm_nodes", 0, minimum=0)
    reserved = _require_int(raw, "reserved_inbound_slots", 2, minimum=0)
    default_ttl = _require_int(raw, "default_lease_ttl_seconds", 600, minimum=1)
    provisional_ttl = _require_int(raw, "default_provisional_ttl_seconds", 25, minimum=1)
    max_life = _require_int(raw, "max_lease_lifetime_seconds", 3600, minimum=1)
    retry_after = _require_int(raw, "retry_after_seconds", 15, minimum=1)
    idle_minutes = _require_int(raw, "idle_minutes", 20, minimum=1)
    cooldown_minutes = _require_int(raw, "cooldown_minutes", 10, minimum=1)
    boot_timeout = _require_int(raw, "boot_timeout_seconds", 150, minimum=1)
    assert (
        min_warm is not None
        and off_warm is not None
        and reserved is not None
        and default_ttl is not None
        and provisional_ttl is not None
        and max_life is not None
        and retry_after is not None
        and idle_minutes is not None
        and cooldown_minutes is not None
        and boot_timeout is not None
    )
    if min_warm > node_count or off_warm > node_count:
        raise ValueError("scaling.min_warm_nodes and off_hours_min_warm_nodes cannot exceed configured nodes")
    if max_life < default_ttl:
        raise ValueError("scaling.max_lease_lifetime_seconds must be >= default_lease_ttl_seconds")
    return ScalingConfig(
        min_warm_nodes=min_warm,
        off_hours_min_warm_nodes=off_warm,
        reserved_inbound_slots=reserved,
        allow_off_hours_wake=_require_bool(raw, "allow_off_hours_wake", True),
        default_lease_ttl_seconds=default_ttl,
        default_provisional_ttl_seconds=provisional_ttl,
        max_lease_lifetime_seconds=max_life,
        retry_after_seconds=retry_after,
        idle_minutes=idle_minutes,
        cooldown_minutes=cooldown_minutes,
        boot_timeout_seconds=boot_timeout,
    )


def _parse_qualification(raw: dict[str, Any], base_dir: Path) -> QualificationConfig:
    discovery_ceiling = _require_int(raw, "discovery_ceiling", 15, minimum=1)
    setup_timeout = _require_int(raw, "setup_timeout_seconds", 35, minimum=1)
    duration_seconds = _require_int(raw, "duration_seconds", 60, minimum=1)
    required_media_passes = _require_int(raw, "required_media_passes", 2, minimum=1)
    assert (
        discovery_ceiling is not None
        and setup_timeout is not None
        and duration_seconds is not None
        and required_media_passes is not None
    )
    p95_reply_ms = _require_number(raw, "p95_reply_ms", 3000.0, minimum=0.0, exclusive_min=True)
    max_cpu = _require_unit_fraction(raw, "max_cpu_fraction", 0.80)
    max_mem = _require_unit_fraction(raw, "max_memory_fraction", 0.80)
    assert max_cpu is not None and max_mem is not None
    inter_probe_delay = _require_number(raw, "inter_probe_delay_seconds", 15.0, minimum=0.0, exclusive_min=False)
    max_admission_cpu = _require_unit_fraction(raw, "max_admission_cpu_fraction", optional=True)
    max_admission_mem = _require_unit_fraction(raw, "max_admission_memory_fraction", optional=True)
    runner_raw = raw.get("runner")
    if not isinstance(runner_raw, list) or not runner_raw or not all(isinstance(s, str) and s for s in runner_raw):
        raise ValueError("qualification.runner must be a non-empty executable argument list")
    report_dir = _resolve_path(base_dir, str(raw.get("report_dir", "./data/qualification-reports")))
    assert report_dir is not None
    return QualificationConfig(
        discovery_ceiling=discovery_ceiling,
        setup_timeout_seconds=setup_timeout,
        duration_seconds=duration_seconds,
        required_media_passes=required_media_passes,
        p95_reply_ms=p95_reply_ms,
        max_cpu_fraction=max_cpu,
        max_memory_fraction=max_mem,
        auto_qualify=_require_bool(raw, "auto_qualify", True),
        writeback_to_config=_require_bool(raw, "writeback_to_config", False),
        runner=tuple(runner_raw),
        report_dir=report_dir,
        inter_probe_delay_seconds=inter_probe_delay,
        max_admission_cpu_fraction=max_admission_cpu,
        max_admission_memory_fraction=max_admission_mem,
    )


def _parse_nodes(raw_nodes: Any) -> tuple[NodeConfig, ...]:
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError("At least one node must be configured under 'nodes'")
    nodes: list[NodeConfig] = []
    seen_ids: set[str] = set()
    seen_providers: set[tuple[Any, ...]] = set()
    for row in raw_nodes:
        if not isinstance(row, dict):
            raise ValueError("Each node entry must be a mapping")
        node_id = str(row.get("id", "")).strip()
        if not _NODE_ID_RE.fullmatch(node_id):
            raise ValueError(f"Invalid node id {node_id!r}; use lowercase letters, digits, and '-'")
        if node_id in seen_ids:
            raise ValueError(f"Duplicate node id {node_id!r}")
        seen_ids.add(node_id)

        host = str(row.get("host", "")).strip()
        if not _HOST_RE.fullmatch(host):
            raise ValueError(f"Node '{node_id}' has invalid host {host!r}")
        port = _require_int(row, "port", 5091, minimum=1)
        assert port is not None
        if port > 65535:
            raise ValueError(f"Node '{node_id}' port must be <= 65535")
        scheme = str(row.get("scheme", "https")).strip().lower()
        if scheme not in {"http", "https"}:
            raise ValueError(f"Node '{node_id}' scheme must be 'http' or 'https'")

        dispatch_url = row.get("dispatch_url")
        if dispatch_url is not None:
            dispatch_url = str(dispatch_url).strip()
            if not dispatch_url.startswith(("http://", "https://")):
                raise ValueError(f"Node '{node_id}' dispatch_url must start with http:// or https://")

        test_endpoint = row.get("test_endpoint")
        if test_endpoint is not None:
            test_endpoint = str(test_endpoint).strip()
            if not test_endpoint.startswith(("http://", "https://")):
                raise ValueError(f"Node '{node_id}' test_endpoint must start with http:// or https://")

        token_env = row.get("token_env")
        if token_env is not None:
            token_env = str(token_env).strip() or None
        ca_file_env = row.get("ca_file_env")
        if ca_file_env is not None:
            ca_file_env = str(ca_file_env).strip() or None

        unified_port = _require_int(row, "unified_node_port", None, minimum=1)
        if unified_port is not None and unified_port > 65535:
            raise ValueError(f"Node '{node_id}' unified_node_port must be <= 65535")
        unified_scheme_raw = row.get("unified_node_scheme")
        unified_scheme = str(unified_scheme_raw).strip().lower() if unified_scheme_raw else None
        if unified_scheme is not None and unified_scheme not in {"http", "https"}:
            raise ValueError(f"Node '{node_id}' unified_node_scheme must be 'http' or 'https'")
        unified_token_env = str(row["unified_node_token_env"]).strip() if row.get("unified_node_token_env") else None
        unified_ca_file_env = str(row["unified_node_ca_file_env"]).strip() if row.get("unified_node_ca_file_env") else None
        sip_public_ip = str(row["sip_public_ip"]).strip() if row.get("sip_public_ip") else None
        test_token_env = str(row["test_token_env"]).strip() if row.get("test_token_env") else None
        test_ca_file_env = str(row["test_ca_file_env"]).strip() if row.get("test_ca_file_env") else None

        provider = validate_provider_spec(node_id, row.get("provider"))
        if provider.identity in seen_providers:
            raise ValueError(f"Duplicate provider target detected on node '{node_id}'")
        seen_providers.add(provider.identity)

        nodes.append(
            NodeConfig(
                id=node_id,
                host=host,
                port=port,
                scheme=scheme,
                dispatch_url=dispatch_url,
                ca_file_env=ca_file_env,
                token_env=token_env,
                requested=_require_int(row, "max_concurrent_calls", None, minimum=1),
                verified_concurrency=_require_int(row, "verified_concurrency", None, minimum=0),
                verified_fingerprint=row.get("verified_fingerprint"),
                prewarm_at=_require_int(row, "prewarm_at", None, minimum=1),
                emergency_at=_require_int(row, "emergency_at", None, minimum=1),
                test_endpoint=test_endpoint,
                provider=provider,
                unified_node_port=unified_port,
                unified_node_scheme=unified_scheme,
                unified_node_token_env=unified_token_env,
                unified_node_ca_file_env=unified_ca_file_env,
                sip_public_ip=sip_public_ip,
                test_token_env=test_token_env,
                test_ca_file_env=test_ca_file_env,
            )
        )
    return tuple(nodes)


def _parse_platform(raw: dict[str, Any], base_dir: Path) -> PlatformConfig:
    rec_dir = _resolve_path(base_dir, str(raw.get("recordings_dir", "./data/recordings")))
    assert rec_dir is not None
    return PlatformConfig(
        enabled=_require_bool(raw, "enabled", True),
        public_base_url=str(raw.get("public_base_url") or "").strip().rstrip("/"),
        recordings_dir=rec_dir,
        gcs_bucket_env=str(raw.get("gcs_bucket_env", "GCS_RECORDINGS_BUCKET")).strip() or "GCS_RECORDINGS_BUCKET",
        worker_token_env=str(raw.get("worker_token_env", "HEADROOM_WORKER_TOKEN")).strip() or "HEADROOM_WORKER_TOKEN",
        recording_url_ttl_seconds=int(_require_int(raw, "recording_url_ttl_seconds", 3600, minimum=60) or 3600),
        webhook_timeout_seconds=_require_number(raw, "webhook_timeout_seconds", 8.0, minimum=0.5, exclusive_min=False),
        inbound_context_timeout_seconds=_require_number(
            raw, "inbound_context_timeout_seconds", 3.0, minimum=0.5, exclusive_min=False
        ),
        routing_slot_start=int(_require_int(raw, "routing_slot_start", 770001, minimum=1000) or 770001),
        routing_slot_count=int(_require_int(raw, "routing_slot_count", 30, minimum=1) or 30),
        routing_slot_ttl_seconds=int(_require_int(raw, "routing_slot_ttl_seconds", 30, minimum=5) or 30),
        default_max_call_seconds=int(_require_int(raw, "default_max_call_seconds", 600, minimum=30) or 600),
        trai_window_start=str(raw.get("trai_window_start", "08:00")).strip(),
        trai_window_end=str(raw.get("trai_window_end", "19:00")).strip(),
        outbox_batch_size=int(_require_int(raw, "outbox_batch_size", 20, minimum=1) or 20),
    )


def _parse_telephony(raw: dict[str, Any]) -> TelephonyConfig:
    return TelephonyConfig(
        vobiz_max_cps=_require_number(raw, "vobiz_max_cps", 1.0, minimum=0.1, exclusive_min=False),
        vobiz_max_concurrent_calls=int(_require_int(raw, "vobiz_max_concurrent_calls", 3, minimum=1) or 3),
        vobiz_webhook_token_env=str(raw.get("vobiz_webhook_token_env", "VOBIZ_WEBHOOK_TOKEN")).strip()
        or "VOBIZ_WEBHOOK_TOKEN",
        vobiz_default_sip_port=int(_require_int(raw, "vobiz_default_sip_port", 5060, minimum=1) or 5060),
        trai_override_env=str(raw.get("trai_override_env", "HEADROOM_ALLOW_OFF_HOURS_OUTBOUND")).strip()
        or "HEADROOM_ALLOW_OFF_HOURS_OUTBOUND",
    )


def _parse_ai(raw: dict[str, Any]) -> AiConfig:
    return AiConfig(
        openai_api_key_env=str(raw.get("openai_api_key_env", "OPENAI_API_KEY")).strip() or "OPENAI_API_KEY",
        openai_base_url=str(raw.get("openai_base_url", "https://api.openai.com/v1")).strip().rstrip("/"),
        default_studio_model=str(raw.get("default_studio_model", "gpt-6-luna")).strip() or "gpt-6-luna",
        default_analyzer_model=str(raw.get("default_analyzer_model", "gpt-6-luna")).strip() or "gpt-6-luna",
        request_timeout_seconds=_require_number(raw, "request_timeout_seconds", 45.0, minimum=1.0, exclusive_min=False),
    )


def _parse_pricing(raw: dict[str, Any]) -> PricingConfig:
    return PricingConfig(
        usd_to_inr=_require_number(raw, "usd_to_inr", 85.0, minimum=1.0, exclusive_min=False),
        llm_input_per_1m_usd=_require_number(raw, "llm_input_per_1m_usd", 0.40, minimum=0.0),
        llm_cached_per_1m_usd=_require_number(raw, "llm_cached_per_1m_usd", 0.10, minimum=0.0),
        llm_output_per_1m_usd=_require_number(raw, "llm_output_per_1m_usd", 1.60, minimum=0.0),
        stt_per_min_usd=_require_number(raw, "stt_per_min_usd", 0.006, minimum=0.0),
        tts_per_10k_chars_usd=_require_number(raw, "tts_per_10k_chars_usd", 0.195, minimum=0.0),
        vobiz_sip_per_min_inr=_require_number(raw, "vobiz_sip_per_min_inr", 0.38, minimum=0.0),
    )


@dataclass
class Config:
    """Validated top-level orchestrator configuration."""

    path: Path
    server: ServerConfig
    store: StoreConfig
    scaling: ScalingConfig
    qualification: QualificationConfig
    schedule: Schedule
    nodes: tuple[NodeConfig, ...]
    platform: PlatformConfig = PlatformConfig()
    telephony: TelephonyConfig = TelephonyConfig()
    ai: AiConfig = AiConfig()
    pricing: PricingConfig = PricingConfig()

    @classmethod
    def read(cls, path: str | Path) -> "Config":
        cfg_path = Path(path).resolve()
        raw = YAML(typ="safe").load(cfg_path)
        if not isinstance(raw, dict):
            raise ValueError("Configuration root must be a YAML mapping")
        base_dir = cfg_path.parent
        nodes = _parse_nodes(raw.get("nodes"))
        server = _parse_server(raw.get("server") or {}, base_dir)
        store = _parse_store(raw.get("store") or {}, base_dir)
        scaling = _parse_scaling(raw.get("scaling") or {}, len(nodes))
        qualification = _parse_qualification(raw.get("qualification") or {}, base_dir)
        schedule = Schedule.from_config(raw.get("schedule") or {})
        platform = _parse_platform(raw.get("platform") or {}, base_dir)
        telephony = _parse_telephony(raw.get("telephony") or {})
        ai = _parse_ai(raw.get("ai") or {})
        pricing = _parse_pricing(raw.get("pricing") or {})
        return cls(
            path=cfg_path,
            server=server,
            store=store,
            scaling=scaling,
            qualification=qualification,
            schedule=schedule,
            nodes=nodes,
            platform=platform,
            telephony=telephony,
            ai=ai,
            pricing=pricing,
        )

    def node(self, node_id: str) -> NodeConfig | None:
        return next((item for item in self.nodes if item.id == node_id), None)

    def fingerprint(self, node: NodeConfig, health: dict[str, Any], machine_type: str) -> str:
        """Compute deterministic SHA-256 hardware/release/qualification fingerprint."""
        payload = [
            node.identity(),
            str(health["release"]),
            int(health["worker_limit"]),
            str(machine_type),
            self.qualification.criteria_dict(),
        ]
        encoded = json.dumps(payload, sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def save_capacity(self, node: NodeConfig, count: int, fingerprint: str) -> bool:
        """Atomically persist verified_concurrency and verified_fingerprint into config YAML."""
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        with lock_path.open("a", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            current = Config.read(self.path)
            present = current.node(node.id)
            if (
                present is None
                or present.identity() != node.identity()
                or current.qualification.criteria_dict() != self.qualification.criteria_dict()
            ):
                return False

            yaml = YAML()
            yaml.preserve_quotes = True
            raw = yaml.load(self.path)
            target = next(row for row in raw["nodes"] if row["id"] == node.id)
            target["verified_concurrency"] = int(count)
            target["verified_fingerprint"] = fingerprint

            mode = self.path.stat().st_mode & 0o777
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                delete=False,
            ) as stream:
                pending = Path(stream.name)
                try:
                    os.chmod(pending, mode)
                    yaml.dump(raw, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(pending, self.path)
                finally:
                    pending.unlink(missing_ok=True)
            return True
