#!/usr/bin/env bash
# Import the Journalator trade log, plus our auctions as the game listed them (Syndicator),
# from this Mac into the advisor on the server.
#   tools/sync_trades.sh [ssh-host] [import-trades options, e.g. --since 2026-12-28T12:45Z]
# WoW writes the log only on /reload or logout: /reload in game first.
# Re-importing is idempotent (records are keyed by a hash).
set -euo pipefail
HOST="${1:-${WOW_AH_HOST:-wow-ah}}"
shift || true
cd "$(dirname "$0")/.."
python3 -I src/wow_ah/journalator.py |
  python3 -I src/wow_ah/syndicator.py --merge |
  ssh -T "$HOST" podman exec -i wow-ah wow-ah import-trades "$@"
