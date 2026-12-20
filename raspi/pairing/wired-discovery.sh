#!/bin/bash
# Keep wlan0 reconnects from renaming the scanner on the pairing cable.
set -euo pipefail

conf=/etc/avahi/avahi-daemon.conf
if grep -Eq '^[[:space:]]*allow-interfaces[[:space:]]*=[[:space:]]*eth0[[:space:]]*$' "$conf"; then
    exit 0
fi
if ! grep -qx '\[server\]' "$conf" || grep -Eq '^[[:space:]]*allow-interfaces[[:space:]]*=' "$conf"; then
    echo "Leaving custom Avahi interface settings unchanged." >&2
    exit 0
fi

backup=$(mktemp)
trap 'rm -f "$backup"' EXIT
cp "$conf" "$backup"
sed -i '/^\[server\]$/a allow-interfaces=eth0' "$conf"
if ! systemctl try-restart avahi-daemon.service; then
    cp "$backup" "$conf"
    systemctl restart avahi-daemon.service
    exit 1
fi
