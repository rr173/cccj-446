#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if [[ "${1:-}" == "server" ]]; then
  shift
  exec python3 -m battery_billing.server --db data/billing.db "$@"
fi

if [[ "${1:-}" == "cross" ]]; then
  shift
  exec python3 scripts/cross_station_demo.py "$@"
fi

if [[ "${1:-}" == "dispatch" ]]; then
  shift
  exec python3 scripts/dispatch_demo.py "$@"
fi

if [[ "${1:-}" == "linework" ]]; then
  shift
  exec scripts/linework_curl_demo.sh "$@"
fi

if [[ "${1:-}" == "linework-py" ]]; then
  shift
  exec python3 scripts/work_permit_demo.py "$@"
fi

exec python3 scripts/timeline_demo.py "$@"
