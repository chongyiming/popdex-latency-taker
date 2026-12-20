#!/usr/bin/env bash
# One-time setup on a new AWS machine (Amazon Linux 2023 or Ubuntu 24.04). From the project folder:
#     bash deploy/setup_ec2.sh
# Installs Python 3.11+ and chrony, points chrony at the Amazon Time Sync Service,
# creates .venv with the pinned packages, and runs the unit tests. Needs no keys.
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, without sudo: it calls sudo itself" >&2; exit 1; }

echo "== 1/4 system packages"
if command -v dnf >/dev/null 2>&1; then  # Amazon Linux 2023
  sudo dnf install -y python3.12 python3.12-pip chrony tmux \
    || sudo dnf install -y python3.11 python3.11-pip chrony tmux
  PY="$(command -v python3.12 || command -v python3.11)"
  CHRONY_CONF=/etc/chrony.conf
  CHRONY_SERVICE=chronyd
elif command -v apt-get >/dev/null 2>&1; then  # Ubuntu
  sudo env DEBIAN_FRONTEND=noninteractive apt-get update -y
  sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y python3-venv chrony tmux
  PY="$(command -v python3)"
  CHRONY_CONF=/etc/chrony/chrony.conf
  CHRONY_SERVICE=chrony
else
  echo "Unsupported system: use Amazon Linux 2023 or Ubuntu 24.04" >&2
  exit 1
fi
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "Python 3.11 or newer is needed, found: $("$PY" --version)" >&2; exit 1; }

echo "== 2/4 time sync: chrony with the Amazon Time Sync Service (169.254.169.123)"
if ! sudo grep -rqs '169.254.169.123' /etc/chrony.conf /etc/chrony.d /etc/chrony; then
  echo 'server 169.254.169.123 prefer iburst minpoll 4 maxpoll 4' | sudo tee -a "$CHRONY_CONF" >/dev/null
  sudo systemctl restart "$CHRONY_SERVICE"
fi
sudo systemctl enable --now "$CHRONY_SERVICE"
chronyc waitsync 12 0.005 0 5 >/dev/null 2>&1 || true  # wait up to a minute for the clock to settle

echo "== 3/4 Python environment (.venv)"
"$PY" -m venv .venv
.venv/bin/pip install -q -r requirements.txt

echo "== 4/4 unit tests"
.venv/bin/python -m unittest discover -s tests -t .

echo
chronyc tracking | grep -E 'Reference ID|System time' || true
echo
echo "Setup done. 'System time' above should be under 0.001 seconds."
echo "Next, measure latency for 10 minutes:"
echo "    .venv/bin/python -m popdex_taker probe --duration 600"
