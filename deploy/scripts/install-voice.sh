#!/usr/bin/env bash
set -euo pipefail

# Voice VM install script for headroom-node (:5097) + headroom-voice (:8085), keep last 2 releases
RELEASE_DIR="${1:?Usage: install-voice.sh <release_dir>}"
RELEASES_ROOT="$(dirname "$RELEASE_DIR")"

find_uv() {
  for cand in "$(command -v uv || true)" /usr/local/bin/uv /home/superadmin/ria-fleet-staging/toolchain/uv; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      echo "$cand"
      return 0
    fi
  done
  echo "uv binary not found" >&2
  return 1
}

find_python312() {
  for cand in \
    /opt/ria/toolchains/cpython-3.12.16-linux-x86_64-gnu/bin/python3.12 \
    "$(command -v python3.12 || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      echo "$cand"
      return 0
    fi
  done
  echo "3.12"
}

UV_BIN="$(find_uv)"
PY_BIN="$(find_python312)"

if ! id -u headroom >/dev/null 2>&1; then
  sudo useradd --system --no-create-home --shell /usr/sbin/nologin headroom
fi

sudo mkdir -p /opt/headroom-voice /var/lib/headroom /etc/headroom/tls
sudo chown -R headroom:headroom /var/lib/headroom

cd "$RELEASE_DIR"
sudo rm -rf "$RELEASE_DIR/.venv"
"$UV_BIN" venv --python "$PY_BIN" "$RELEASE_DIR/.venv"
"$UV_BIN" pip install --python "$RELEASE_DIR/.venv/bin/python" -e "$RELEASE_DIR[voice]"
sudo chown -R headroom:headroom "$RELEASE_DIR"

sudo ln -sfn "$RELEASE_DIR" /opt/headroom-voice/current
sudo cp "$RELEASE_DIR/deploy/headroom-node.service" /etc/systemd/system/headroom-node.service
sudo cp "$RELEASE_DIR/deploy/headroom-voice.service" /etc/systemd/system/headroom-voice.service
sudo systemctl daemon-reload
sudo systemctl enable headroom-node headroom-voice
sudo systemctl restart headroom-node headroom-voice

# Keep last 2 release directories on disk
ls -1dt "$RELEASES_ROOT"/* 2>/dev/null | tail -n +3 | xargs -r rm -rf
sudo systemctl is-active headroom-node headroom-voice
