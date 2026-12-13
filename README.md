# headroom

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

**headroom** is a standalone, agent-agnostic **elastic voice fleet & slot orchestrator** built for real-time voice workloads sharing finite telephony and worker compute VMs.

It separates infrastructure elasticity and concurrency arbitration from voice runtimes, LLM/STT/TTS pipelines, prompts, and billing:
- **Unified Mixed-Traffic Slot Leasing:** A single Voice VM's empirically verified capacity serves both `inbound` and `outbound` calls concurrently via atomic HTTP leases.
- **Reserved Inbound Headroom:** Outbound requests cannot consume configured fleet-wide `reserved_inbound_slots` (returning `429 Retry-After` and booting overflow VMs), while inbound requests may use reserved slots and immediately trigger urgent wake-ups.
- **Provisional Leases:** Short-TTL `provisional` inbound leases hold capacity *before* forwarding SIP/room routing to a VM, then promote to full TTL on `/activate` or auto-expire cleanly if abandoned.
- **Empirical Node Qualification:** Binary-searches worker admission capacity and verifies sustained audio/media turns with consecutive passes before pinning hardware/release SHA-256 fingerprints.
- **Pluggable Power Providers:** Supports on-demand `gcp` Compute Engine VMs, always-on `static` hosts, or custom `PowerProvider` backends.
- **Standalone Persistence & Uptime Schedule:** Ships zero-dependency SQLite (`WAL` + advisory `flock`) by default with optional PostgreSQL (`pg_try_advisory_lock`) and an independent warm/sleep infrastructure schedule.

---

## Quick Start

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Validate configuration
.venv/bin/headroom --config config.example.yaml --validate

# Run test suite
.venv/bin/pytest -v
```

Optional extras:
- Google Compute Engine power provider: `pip install -e ".[gcp]"`
- PostgreSQL state store backend: `pip install -e ".[postgres]"`

---

## Lease Lifecycle & HTTP Control API

Protect all `/v1/*` endpoints with scoped Bearer tokens configured via `server.auth`. Workload tokens can only acquire, activate, heartbeat, list, and delete leases matching their own `workload` (`403` on cross-workload access or admin endpoints). Admin tokens have fleet-wide visibility and node operations access.

```text
POST /v1/leases (provisional=true) ──► [provisional] ──(POST /activate)──► [active] ──(DELETE)──► [released]
                                            │                                  │
                                     (TTL elapsed)                   (heartbeat extend OR
                                            ▼                        boot_id change / job gone)
                                        [expired] ◄────────────────────────────┘
```

### Core Endpoints

| Method & Path | Access | Purpose |
| :--- | :--- | :--- |
| `POST /v1/leases` | Workload / Admin | Claim `{direction, workload, external_id, ttl_seconds?, provisional?, provisional_ttl_seconds?, preferred_node_id?}`. Returns `201` (`200` idempotent replay) `{lease_id, node_id, node_url, state, expires_at}` or `429` `{error: "no_capacity", retry_after_seconds, waking_node_id}`. |
| `POST /v1/leases/{lease_id}/activate` | Workload / Admin | Promote a `provisional` lease to `active` with `{ttl_seconds?}`. Returns `409` if already expired/released. |
| `POST /v1/leases/{lease_id}/heartbeat` | Workload / Admin | Extend `expires_at` on an `active` lease (`{ttl_seconds?}`). |
| `DELETE /v1/leases/{lease_id}` | Workload / Admin | Release slot immediately (idempotent on `released`/`expired`). |
| `GET /v1/leases` | Workload / Admin | List leases filtered by `?node_id=`, `?direction=`, `?workload=`, `?state=live\|all`. |
| `GET /v1/nodes` | Workload (read-only safe projection) / Admin (full telemetry) | Inspect node readiness, `boot_id`, `verified_capacity`, and `free_slots`. Workload tokens never see inbound/outbound counts or internal infra fields. |
| `POST /v1/nodes/{node_id}/drain` | Admin | Explicitly toggle persistent `admin_draining` (`{"drain": true\|false}`). Auto-refresh never overrides operator drains. |
| `POST /v1/nodes/{node_id}/qualify` | Admin | Atomically lock an idle node and launch empirical qualification (`409` if live leases exist or already qualifying). |
| `GET /v1/status` | Admin | Aggregate fleet capacity, ready nodes, inbound/outbound counts, and available inbound headroom. |
| `GET /health` | Public | Leader and readiness probe (`200` when active leader, `503` while starting). |

---

## Minimal Voice Node Contract

Any voice worker VM managed by `headroom` exposes three HTTP endpoints under `/internal/v1/`:

1. **`GET /internal/v1/ready`**
   ```json
   {
     "usable": true,
     "ready": true,
     "draining": false,
     "boot_id": "boot-uuid-123",
     "release": "2026.12.14",
     "worker_limit": 12,
     "active_calls": 3
   }
   ```
2. **`POST /internal/v1/drain`** (request `{"drain": true|false}`)
   ```json
   {
     "draining": true,
     "active_calls": 0
   }
   ```
3. **`GET /internal/v1/jobs/{external_id}`** (used only for reconciling expired `active` leases)
   ```json
   {
     "active": false
   }
   ```

---

## Qualification Probe Contract

Qualification behaviour under `qualification:` supports optional admission resource gating (`max_admission_cpu_fraction`, `max_admission_memory_fraction`, both `(0, 1]` and included in the node fingerprint) and inter-probe teardown pacing (`inter_probe_delay_seconds`, default `15.0`, excluded from the fingerprint so adjusting pause timing does not re-qualify existing nodes).

External probe commands configured under `qualification.runner` receive:
```text
--node <id> --endpoint <test_endpoint> --token-env <env_var> --calls <N> --phase <admission|media> --setup-timeout <sec> --duration <sec> --reports <dir>
```
And emit one JSON object to stdout matching:
```json
{
  "requested": 10,
  "admitted": 10,
  "completed": 10,
  "expected_turns": 40,
  "audible_replies": 40,
  "disconnects": 0,
  "p95_reply_ms": 1450.0,
  "cpu_fraction": 0.58,
  "memory_fraction": 0.41,
  "transcoded_both_directions": true
}
```

---

## Systemd Deployment

1. Copy [`config.example.yaml`](config.example.yaml) to `/etc/headroom/config.yaml`.
2. Copy [`deploy/headroom.env.example`](deploy/headroom.env.example) to `/etc/headroom/headroom.env` (`chmod 600`) and populate strong random tokens.
3. Run `.venv/bin/headroom --config /etc/headroom/config.yaml --init-db`.
4. Install [`deploy/headroom.service`](deploy/headroom.service) under `/etc/systemd/system/headroom.service` and start with `systemctl enable --now headroom`.

## License

Apache License 2.0 — see [LICENSE](LICENSE).
