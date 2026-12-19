"""Versioned, idempotent SQLite WAL DDL migrations for the unified Headroom platform."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .leases import iso_utc, utc_now

PLATFORM_MIGRATION_0001 = "0001_unified_platform_tables"

DEFAULT_ROUTING_SLOT_START = 770001
DEFAULT_ROUTING_SLOT_COUNT = 30

_PLATFORM_STATEMENTS_0001: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS headroom_schema_migrations (
        version    TEXT PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_apps (
        app_id                TEXT PRIMARY KEY,
        name                  TEXT NOT NULL,
        api_key_prefix        TEXT NOT NULL,
        api_key_hash          TEXT NOT NULL,
        webhook_secret        TEXT NOT NULL,
        allowed_webhook_hosts TEXT NOT NULL DEFAULT '[]',
        default_complete_url  TEXT NOT NULL DEFAULT '',
        rate_limit_cps        REAL NOT NULL DEFAULT 1.0,
        max_concurrent_calls  INTEGER NOT NULL DEFAULT 3,
        trai_enforce          INTEGER NOT NULL DEFAULT 1,
        active                INTEGER NOT NULL DEFAULT 1,
        created_at            TEXT NOT NULL,
        updated_at            TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_headroom_apps_prefix
        ON headroom_apps (api_key_prefix)
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_numbers (
        e164                TEXT PRIMARY KEY,
        app_id              TEXT NOT NULL REFERENCES headroom_apps (app_id),
        label               TEXT NOT NULL DEFAULT '',
        direction           TEXT NOT NULL DEFAULT 'both' CHECK (direction IN ('inbound', 'outbound', 'both')),
        daily_limit         INTEGER NOT NULL DEFAULT 250,
        context_webhook_url TEXT NOT NULL DEFAULT '',
        vobiz_app_id        TEXT NOT NULL DEFAULT '',
        active              INTEGER NOT NULL DEFAULT 1,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_numbers_app
        ON headroom_numbers (app_id, active)
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_calls (
        call_id             TEXT PRIMARY KEY,
        app_id              TEXT NOT NULL REFERENCES headroom_apps (app_id),
        tenant_id           TEXT NOT NULL,
        external_call_id    TEXT NOT NULL,
        direction           TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
        status              TEXT NOT NULL CHECK (status IN (
                                'queued','dialing','ringing','live','completed',
                                'transferred','no_answer','busy','failed','rejected'
                            )),
        from_number         TEXT NOT NULL,
        to_number           TEXT NOT NULL,
        node_id             TEXT,
        lease_id            TEXT,
        routing_slot        TEXT,
        room_name           TEXT,
        attempt_id          TEXT,
        ist_date            TEXT NOT NULL,
        blueprint_json      TEXT NOT NULL,
        variables_json      TEXT NOT NULL DEFAULT '{}',
        caller_history_text TEXT NOT NULL DEFAULT '',
        tool_webhooks_json  TEXT NOT NULL DEFAULT '[]',
        on_complete_url     TEXT NOT NULL DEFAULT '',
        metadata_json       TEXT NOT NULL DEFAULT '{}',
        max_duration_sec    INTEGER NOT NULL DEFAULT 600,
        language            TEXT NOT NULL DEFAULT 'English',
        outcome             TEXT NOT NULL DEFAULT '',
        failure_reason      TEXT NOT NULL DEFAULT '',
        extracted_data_json TEXT NOT NULL DEFAULT '{}',
        turns_json          TEXT NOT NULL DEFAULT '[]',
        recording_ref       TEXT,
        duration_seconds    INTEGER NOT NULL DEFAULT 0,
        avg_latency_ms      REAL,
        interrupted_turns   INTEGER NOT NULL DEFAULT 0,
        false_interrupts    INTEGER NOT NULL DEFAULT 0,
        answered_at         TEXT,
        ended_at            TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_headroom_calls_idemp
        ON headroom_calls (app_id, external_call_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_calls_active
        ON headroom_calls (status, direction, node_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_calls_from_ist
        ON headroom_calls (from_number, ist_date, direction)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_calls_app_date
        ON headroom_calls (app_id, tenant_id, ist_date)
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_routing_slots (
        slot_number TEXT PRIMARY KEY,
        state       TEXT NOT NULL DEFAULT 'free' CHECK (state IN ('free', 'reserved', 'claimed')),
        call_id     TEXT,
        lease_id    TEXT,
        node_id     TEXT,
        reserved_at TEXT,
        expires_at  TEXT,
        claimed_at  TEXT,
        released_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_slots_state
        ON headroom_routing_slots (state, released_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_usage_ledger (
        id                   TEXT PRIMARY KEY,
        app_id               TEXT NOT NULL REFERENCES headroom_apps (app_id),
        tenant_id            TEXT NOT NULL,
        call_id              TEXT,
        kind                 TEXT NOT NULL CHECK (kind IN ('voice_call','studio_copilot','analyze_call')),
        ist_date             TEXT NOT NULL,
        model                TEXT NOT NULL DEFAULT '',
        duration_seconds     INTEGER NOT NULL DEFAULT 0,
        stt_audio_seconds    REAL NOT NULL DEFAULT 0.0,
        llm_input_tokens     INTEGER NOT NULL DEFAULT 0,
        llm_cached_tokens    INTEGER NOT NULL DEFAULT 0,
        llm_output_tokens    INTEGER NOT NULL DEFAULT 0,
        llm_reasoning_tokens INTEGER NOT NULL DEFAULT 0,
        tts_characters       INTEGER NOT NULL DEFAULT 0,
        sip_minutes_billed   REAL NOT NULL DEFAULT 0.0,
        estimated_cost_inr   REAL NOT NULL DEFAULT 0.0,
        metrics_json         TEXT NOT NULL DEFAULT '{}',
        created_at           TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_usage_rollup
        ON headroom_usage_ledger (app_id, tenant_id, ist_date, kind)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_headroom_usage_call_unique
        ON headroom_usage_ledger (call_id, kind) WHERE call_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_webhook_outbox (
        id               TEXT PRIMARY KEY,
        app_id           TEXT NOT NULL REFERENCES headroom_apps (app_id),
        call_id          TEXT NOT NULL,
        event_type       TEXT NOT NULL CHECK (event_type IN ('call.completed', 'call.missed', 'call.status')),
        target_url       TEXT NOT NULL,
        payload_json     TEXT NOT NULL,
        status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'dead')),
        attempts         INTEGER NOT NULL DEFAULT 0,
        max_attempts     INTEGER NOT NULL DEFAULT 8,
        next_attempt_at  TEXT NOT NULL,
        last_http_status INTEGER,
        last_error       TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL,
        delivered_at     TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_outbox_due
        ON headroom_webhook_outbox (status, next_attempt_at)
    """,
)


def routing_slot_numbers(
    start: int = DEFAULT_ROUTING_SLOT_START,
    count: int = DEFAULT_ROUTING_SLOT_COUNT,
) -> tuple[str, ...]:
    """Return the fixed numeric inbound routing slot identifiers."""
    return tuple(str(start + i) for i in range(max(1, count)))


def apply_platform_migrations(
    conn: Any,
    placeholder: str = "?",
    *,
    slot_start: int = DEFAULT_ROUTING_SLOT_START,
    slot_count: int = DEFAULT_ROUTING_SLOT_COUNT,
    now: datetime | None = None,
) -> list[str]:
    """Apply idempotent platform DDL migrations and seed routing slots."""
    q = (lambda sql: sql) if placeholder == "?" else (lambda sql: sql.replace("?", placeholder))
    now_s = iso_utc(now or utc_now()) or ""
    applied: list[str] = []

    for stmt in _PLATFORM_STATEMENTS_0001:
        conn.execute(stmt)

    # Seed pre-allocated routing slots idempotently (safe on re-run or pool expansion).
    for slot in routing_slot_numbers(slot_start, slot_count):
        conn.execute(
            q(
                """
                INSERT INTO headroom_routing_slots (slot_number, state, released_at)
                VALUES (?, 'free', ?)
                ON CONFLICT (slot_number) DO NOTHING
                """
            ),
            (slot, now_s),
        )

    existing = conn.execute(
        q("SELECT version FROM headroom_schema_migrations WHERE version = ?"),
        (PLATFORM_MIGRATION_0001,),
    ).fetchone()
    if existing is None:
        conn.execute(
            q("INSERT INTO headroom_schema_migrations (version, applied_at) VALUES (?, ?)"),
            (PLATFORM_MIGRATION_0001, now_s),
        )
        applied.append(PLATFORM_MIGRATION_0001)

    return applied
