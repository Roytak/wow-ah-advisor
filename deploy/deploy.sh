#!/usr/bin/env bash
# Build and (re)start the service on the server. Run from the repo root on the Mac:
#   deploy/deploy.sh [ssh-host]
set -euo pipefail
HOST="${1:-wow-ah}"
rsync -a --delete --exclude .git --exclude bench --exclude '__pycache__' ./ "$HOST:wow-ah-advisor/"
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
REMOTE
