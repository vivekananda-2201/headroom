#!/usr/bin/env bash
set -euo pipefail

# Safe Primary VM in-place upgrade script for Headroom (--workers 1, SQLite WAL backup before migrate)
RELEASE_DIR="${1:?Usage: install-primary.sh <release_dir>}"
DB_PATH="${HEADROOM_SQLITE_PATH:-/var/lib/headroom/headroom.db}"
BACKUP_DIR="/var/lib/headroom/backups"
CONFIG_PATH="${HEADROOM_CONFIG:-/etc/headroom/config.yaml}"
OLD_VENV="/opt/headroom/.venv"

sudo mkdir -p "$BACKUP_DIR" /var/lib/headroom/recordings
sudo chown -R headroom:headroom /var/lib/headroom

if [[ -f "$DB_PATH" ]]; then
  TS="$(date -u +%Y%m%dT%H%M%SZ)"
  BACKUP_FILE="$BACKUP_DIR/headroom-${TS}.db"
  if command -v sqlite3 >/dev/null 2>&1; then
    sudo -u headroom sqlite3 "$DB_PATH" ".backup '$BACKUP_FILE'"
  else
    sudo -u headroom python3 - "$DB_PATH" "$BACKUP_FILE" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY
  fi
  echo "Backed up $DB_PATH -> $BACKUP_FILE"
fi

# Install/upgrade headroom into existing /opt/headroom/.venv (preserving google-cloud-compute etc.)
if [[ -x "$OLD_VENV/bin/pip" ]]; then
  sudo -u headroom "$OLD_VENV/bin/pip" install --upgrade "$RELEASE_DIR[gcp]"
else
  UV_BIN="$(command -v uv || echo /usr/local/bin/uv)"
  sudo "$UV_BIN" pip install --python "$OLD_VENV/bin/python" --upgrade "$RELEASE_DIR[gcp]"
  sudo chown -R headroom:headroom "$OLD_VENV"
fi

sudo -u headroom "$OLD_VENV/bin/headroom" --config "$CONFIG_PATH" --validate
sudo -u headroom "$OLD_VENV/bin/headroom" --config "$CONFIG_PATH" --init-db

sudo systemctl restart headroom
sudo systemctl is-active headroom
