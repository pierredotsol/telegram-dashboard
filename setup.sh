#!/bin/bash
# One-time setup for your own Telegram Dashboard on a Mac. Run it from this folder: ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"
echo "Installing (about 1 minute). Your browser opens when it is ready."
python3 -m venv .venv
.venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements.txt
exec .venv/bin/python setup.py
