#!/usr/bin/env bash
# One-command install on a fresh Ubuntu/Debian server (e.g. Google Cloud e2-micro).
# In the server's terminal run:
#   curl -fsSL https://raw.githubusercontent.com/68ayc/radar/main/deploy/quickstart.sh | bash
set -euo pipefail

sudo apt-get update -y
sudo apt-get install -y git python3 python3-venv

if [ ! -d "$HOME/radar" ]; then
  git clone https://github.com/68ayc/radar.git "$HOME/radar"
fi
cd "$HOME/radar"
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

# Interactive: tests your free AI keys, sets your Obsidian vault, writes .env and config.yaml
.venv/bin/python setup.py < /dev/tty

# Installs Radar as a service that runs 24/7 and restarts on its own
sudo bash deploy/install.sh
echo "All set. Radar is running. Logs: sudo journalctl -u radar -f"
