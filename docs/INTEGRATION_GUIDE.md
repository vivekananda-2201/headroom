# Headroom Integration Guide (Product Apps #1–#7)

All product platforms integrate with Headroom over HTTPS using only **two secrets**:
- `HEADROOM_APP_API_KEY` (`Authorization: Bearer hrm_...`)
- `HEADROOM_WEBHOOK_SECRET` (verify `X-Headroom-Signature: sha256=<HMAC_SHA256(secret, "{timestamp}.{raw_body}")>`)

## Endpoints

1. **Outbound call:** `POST /v1/calls/outbound` (`external_call_id` idempotent per app)
2. **Call lookup:** `GET /v1/calls/{call_id}`
3. **Recording download:** `GET /v1/calls/{call_id}/recording` (Bearer or signed URL)
4. **Mini Codex:** `POST /v1/ai/studio-copilot`
5. **Post-call analyzer:** `POST /v1/ai/analyze-call`
6. **Usage rollup (IST):** `GET /v1/usage/summary?tenant_id=&from=&to=`

## Webhooks You Implement

- **Inbound context (`context_webhook_url`, 3s timeout):** Return `{ accept, tenant_id, external_call_id, blueprint, variables, caller_history, tool_webhooks, on_complete_url }`.
- **Mid-call tools (`tool_webhooks[].url`):** Receive `{ call_id, app_id, tenant_id, tool_name, args, variables, state }`; return JSON (optional `extracted_fields`, `end_call: true`).
- **Completion (`on_complete_url`):** Receive signed `call.completed` (guaranteed even for pre-answer `no_answer`/`busy`/`failed`) or `call.missed` with `turns`, `extracted_data`, `recording_url`, `latency`, and exact `usage` (`stt_audio_seconds`, `llm_*_tokens`, `tts_characters`, `estimated_cost_inr`).
