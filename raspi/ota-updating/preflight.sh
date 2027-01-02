#!/bin/bash
set -euo pipefail

# Runs after git checkout and before flashing.
# Use this for checks that depend on the checked-out version
# (e.g., required files, config validation, network tests),
# without changing the installed packages.
# Execution details:
# - Runs as root (systemd-run), not as the pi user.
# - Minimal environment; HOME is /root and PATH may be limited.
# - Working directory is the repo root (/home/pi/Filmkorn-Raw-Scanner).
# - No TTY/interactive input.

log() {
    logger -t "filmkorn-preflight" "$*"
    echo "$*"
}

log "preflight: starting"
# An older updater runs this hook from the new checkout before flashing.
source "$(dirname "${BASH_SOURCE[0]}")/../systemd/storage-guard.sh"
storage_guard update
if [[ $(systemctl show --property=ActiveState --value filmkorn-scanner.service) != inactive ]]; then
    echo "The scanner must stop before updating." >&2
    exit 1
fi

# Older installers first see this release after checkout.
if [[ -z ${FILMKORN_UPDATE_DISPLAY:-} ]]; then
    python3 -B raspi/update_progress.py prepare || true
fi

# System releases require the installed updater to stage and verify the
# transaction before checkout. Older updaters cannot complete the handoff.
if [[ -e raspi/ota-updating/system.json ]] && [[ ${1:-} != --managed || ${FILMKORN_SYSTEM_READY:-} != 1 ]]; then
    python3 -B raspi/update_progress.py prerequisite || true
    log "Install v1.5.0 first in Settings → Maintenance → Firmware update."
    sleep 5  # The old installer immediately replaces this screen with rollback.
    exit 1
fi

# All supported images already provide these packages. Never resolve a
# missing dependency against a changing mirror during a firmware update.
for pkg in hostapd dnsmasq python3-flask; do
    if ! dpkg -l "$pkg" 2>/dev/null | grep -q '^ii '; then
        log "Missing Wi-Fi package $pkg. Use a supported scanner image."
        exit 1
    fi
done

if [[ -z ${FILMKORN_UPDATE_DISPLAY:-} ]]; then
    python3 -B raspi/update_progress.py controller || true
fi

# A legacy updater supplies no arguments and does its own unconditional
# chip erase. Leave no temporary masks for that updater to clean up.
if [[ ${1:-} != --managed ]]; then
    for svc in hostapd dnsmasq; do
        state=$(systemctl is-enabled "$svc") || :
        case "$state" in
            enabled|disabled) systemctl disable --now "$svc" ;;
            masked|masked-runtime|not-found) ;;
            *) echo "Cannot check $svc" >&2; exit 1 ;;
        esac
    done
    storage_guard update
    python3 -B raspi/controller_firmware.py --power-on --prepare
fi

log "preflight: completed"
