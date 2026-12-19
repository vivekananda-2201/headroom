# Headroom Unified Voice & AI Platform

Private, proprietary single-service **Voice Fleet, Telephony Dispatch, Blueprint v2 Runtime, and AI Control Platform** (`v0.2.0`).

Product applications keep their own frontend, backend, database, billing, and Agent Studio IDE while calling Headroom as a single black-box REST API with zero OpenAI, SmallestAI, Vobiz, LiveKit, or Voice VM credentials.

## Architecture (Single Repo, Single Primary Service `--workers 1`)

- **Core Fleet & Slot Engine (`src/headroom/{config,controller,leases,qualification,schedule,store,power}.py`):** Preserves elastic VM power (`manage_power`), 20-minute drain-before-stop cooldown, empirical capacity qualification, and atomic `/v1/leases`, `/v1/nodes`, `/v1/status` APIs.
- **Unified Voice & AI API (`src/headroom/{migrations,security,blueprint,pacing,platform_store,calls,telephony_vobiz,webhooks,ai,recordings,usage,sandbox,platform_api}.py`):**
  - SQLite WAL (`busy_timeout=5000`) single-database tables (`headroom_apps`, `headroom_numbers`, `headroom_calls`, `headroom_routing_slots`, `headroom_usage_ledger`, `headroom_webhook_outbox`).
  - Global Vobiz CPS & concurrency pacing across unified calls + legacy leases (`effective_inflight = live_leases + queued_unleased_calls`).
  - Deterministic **30-slot numeric inbound routing pool (`770001`–`770030`)**, eliminating reliance on stripped carrier SIP headers.
  - Strictly non-blocking async I/O (`httpx.AsyncClient` everywhere).
- **Neutral Voice Node Daemon (`src/headroom/node/`):** Exposes `/internal/v1/{ready,drain,jobs,jobs/{attempt},calls/{id}/transfer,trunks/sync}` on `:5097` (VPC TLS). Manages only `headroom-*` LiveKit trunks and dispatch rules.
- **Blueprint v2 Voice Worker (`src/headroom/worker/`):** Generic LiveKit worker (`agent_name="headroom-voice"`, `:8085`) honoring `tts_voice`, `supported_languages`, `greeting.by_language`, `labels`, `auto_gain_control=False`, `user_away_timeout`, `end_call` claim guards, hardened `python_sandbox`, and exact `LLMMetrics` / `STTMetrics` / `TTSMetrics` / `EOUMetrics` collection.

## CLI

```bash
headroom --config config.yaml --validate
headroom --config config.yaml --init-db
headroom --config config.yaml                  # Primary control plane (--workers 1)
headroom node --port 5097                      # Voice VM neutral bridge
headroom worker                                # Voice VM LiveKit worker
headroom app-admin --config config.yaml list-apps
```

## Security Boundaries

- Public Nginx (`deploy/nginx/headroom.conf`) exposes **only** `/v1/health`, `/v1/calls/*`, `/v1/ai/*`, `/v1/usage/*`, and `/v1/telephony/vobiz/*`, returning `403` on `/internal/v1/*`, `/v1/leases*`, `/v1/nodes*`, `/v1/status*`, and `/v1/admin/*`.
- VPC-only TLS Nginx listener (`:8091`, RFC1918 VPC CIDR) proxies **only** `/internal/v1/worker/*` to `127.0.0.1:8090`.
- All product webhook targets are checked against per-app `allowed_webhook_hosts`; metadata IPs (`169.254.169.254`, `metadata.google.internal`) are always blocked.

## Testing

```bash
.venv/bin/pytest -v
```
