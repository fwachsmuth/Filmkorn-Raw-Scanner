#!/bin/bash
set -euo pipefail

cd /home/pi/Filmkorn-Raw-Scanner
source raspi/systemd/storage-guard.sh
storage_guard update
# Load the whole installer before checkout replaces the working tree.
exec python3 -B raspi/ota-updating/install.py "$@"
