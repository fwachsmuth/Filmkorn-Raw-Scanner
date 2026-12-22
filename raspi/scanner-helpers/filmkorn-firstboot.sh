#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/var/log/filmkorn-firstboot.log"
MARKER_FILE="/var/lib/filmkorn/firstboot.done"

mkdir -p "$(dirname "$LOG_FILE")" "/var/lib/filmkorn"
exec >>"$LOG_FILE" 2>&1

if [[ -f "$MARKER_FILE" ]]; then
  exit 0
fi

echo "firstboot: start $(date -Is)"

if command -v raspi-config >/dev/null 2>&1; then
  echo "firstboot: expanding root filesystem"
  raspi-config nonint do_expand_rootfs || true
else
  echo "firstboot: raspi-config not found; skipping expand"
fi

bash /home/pi/Filmkorn-Raw-Scanner/raspi/pairing/wired-discovery.sh

echo "firstboot: ensuring ssh host keys"
ssh-keygen -A
key=/etc/ssh/ssh_host_ed25519_key
public=$(ssh-keygen -y -P '' -f "$key")
if [[ ! -s "$key.pub" ]] || [[ "$(cut -d' ' -f1,2 "$key.pub")" != "$(cut -d' ' -f1,2 <<< "$public")" ]]; then
  printf '%s\n' "$public" > "$key.pub"
fi
ssh-keygen -lf "$key.pub"
systemctl enable --now ssh
systemctl is-active --quiet ssh

# Create swap file if it doesn't exist (imaging excludes /var/swap to reduce image size)
SWAP_FILE="/var/swap"
SWAP_SIZE_MB=2048
if [ ! -f "$SWAP_FILE" ]; then
  echo "firstboot: creating ${SWAP_SIZE_MB}MB swap file"
  if dd if=/dev/zero of="$SWAP_FILE" bs=1M count="$SWAP_SIZE_MB" status=progress; then
    chmod 600 "$SWAP_FILE"
  else
    echo "firstboot: swap allocation failed"
  fi
  if [[ $(stat -c%s "$SWAP_FILE" || echo 0) -eq $((SWAP_SIZE_MB * 1024 * 1024)) ]] && mkswap "$SWAP_FILE" && swapon "$SWAP_FILE"; then
    if ! grep -q "^$SWAP_FILE" /etc/fstab; then
      echo "$SWAP_FILE none swap sw 0 0" >> /etc/fstab
    fi
  fi
else
  echo "firstboot: swap file already exists"
fi

touch "$MARKER_FILE"
systemctl disable filmkorn-firstboot.service || true

echo "firstboot: done"
