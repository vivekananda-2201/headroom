"""Authentication hashing, HMAC webhook signing, IST time helpers, and SSRF validation."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import hashlib
import hmac
import ipaddress
import re
import secrets
import socket
import time as time_mod
from typing import Iterable
from urllib.parse import urlparse

IST = timezone(timedelta(hours=5, minutes=30))
_E164_RE = re.compile(r"^\+[1-9][0-9]{6,14}$")
_DIGITS_RE = re.compile(r"[^0-9+]")
_METADATA_HOSTS = frozenset({"metadata", "metadata.google.internal", "metadata.goog", "169.254.169.254"})
_BLOCKED_LOCAL_HOSTNAMES = frozenset({"localhost", "0.0.0.0", "127.0.0.1", "::1"})


def ist_now(now: datetime | None = None) -> datetime:
    """Return current or provided timestamp converted to Asia/Kolkata (IST)."""
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return base.astimezone(IST)


def ist_date_str(now: datetime | None = None) -> str:
    """Return YYYY-MM-DD in Asia/Kolkata (IST)."""
    return ist_now(now).strftime("%Y-%m-%d")


def in_trai_window(
    now: datetime | None = None,
    *,
    start_hhmm: str = "08:00",
    end_hhmm: str = "19:00",
) -> bool:
    """Check whether timestamp falls inside the regulated outbound calling window (IST)."""
    sh, sm = (int(x) for x in start_hhmm.split(":", 1))
    eh, em = (int(x) for x in end_hhmm.split(":", 1))
    cur = ist_now(now).time()
    return time(sh, sm) <= cur < time(eh, em)


def normalize_e164(raw: str, *, default_cc: str = "+91") -> str:
    """Normalize phone strings to E.164 format; raises ValueError if invalid."""
    cleaned = _DIGITS_RE.sub("", str(raw or "").strip())
    if not cleaned:
        raise ValueError("Phone number must not be empty")
    if cleaned.startswith("+"):
        candidate = cleaned
    elif len(cleaned) == 10 and cleaned[0] in "6789":
        candidate = f"{default_cc}{cleaned}"
    elif len(cleaned) == 12 and cleaned.startswith("91"):
        candidate = f"+{cleaned}"
    else:
        candidate = f"+{cleaned}"
    if not _E164_RE.fullmatch(candidate):
        raise ValueError(f"Invalid E.164 phone number: {raw!r}")
    return candidate


def hash_api_key(api_key: str, *, salt_hex: str | None = None) -> str:
    """Hash Bearer API key using scrypt with per-key random salt."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.scrypt(api_key.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_api_key(api_key: str, stored_hash: str) -> bool:
    """Verify Bearer API key against stored scrypt hash in constant time."""
    if not api_key or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        expected = bytes.fromhex(parts[2])
        salt = bytes.fromhex(parts[1])
    except ValueError:
        return False
    actual = hashlib.scrypt(api_key.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=len(expected))
    return hmac.compare_digest(actual, expected)


def generate_app_credentials(app_id: str) -> tuple[str, str, str, str]:
    """Generate (plaintext_api_key, api_key_prefix, api_key_hash, webhook_secret)."""
    short_prefix = f"hrm_{secrets.token_hex(4)}"
    secret_body = secrets.token_urlsafe(28)
    api_key = f"{short_prefix}_{secret_body}"
    api_key_hash = hash_api_key(api_key)
    webhook_secret = f"whsec_{secrets.token_urlsafe(32)}"
    _ = app_id
    return api_key, short_prefix, api_key_hash, webhook_secret


def api_key_prefix_of(api_key: str) -> str | None:
    """Extract indexed lookup prefix from a Headroom app API key."""
    if not api_key or not api_key.startswith("hrm_"):
        return None
    parts = api_key.split("_", 2)
    if len(parts) != 3 or len(parts[1]) != 8:
        return None
    return f"{parts[0]}_{parts[1]}"


def sign_webhook(secret: str, timestamp: int | str, raw_body: bytes) -> str:
    """Compute X-Headroom-Signature header value: sha256=<hex>."""
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    secret: str,
    timestamp: int | str,
    raw_body: bytes,
    signature_header: str,
    *,
    max_skew_seconds: int = 300,
    now_epoch: int | None = None,
) -> bool:
    """Verify HMAC-SHA256 webhook signature and replay timestamp window."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    try:
        ts_val = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = int(time_mod.time()) if now_epoch is None else int(now_epoch)
    if abs(current - ts_val) > max_skew_seconds:
        return False
    expected = sign_webhook(secret, ts_val, raw_body)
    return hmac.compare_digest(expected, signature_header.strip())


def sign_recording_token(secret: str, call_id: str, exp_epoch: int) -> str:
    """Sign short-lived download token for GET /v1/calls/{call_id}/recording."""
    msg = f"recording:{call_id}:{exp_epoch}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_recording_token(
    secret: str,
    call_id: str,
    exp_raw: str,
    sig: str,
    *,
    now_epoch: int | None = None,
) -> bool:
    """Verify signed recording download query parameters."""
    if not secret or not exp_raw or not sig:
        return False
    try:
        exp_epoch = int(exp_raw)
    except ValueError:
        return False
    current = int(time_mod.time()) if now_epoch is None else int(now_epoch)
    if exp_epoch < current:
        return False
    expected = sign_recording_token(secret, call_id, exp_epoch)
    return hmac.compare_digest(expected, sig.strip())


def sign_admin_recording_token(secret: str, call_id: str, exp_epoch: int) -> str:
    """Sign short-lived admin playback token with a distinct domain separator."""
    msg = f"admin_recording:{call_id}:{exp_epoch}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_admin_recording_token(
    secret: str,
    call_id: str,
    exp_raw: str,
    sig: str,
    *,
    now_epoch: int | None = None,
) -> bool:
    """Verify short-lived admin recording playback query parameters."""
    if not secret or not exp_raw or not sig:
        return False
    try:
        exp_epoch = int(exp_raw)
    except ValueError:
        return False
    current = int(time_mod.time()) if now_epoch is None else int(now_epoch)
    if exp_epoch < current:
        return False
    expected = sign_admin_recording_token(secret, call_id, exp_epoch)
    return hmac.compare_digest(expected, sig.strip())


def validate_admin_url(raw_url: str, *, allow_empty: bool = False) -> str:
    """Validate configurable URLs in admin APIs: allow loopback/VPC/public http(s), block cloud metadata/link-local."""
    raw = str(raw_url or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise ValueError("URL must not be empty")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("URL must use http or https")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL missing hostname")
    if host in _METADATA_HOSTS or host.endswith(".metadata.google.internal") or host.endswith(".metadata.goog"):
        raise ValueError("Access to cloud metadata endpoint is forbidden")
    try:
        ip_lit = ipaddress.ip_address(host)
    except ValueError:
        ip_lit = None
    if ip_lit is not None and (str(ip_lit) == "169.254.169.254" or ip_lit.is_link_local):
        raise ValueError("Link-local and metadata IPs are forbidden")
    return raw


def origin_of(url: str) -> str:
    """Return canonical lowercase origin 'scheme://host:port' for exact allowlist matching."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return ""
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
    return f"{scheme}://{host}:{port}"


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_outbound_url(
    url: str,
    *,
    allowed_origins: Iterable[str] | None = None,
    resolve_dns: bool = True,
) -> str:
    """Validate an outbound webhook URL against SSRF rules and optional app origin allowlist.

    - Metadata endpoints (169.254.169.254, metadata.google.internal) are ALWAYS blocked.
    - When `allowed_origins` is provided, the URL origin MUST match an explicitly
      allowlisted origin (allowing e.g. http://127.0.0.1:5095 for co-located Primary apps).
    - When `allowed_origins` is None (untrusted sandbox/external webhooks), all local,
      private, link-local, reserved, and unresolvable (gaierror) hosts FAIL CLOSED.
    """
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("Webhook URL must use http or https")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook URL missing hostname")
    if host in _METADATA_HOSTS or host.endswith(".metadata.google.internal"):
        raise ValueError("Access to cloud metadata endpoint is forbidden")

    # Block literal metadata IP regardless of allowlist.
    try:
        ip_lit = ipaddress.ip_address(host)
        if str(ip_lit) == "169.254.169.254" or ip_lit.is_link_local:
            raise ValueError("Link-local and metadata IPs are forbidden")
    except ValueError as exc:
        if "forbidden" in str(exc):
            raise

    if allowed_origins is not None:
        normalized_allow = {origin_of(item) for item in allowed_origins if str(item).strip()}
        cur_origin = origin_of(raw)
        if not cur_origin or cur_origin not in normalized_allow:
            raise ValueError(f"Webhook origin {cur_origin!r} is not in allowed_webhook_hosts")
        return raw

    # Untrusted external URL (e.g. python_sandbox webhook_get/post): fail closed strictly.
    if host in _BLOCKED_LOCAL_HOSTNAMES or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError(f"Private or local host {host!r} is forbidden")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise ValueError(f"Disallowed IP target {host!r}")
        return raw

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve webhook host {host!r}: {exc}") from exc
        if not infos:
            raise ValueError(f"Webhook host {host!r} resolved to no addresses")
        for info in infos:
            resolved_ip = ipaddress.ip_address(info[4][0])
            if _is_disallowed_ip(resolved_ip):
                raise ValueError(f"Webhook host {host!r} resolves to disallowed IP {resolved_ip}")

    return raw
