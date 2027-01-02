#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "${SCRIPT_DIR}/storage-guard.sh"
storage_guard install

# The 1.0–1.2 updater restores Git on failure, but cannot restore installed
# files. Wrap its final step while its checkout and exit trap are still live.
if [[ $# == 0 && $EUID == 0 ]] && systemctl is-active --quiet filmkorn-update.service; then
  exec python3 -B "${SCRIPT_DIR}/../ota-updating/install.py" --legacy-services
fi

###
### RAM disk (/mnt/ramdisk)
###
echo "Installing RAM disk service (/mnt/ramdisk)"

sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/create_ramdisk.sh" \
  /usr/local/sbin/filmkorn-create-ramdisk.sh

sudo install -m 0644 "${SCRIPT_DIR}/filmkorn-ramdisk.service" \
  /etc/systemd/system/filmkorn-ramdisk.service

sudo systemctl daemon-reload
sudo systemctl enable filmkorn-ramdisk.service
sudo systemctl start filmkorn-ramdisk.service
storage_guard update

# Check the card before SSH accepts logins on the next boot.
sudo install -D -m 0644 "${SCRIPT_DIR}/filmkorn-pairing.conf" \
  /etc/systemd/system/ssh.service.d/filmkorn-pairing.conf

# Set up wired pairing for manual installs as well as OTA updates.
sudo bash "${SCRIPT_DIR}/../pairing/wired-discovery.sh"

###
### USB auto-mount (largest exfat/ext*)
###
echo "Installing USB auto-mount (largest exfat/ext*)"

sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/mount-largest-usb.sh" \
  /usr/local/sbin/mount-largest-usb.sh

sudo install -m 0644 "${SCRIPT_DIR}/usb-mount-largest@.service" \
  /etc/systemd/system/usb-mount-largest@.service

sudo install -m 0644 "${SCRIPT_DIR}/usb-umount@.service" \
  /etc/systemd/system/usb-umount@.service

sudo install -m 0644 "${SCRIPT_DIR}/99-usb-mount-largest.rules" \
  /etc/udev/rules.d/99-usb-mount-largest.rules

sudo systemctl daemon-reload
sudo udevadm control --reload-rules

# retrigger add events so mounts happen immediately
sudo udevadm trigger --subsystem-match=block --action=add

echo "USB auto-mount installed and retriggered."

###
### OTP pairing expiry helper
###
echo "Installing OTP pairing expiry helpers"

sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/filmkorn_otp.py" \
  /usr/local/sbin/filmkorn-otp
sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/filmkorn-otp-revoke.sh" \
  /usr/local/sbin/filmkorn-otp-revoke.sh
sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/filmkorn-otp-schedule.sh" \
  /usr/local/sbin/filmkorn-otp-schedule.sh

sudo install -m 0644 "${SCRIPT_DIR}/filmkorn-otp-schedule.service" \
  /etc/systemd/system/filmkorn-otp-schedule.service

sudo install -m 0644 "${SCRIPT_DIR}/filmkorn-wifi@.service" \
  /etc/systemd/system/filmkorn-wifi@.service

sudo install -D -m 0644 "${SCRIPT_DIR}/filmkorn-otp.conf" \
  /etc/systemd/system/ssh.service.d/filmkorn-otp.conf

sudo /usr/local/sbin/filmkorn-otp migrate
sudo systemctl daemon-reload
sudo systemctl enable filmkorn-otp-schedule.service
sudo systemctl start filmkorn-otp-schedule.service

# Stage the recovery entry point in root-owned storage before either
# service can start. The public key must arrive in an earlier firmware.
sudo install -m 0755 "$SCRIPT_DIR/../system_update.py" /usr/local/sbin/filmkorn-system-update
sudo install -m 0644 "$SCRIPT_DIR/filmkorn-system-update.service" \
  /etc/systemd/system/filmkorn-system-update.service
signers="$SCRIPT_DIR/../ota-updating/system-signers"
if [[ -f "$signers" && ! -e "$SCRIPT_DIR/../ota-updating/system.json" && ! -e /etc/filmkorn/system-signers ]]; then
  sudo install -D -m 0644 "$signers" /etc/filmkorn/system-signers
fi
sudo python3 -I -B /usr/local/sbin/filmkorn-system-update --record-base
sudo systemctl daemon-reload
sudo systemctl enable filmkorn-system-update.service

###
### filmkorn-scanner.service
###
SERVICE_NAME=filmkorn-scanner.service
SERVICE_SRC="${SCRIPT_DIR}/${SERVICE_NAME}"
SERVICE_DST="/etc/systemd/system/${SERVICE_NAME}"

if [[ ! -f "${SERVICE_SRC}" ]]; then
  echo "ERROR: ${SERVICE_SRC} not found"
  exit 1
fi

echo "Installing ${SERVICE_NAME}"
sudo install -m 0644 "${SERVICE_SRC}" "${SERVICE_DST}"

sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}"

# Restart if already running
sudo systemctl try-restart "${SERVICE_NAME}"

echo
echo "${SERVICE_NAME} installed and restarted (if it was running)"
echo

###
### lsyncd (repo-managed)
###
echo "Disabling SysV lsyncd.service if any"
sudo systemctl disable --now lsyncd.service 2>/dev/null || true
sudo systemctl mask lsyncd.service 2>/dev/null || true

echo "Installing filmkorn-lsyncd.service"
sudo install -m 0644 "${SCRIPT_DIR}/filmkorn-lsyncd.service" \
  /etc/systemd/system/filmkorn-lsyncd.service

sudo systemctl daemon-reload
sudo systemctl enable filmkorn-lsyncd.service
sudo systemctl restart filmkorn-lsyncd.service

###
### Sleep/Wake helper services
###
echo "Installing sleep/wake helper services"

sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/filmkorn-sleep.sh" \
  /usr/local/sbin/filmkorn-sleep.sh
sudo install -m 0755 "${SCRIPT_DIR}/../scanner-helpers/filmkorn-wake.sh" \
  /usr/local/sbin/filmkorn-wake.sh

sudo install -m 0644 "${SCRIPT_DIR}/filmkorn-sleep.service" \
  /etc/systemd/system/filmkorn-sleep.service
sudo install -m 0644 "${SCRIPT_DIR}/filmkorn-wake.service" \
  /etc/systemd/system/filmkorn-wake.service

sudo systemctl daemon-reload
sudo systemctl disable --now filmkorn-sleep.service filmkorn-wake.service || true

###
### Polkit: allow pi to control NetworkManager (for WiFi captive portal)
###
echo "Installing Polkit rule for NetworkManager (WiFi portal)"
sudo install -m 0644 "${SCRIPT_DIR}/50-filmkorn-network-manager.rules" \
  /etc/polkit-1/rules.d/50-filmkorn-network-manager.rules

# Both update paths wait for a successful scanner startup.
if [[ ${1:-} != --defer-boot ]]; then
  sudo python3 -B "${SCRIPT_DIR}/../ota-updating/boot_settings.py"
fi

echo
echo "All services installed and restarted where applicable."
