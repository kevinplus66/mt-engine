#!/usr/bin/env bash
set -euo pipefail

# Read-only curl smoke verifier for MT-Engine.
# Checks /health, /api/status, /api/home/media-wall, /api/auto-delete/status,
# /api/pilot/stats, and optionally /api/pilot/dry-run.
# Usage:
#   ./scripts/verify-deploy.sh [--base-url http://127.0.0.1:5050]
# Optional environment:
#   VERIFY_PILOT_DRY_RUN=1      Include /api/pilot/dry-run.
#   VERIFY_TIMEOUT_SECONDS=90   Health wait timeout.
BASE_URL="${VERIFY_BASE_URL:-http://127.0.0.1:5050}"
PILOT_DRY_RUN="${VERIFY_PILOT_DRY_RUN:-0}"
TIMEOUT_SECONDS="${VERIFY_TIMEOUT_SECONDS:-90}"

print_usage() {
  cat >&2 <<'USAGE'
Usage: ./scripts/verify-deploy.sh [options]

Options:
  --base-url URL       Base URL to verify (default: http://127.0.0.1:5050)
  --pilot-dry-run      Also check read-only /api/pilot/dry-run
  --timeout SECONDS    Seconds to wait for /health (default: 90)
  -h, --help           Show this help
USAGE
}

while (($#)); do
  case "$1" in
    --base-url)
      BASE_URL="${2:?--base-url requires a URL}"
      shift 2
      ;;
    --pilot-dry-run)
      PILOT_DRY_RUN=1
      shift
      ;;
    --timeout)
      TIMEOUT_SECONDS="${2:?--timeout requires seconds}"
      shift 2
      ;;
    -h|--help)
      print_usage
      exit 0
      ;;
    *)
      printf "Unknown verifier option: %s\n" "$1" >&2
      print_usage
      exit 2
      ;;
  esac
done

case "${TIMEOUT_SECONDS}" in
  ''|*[!0-9]*)
    printf "VERIFY_TIMEOUT_SECONDS/--timeout must be an integer number of seconds.\n" >&2
    exit 2
    ;;
esac

BASE_URL="${BASE_URL%/}"

curl_json() {
  local path="$1"
  local curl_args=(-fsS --max-time 10 -H "Accept: application/json")
  curl "${curl_args[@]}" "${BASE_URL}${path}"
}

validate_payload() {
  local path="$1"
  local body="$2"
  if ! command -v python3 >/dev/null 2>&1; then
    return 0
  fi
  python3 - "$path" "$body" <<'PY'
import json, sys

path, raw = sys.argv[1], sys.argv[2]
data = json.loads(raw)

if path == "/health":
    assert data.get("status") == "ok", f"/health status != ok: {data}"
elif path == "/api/status":
    assert data.get("status") == "ok", f"/api/status status != ok: {data}"
    deps = data.get("dependencies") or {}
    warnings = data.get("warnings") or []
    print(
        f"  status: version={data.get('version')} commit={data.get('commit')} "
        f"qb_ok={deps.get('qbittorrent', {}).get('ok')} "
        f"mteam_ok={deps.get('mteam', {}).get('ok')} warnings={warnings}"
    )
elif path == "/api/home/media-wall":
    assert isinstance(data.get("rails"), list), "/api/home/media-wall missing rails list"
elif path == "/api/auto-delete/status":
    assert "enabled" in data, "/api/auto-delete/status missing enabled field"
elif path == "/api/pilot/stats":
    assert "is_running" in data, "/api/pilot/stats missing is_running field"
PY
}

printf "Waiting for MT-Engine health at %s\n" "${BASE_URL}"
deadline=$((SECONDS + TIMEOUT_SECONDS))
health_body=""
until health_body="$(curl_json "/health" 2>/dev/null)"; do
  if ((SECONDS >= deadline)); then
    printf "MT-Engine deployment verification failed: /health did not become ready within %ss\n" "${TIMEOUT_SECONDS}" >&2
    exit 1
  fi
  sleep 2
done
validate_payload "/health" "${health_body}"

paths=(
  "/api/status"
  "/api/home/media-wall"
  "/api/auto-delete/status"
  "/api/pilot/stats"
)

case "${PILOT_DRY_RUN}" in
  1|true|TRUE|yes|YES)
    paths+=("/api/pilot/dry-run")
    ;;
esac

for path in "${paths[@]}"; do
  printf "Checking %s\n" "${path}"
  body="$(curl_json "${path}")"
  validate_payload "${path}" "${body}"
done

printf "MT-Engine deployment verification passed\n"
