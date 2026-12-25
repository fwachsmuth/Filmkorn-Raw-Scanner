#!/bin/bash
set -euo pipefail

# The service installer handles Polkit and wired discovery. Older updaters
# flash directly, so check the firmware and saved EEPROM before installation.
if [[ ${1:-} != --managed ]]; then
    python3 -B raspi/controller_firmware.py --power-on --check
fi

if [[ -z ${FILMKORN_UPDATE_DISPLAY:-} ]]; then
    python3 -B raspi/update_progress.py services || true
fi
