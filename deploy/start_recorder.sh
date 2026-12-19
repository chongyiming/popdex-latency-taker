#!/usr/bin/env bash
# Start (or restart, for example after git pull) the market data recorder as a systemd service.
# It keeps recording after you log out, restarts itself if it stops, and starts again after a reboot.
#     bash deploy/start_recorder.sh
# Stop it for good:   sudo systemctl disable --now popdex-record
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, without sudo: it calls sudo itself" >&2; exit 1; }
DIR="$(pwd)"
USER_NAME="$(id -un)"
[ -x .venv/bin/python ] || { echo "Run 'bash deploy/setup_ec2.sh' first" >&2; exit 1; }

# the unit file is written for /home/ec2-user/popdex-latency-taker: fill in this machine's user and folder
sed -e "s|^User=.*|User=${USER_NAME}|" \
    -e "s|/home/ec2-user/popdex-latency-taker|${DIR}|g" \
    deploy/popdex-record.service | sudo tee /etc/systemd/system/popdex-record.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable popdex-record
sudo systemctl restart popdex-record
sleep 3
systemctl --no-pager --lines=5 status popdex-record || true
echo
echo "Recording to ${DIR}/data"
echo "Watch the log (Ctrl-C only stops watching):   journalctl -u popdex-record -f"
echo "After 24 hours, check the data:                .venv/bin/python -m popdex_taker summary"
