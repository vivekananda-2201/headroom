"""Local .ogg recording storage with optional GCS archiving."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import re
import time

from .config import PlatformConfig
from .security import sign_recording_token

log = logging.getLogger(__name__)
_SAFE_SEG_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
MAX_RECORDING_BYTES = 50 * 1024 * 1024


class RecordingStore:
    """Persists stereo .ogg call recordings under {recordings_dir}/{app_id}/{call_id}.ogg."""

    def __init__(self, platform: PlatformConfig) -> None:
        self.base_dir = Path(platform.recordings_dir)
        self.gcs_bucket_env = platform.gcs_bucket_env
        self.public_base_url = platform.public_base_url
        self.url_ttl_seconds = platform.recording_url_ttl_seconds

    def _local_path(self, app_id: str, call_id: str) -> Path:
        if not _SAFE_SEG_RE.fullmatch(app_id) or not _SAFE_SEG_RE.fullmatch(call_id):
            raise ValueError("Invalid app_id or call_id for recording path")
        return self.base_dir / app_id / f"{call_id}.ogg"

    def save_local_sync(self, app_id: str, call_id: str, data: bytes) -> Path:
        if len(data) > MAX_RECORDING_BYTES:
            raise ValueError("Recording exceeds 50 MB limit")
        target = self._local_path(app_id, call_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def _upload_gcs_sync(self, app_id: str, call_id: str, data: bytes) -> str | None:
        bucket_name = os.getenv(self.gcs_bucket_env, "").strip()
        if not bucket_name:
            return None
        try:
            from google.cloud import storage  # type: ignore[import-not-found]
        except ImportError:
            log.warning("GCS bucket set but google-cloud-storage not installed; keeping local recording")
            return None
        client = storage.Client()
        blob = client.bucket(bucket_name).blob(f"recordings/{app_id}/{call_id}.ogg")
        blob.upload_from_string(data, content_type="audio/ogg")
        return f"https://storage.googleapis.com/{bucket_name}/recordings/{app_id}/{call_id}.ogg"

    async def save(self, app_id: str, call_id: str, data: bytes) -> str:
        """Persist recording locally and optionally archive to GCS; returns ref string."""
        local_path = await asyncio.to_thread(self.save_local_sync, app_id, call_id, data)
        try:
            gcs_url = await asyncio.to_thread(self._upload_gcs_sync, app_id, call_id, data)
            if gcs_url:
                return gcs_url
        except Exception:
            log.exception("GCS upload failed for %s/%s; using local file", app_id, call_id)
        return str(local_path)

    def local_file_path(self, app_id: str, call_id: str) -> Path | None:
        target = self._local_path(app_id, call_id)
        if not target.is_file() or target.stat().st_size == 0:
            return None
        return target

    def read_local(self, app_id: str, call_id: str) -> bytes | None:
        target = self.local_file_path(app_id, call_id)
        if target is None:
            return None
        return target.read_bytes()

    def signed_url(self, webhook_secret: str, call_id: str, recording_ref: str | None) -> str:
        if not recording_ref:
            return ""
        if recording_ref.startswith(("http://", "https://")):
            return recording_ref
        if not self.public_base_url:
            return f"/v1/calls/{call_id}/recording"
        exp = int(time.time()) + self.url_ttl_seconds
        sig = sign_recording_token(webhook_secret, call_id, exp)
        return f"{self.public_base_url}/v1/calls/{call_id}/recording?exp={exp}&sig={sig}"
