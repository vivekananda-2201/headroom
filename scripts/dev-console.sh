#!/usr/bin/env bash
set -euo pipefail

# Headroom Control Center local launcher (zero hardcoded hosts/credentials).
# 1. Start an SSH tunnel to your Primary VM in another terminal:
#      ssh -N -L 8090:127.0.0.1:8090 <user>@<primary-host>
# 2. Optionally configure ui/.env.local with HEADROOM_TARGET & HEADROOM_ADMIN_TOKEN.
# 3. Run this script: ./scripts/dev-console.sh

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UI_DIR="${ROOT_DIR}/ui"
TARGET="${HEADROOM_TARGET:-http://127.0.0.1:8090}"

if [[ -f "${UI_DIR}/.env.local" ]]; then
  # shellcheck disable=SC1090
  source <(grep -E '^[A-Z_]+=' "${UI_DIR}/.env.local" || true)
  TARGET="${HEADROOM_TARGET:-$TARGET}"
fi

if ! curl -sf --max-time 2 "${TARGET}/v1/health" >/dev/null 2>&1; then
  echo "WARNING: ${TARGET}/v1/health is not reachable yet."
  echo "Start an SSH tunnel first:"
  echo "  ssh -N -L 8090:127.0.0.1:8090 <user>@<primary-host>"
  echo "Or point HEADROOM_TARGET in ui/.env.local to your Tailscale/private endpoint."
fi

if [[ ! -d "${UI_DIR}/node_modules" ]]; then
  pnpm --dir "${UI_DIR}" install
fi

exec pnpm --dir "${UI_DIR}" run dev -- --host 0.0.0.0 --port 5173
