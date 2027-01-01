#!/usr/bin/env bash
# Run the unit tests in the container image on the server: deploy/test.sh [ssh-host]
# (default host: $WOW_AH_HOST, else the SSH alias wow-ah)
set -euo pipefail
cd "$(dirname "$0")/.."
# Local settings (WOW_AH_HOST, WOW_DIR), not in git: see .env.example
if [ -f .env ]; then set -a; . ./.env; set +a; fi
HOST="${1:-${WOW_AH_HOST:-wow-ah}}"
rsync -a --delete --exclude .git --exclude bench --exclude '__pycache__' --exclude .env --exclude CLAUDE.local.md --exclude DESIGN.md ./ "$HOST:wow-ah-advisor/"
ssh "$HOST" 'bash -s' <<'REMOTE'
set -euo pipefail
cd ~/wow-ah-advisor
podman build -q -t localhost/wow-ah:test . >/dev/null
podman run --rm --entrypoint sh -v ./tests:/app/tests:ro localhost/wow-ah:test \
  -c "pip install -q --root-user-action=ignore pytest >/dev/null 2>&1; python -m pytest -q /app/tests"
podman rmi -f localhost/wow-ah:test >/dev/null
REMOTE
