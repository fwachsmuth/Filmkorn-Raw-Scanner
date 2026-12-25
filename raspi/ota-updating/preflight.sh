#!/bin/bash
set -euo pipefail

# Runs after git checkout and before flashing.
# Use this for checks that depend on the checked-out version
# (e.g., required files, config validation, network tests),
# and for installing packages or system-wide config changes.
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

# --- WiFi Captive Portal Dependencies ---
# Install packages required for the WiFi setup captive portal feature

WIFI_PORTAL_PACKAGES=(
    hostapd     # WiFi access point daemon
    dnsmasq     # DHCP/DNS for captive portal
    python3-flask  # Web framework for portal
)

# Check if any packages need to be installed
PACKAGES_TO_INSTALL=()
for pkg in "${WIFI_PORTAL_PACKAGES[@]}"; do
    if ! dpkg -l "$pkg" 2>/dev/null | grep -q "^ii"; then
        PACKAGES_TO_INSTALL+=("$pkg")
    fi
done

if [ ${#PACKAGES_TO_INSTALL[@]} -gt 0 ]; then
    log "preflight: installing WiFi portal packages: ${PACKAGES_TO_INSTALL[*]}"
    
    # Update package lists
    apt-get update -qq
    
    # Install packages
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        "${PACKAGES_TO_INSTALL[@]}"
    
    log "preflight: packages installed successfully"
else
    log "preflight: WiFi portal packages already installed"
fi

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
