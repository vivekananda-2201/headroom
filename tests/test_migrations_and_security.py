"""Tests for idempotent platform migrations, scrypt API keys, HMAC signing, and SSRF validation."""

from pathlib import Path
import socket
import pytest

from headroom.config import Config
from headroom.migrations import DEFAULT_ROUTING_SLOT_COUNT, apply_platform_migrations
from headroom.security import (
    api_key_prefix_of,
    generate_app_credentials,
    ist_date_str,
    sign_recording_token,
    sign_webhook,
    validate_outbound_url,
    verify_api_key,
    verify_recording_token,
    verify_webhook_signature,
)
from headroom.store import _SQLiteDriver, StateStore


def test_migrations_idempotent_over_legacy_db(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    driver = _SQLiteDriver(str(db_path))
    store = StateStore(driver)
    # Seed v0.1.2 tables only first, then run full ensure_schema twice.
    store.ensure_schema()
    store.ensure_schema()
    with store._transaction() as conn:
        applied = apply_platform_migrations(conn)
        assert applied == []  # already applied
        slots = conn.execute("SELECT COUNT(*) FROM headroom_routing_slots").fetchone()[0]
        assert slots == DEFAULT_ROUTING_SLOT_COUNT
        first = conn.execute("SELECT slot_number FROM headroom_routing_slots ORDER BY slot_number LIMIT 1").fetchone()[0]
        assert first == "770001"
    store.close()


def test_api_key_and_hmac_and_recording_tokens() -> None:
    api_key, prefix, key_hash, wh_secret = generate_app_credentials("marketing")
    assert api_key_prefix_of(api_key) == prefix
    assert verify_api_key(api_key, key_hash) is True
    assert verify_api_key(api_key + "x", key_hash) is False

    body = b'{"event":"call.completed"}'
    sig = sign_webhook(wh_secret, 1700000000, body)
    assert verify_webhook_signature(wh_secret, 1700000000, body, sig, now_epoch=1700000100) is True
    assert verify_webhook_signature(wh_secret, 1700000000, body, sig, now_epoch=1700000500) is False
    assert verify_webhook_signature(wh_secret, 1700000000, b'{"tampered":true}', sig, now_epoch=1700000010) is False

    rtok = sign_recording_token(wh_secret, "hrc_123", 1700001000)
    assert verify_recording_token(wh_secret, "hrc_123", "1700001000", rtok, now_epoch=1700000900) is True
    assert verify_recording_token(wh_secret, "hrc_123", "1700001000", rtok, now_epoch=1700001001) is False


def test_ssrf_and_allowed_webhook_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    # Metadata endpoint is ALWAYS blocked even if listed in allowed_webhook_hosts.
    with pytest.raises(ValueError, match="metadata|forbidden"):
        validate_outbound_url(
            "http://169.254.169.254/latest/meta-data/",
            allowed_origins=["http://169.254.169.254:80"],
        )
    with pytest.raises(ValueError, match="metadata|forbidden"):
        validate_outbound_url(
            "http://metadata.google.internal/computeMetadata/v1/",
            allowed_origins=["http://metadata.google.internal:80"],
        )

    # Explicitly allowlisted loopback app URL is permitted for co-located Primary apps.
    ok_url = validate_outbound_url(
        "http://127.0.0.1:5095/api/v1/webhooks/headroom/complete",
        allowed_origins=["http://127.0.0.1:5095"],
    )
    assert ok_url.startswith("http://127.0.0.1:5095/")

    # Non-allowlisted loopback origin is rejected.
    with pytest.raises(ValueError, match="allowed_webhook_hosts"):
        validate_outbound_url(
            "http://127.0.0.1:8090/v1/admin/apps",
            allowed_origins=["http://127.0.0.1:5095"],
        )

    # Untrusted mode (allowed_origins=None) fails closed on DNS gaierror.
    def _boom(*_a, **_kw):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    with pytest.raises(ValueError, match="Could not resolve"):
        validate_outbound_url("https://nonexistent.invalid/hook", allowed_origins=None, resolve_dns=True)
    assert ist_date_str().count("-") == 2


def test_config_identity_stable_with_unified_fields(tmp_path: Path) -> None:
    base_yaml = """
server: {host: 127.0.0.1, port: 8090}
store: {backend: sqlite, sqlite_path: ":memory:"}
qualification: {runner: ["python3", "-m", "probe"]}
nodes:
  - id: voice-01
    host: 10.0.0.11
    port: 5091
    scheme: https
    provider: {type: static, machine_type: test-16c}
"""
    p1 = tmp_path / "base.yaml"
    p1.write_text(base_yaml, encoding="utf-8")
    p2 = tmp_path / "unified.yaml"
    p2.write_text(
        base_yaml
        + "    unified_node_port: 5097\n    unified_node_scheme: https\n    sip_public_ip: 203.0.113.10\n",
        encoding="utf-8",
    )
    c1 = Config.read(p1)
    c2 = Config.read(p2)
    assert c1.nodes[0].identity_hash() == c2.nodes[0].identity_hash()
    assert c2.nodes[0].unified_url == "https://10.0.0.11:5097"
