#!/usr/bin/env bash
# The bulk draft load run on a fresh stack (v2-2 T28; AC14): `make load-bulk-draft`.
#
#   scripts/load/bulk_draft.sh [--out FILE] [--scan-listings N] [--rows N] [--creation-gate MODE]
#
# Brings up a fresh stack (scripts/e2e/lib/fresh_stack.sh, profile acceptance: its own compose
# project, ports, fake marketplace, API and one worker) with the committed production rate limits.
# Its one extra process env line turns the V2 switch on (LISTING_HEALTH_ENABLED=on, Week 1's one
# switch for XLSX and bulk drafting); it changes no limit. Seeds the local demo tenants (acme,
# bharat) and runs scripts/load/bulk_draft.py with the stack's base URL. The stack and the env
# file are removed on success and failure. Loopback only. Not a required check.
# `--scan-listings N` (M4-01 load, `make load-scan-vs-draft`) also loads the listing-health checks
# (`checks load`, as `make v2-acceptance` does; profile acceptance runs only `platform load`) and
# passes N on: one bulk scan of N drafted listings during a second 200-row draft.
# `--creation-gate score` starts the worker with CREATION_GATE_MODE=score (default off) and loads
# the same checks; `--rows N` is a smaller import, for a short run on a shared machine.
set -euo pipefail
cd "$(dirname "$0")/../.."

out=".e2e/load-bulk-draft.json"
scan=0
rows=200
gate=off
while [ $# -gt 0 ]; do
  case "$1" in
    --out) out="$2"; shift 2 ;;
    --scan-listings) scan="$2"; shift 2 ;;
    --rows) rows="$2"; shift 2 ;;
    --creation-gate) gate="$2"; shift 2 ;;
    *) echo "usage: bulk_draft.sh [--out FILE] [--scan-listings N] [--rows N]" \
      "[--creation-gate off|score]" >&2; exit 2 ;;
  esac
done
case "$scan" in ''|*[!0-9]*) echo "load-bulk-draft: --scan-listings takes a number" >&2; exit 2 ;; esac
case "$gate" in off|score) ;; *) echo "load-bulk-draft: --creation-gate is off or score" >&2; exit 2 ;; esac

stack=""
env_file="$(mktemp)"
cleanup() {
  if [ -n "$stack" ]; then scripts/e2e/lib/fresh_stack.sh down "$stack" || true; fi
  rm -f "$env_file"
}
trap cleanup EXIT

printf '%s\n' "LISTING_HEALTH_ENABLED=on" >"$env_file"
[ "$gate" = off ] || echo "CREATION_GATE_MODE=$gate" >>"$env_file"
stack="$(FRESH_ENV_FILE="$env_file" scripts/e2e/lib/fresh_stack.sh up --profile acceptance |
  sed -n 's/^STACK_DIR=//p' | tail -1)"
[ -n "$stack" ] || { echo "load-bulk-draft: the fresh stack did not come up" >&2; exit 1; }
set -a
# shellcheck disable=SC1091
. "$stack/env"
set +a
case "$base_url" in
  http://127.0.0.1:*|http://localhost:*) ;;
  *) echo "load-bulk-draft: refusing a non-local base URL $base_url" >&2; exit 2 ;;
esac
APP_ROLE=migrate uv run --frozen python -m app.cli seed --profile demo >&2
if [ "$scan" -gt 0 ] || [ "$gate" != off ]; then
  APP_ROLE=migrate uv run --frozen python -m app.cli checks load >&2
fi

started="$(date +%s)"
status=0
uv run --frozen python scripts/load/bulk_draft.py --base-url "$base_url" --out "$out" \
  --scan-listings "$scan" --rows "$rows" --creation-gate "$gate" || status=$?
echo "load-bulk-draft: elapsed $(( $(date +%s) - started )) s, status=$status"
exit "$status"
