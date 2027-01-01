#!/usr/bin/env bash
# Build and (re)start the service on the server. Run from the repo root on the Mac:
#   deploy/deploy.sh [ssh-host]   (default: $WOW_AH_HOST, else the SSH alias wow-ah)
set -euo pipefail
cd "$(dirname "$0")/.."
# Local settings (WOW_AH_HOST, WOW_DIR), not in git: see .env.example
if [ -f .env ]; then set -a; . ./.env; set +a; fi
HOST="${1:-${WOW_AH_HOST:-wow-ah}}"
rsync -a --delete --exclude .git --exclude bench --exclude '__pycache__' --exclude .env --exclude CLAUDE.local.md --exclude DESIGN.md ./ "$HOST:wow-ah-advisor/"
ssh "$HOST" 'bash -s' <<'REMOTE'
set -euo pipefail
cd ~/wow-ah-advisor
mkdir -p ~/wow-ah-data ~/.config/containers/systemd
podman build -q -t localhost/wow-ah:latest .
cp deploy/wow-ah.container ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user restart wow-ah.service
sleep 3
systemctl --user --no-pager status wow-ah.service | head -5
# Drop superseded wow-ah builds (untagged images with our entrypoint); other projects'
# dangling images on the host are left alone.
for id in $(podman images -q --filter dangling=true); do
  if [ "$(podman image inspect -f '{{.Config.Entrypoint}}' "$id")" = "[wow-ah]" ]; then
    podman rmi "$id" >/dev/null 2>&1 || true
  fi
done
REMOTE
