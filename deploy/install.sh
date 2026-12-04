#!/usr/bin/env bash
# Installs Radar as an always-on service on a Linux server (Ubuntu or Oracle Linux).
# Run from inside the unzipped radar folder:  sudo bash deploy/install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo"; exit 1; fi

if command -v apt-get >/dev/null; then
  apt-get update -y && apt-get install -y python3 python3-venv git
elif command -v dnf >/dev/null; then
  dnf install -y python3 git
fi

id radar >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin radar
mkdir -p /opt/radar
cp -r ./*.py requirements.txt /opt/radar/
[ -f /opt/radar/config.yaml ] || cp config.yaml /opt/radar/config.yaml 2>/dev/null || cp config.example.yaml /opt/radar/config.yaml
[ -f /opt/radar/.env ] || cp .env /opt/radar/.env 2>/dev/null || cp .env.example /opt/radar/.env
chmod 600 /opt/radar/.env

python3 -m venv /opt/radar/.venv
/opt/radar/.venv/bin/pip install -q -r /opt/radar/requirements.txt
chown -R radar:radar /opt/radar

cp deploy/radar.service /etc/systemd/system/radar.service
systemctl daemon-reload
systemctl enable --now radar
echo "Radar installed. Logs: sudo journalctl -u radar -f"
