#!/bin/bash
# Keep the phone's Wi-Fi connection separate from wired pairing.
set -euo pipefail

app=$(cd "$(dirname "$0")/.." && pwd)
id=$(python3 "$app/scanner_identity.py")
name="filmkorn-scanner-$id"
conf=/etc/avahi/avahi-daemon.conf
service=/etc/avahi/services/filmkorn.service
if ! grep -qx '\[server\]' "$conf" ||
    grep -E '^[[:space:]]*allow-interfaces[[:space:]]*=' "$conf" | grep -Evq '=[[:space:]]*eth0[[:space:]]*$'; then
    if [[ -f "$service" ]] && grep -Fq '<type>_filmkorn._tcp</type>' "$service"; then
        rm -f "$service"
    fi
    echo "Leaving custom Avahi interface settings unchanged. Wired discovery requires eth0." >&2
    exit 0
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$conf" "$work/original"
awk -v name="$name" '
    /^[[:space:]]*(host-name|allow-interfaces)[[:space:]]*=/ { next }
    { print }
    /^\[server\]$/ { print "host-name=" name; print "allow-interfaces=eth0" }
' "$conf" > "$work/conf"

git_cmd=(git -c safe.directory="$(dirname "$app")" -C "$app")
version=$("${git_cmd[@]}" describe --tags --exact-match --exclude='notify-*' 2>/dev/null ||
          "${git_cmd[@]}" rev-parse --short HEAD || echo unknown)
[[ "$version" =~ ^[a-zA-Z0-9._+-]{1,64}$ ]] || version=unknown
available=$(sudo -H -u pi python3 -B "$app/pairing/manage.py" available)
[[ "$available" =~ ^[01]$ ]] || exit 1
cat > "$work/service" <<EOF
<?xml version="1.0" standalone="no"?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name>$name</name>
  <service protocol="ipv4">
    <type>_filmkorn._tcp</type>
    <port>22</port>
    <txt-record>id=$id</txt-record>
    <txt-record>version=$version</txt-record>
    <txt-record>available=$available</txt-record>
  </service>
</service-group>
EOF

# Avahi watches the service directory. Only restart it for hostname or
# interface changes, so pairing updates don't interrupt name resolution.
if ! cmp -s "$work/conf" "$conf"; then
    if ! install -m 0644 "$work/conf" "$conf" || ! systemctl try-restart avahi-daemon.service; then
        cp "$work/original" "$conf"
        systemctl restart avahi-daemon.service
        exit 1
    fi
fi
if ! cmp -s "$work/service" "$service"; then
    mkdir -p "$(dirname "$service")"
    install -m 0644 "$work/service" "$service.new"
    mv "$service.new" "$service"
fi
