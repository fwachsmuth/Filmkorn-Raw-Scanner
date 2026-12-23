#!/bin/bash
# Runs inside a disposable Linux container. Keep all diagnostics off stdout.
set -euo pipefail
mkdir /tree
cd /tree
dd bs=512 count=1 iflag=fullblock of=/mbr status=none
read -r boot_id
read -r root_id
[[ "$boot_id" =~ ^[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}$ &&
   "$root_id" =~ ^[0-9A-Fa-f-]{36}$ ]]

# Raspberry Pi OS uses a DOS partition table and 512-byte sectors.
field() { od -An -tu"$2" -j "$1" -N "$2" /mbr | tr -d ' '; }
boot_start=$(field 454 4)
boot_size=$(field 458 4)
root_start=$(field 470 4)
root_size=$(field 474 4)
if (( $(field 510 2) != 43605 || $(field 450 1) != 12 || $(field 466 1) != 131 ||
      $(field 482 1) || $(field 498 1) || boot_start < 1 ||
      boot_size < 65536 || boot_start + boot_size > root_start || root_size < 131072 )); then
  echo "Unsupported partition table. Expected FAT32 followed by ext4." >&2
  exit 1
fi

tar --numeric-owner --acls --xattrs --xattrs-include='*' -xzpf -
app=home/pi/Filmkorn-Raw-Scanner/raspi
boot=boot/firmware
test -s "$boot/cmdline.txt"
test -s "$boot/config.txt"
test -s "$app/scanner.py"
source /usr/local/bin/capture.sh
verify_services
if [[ -n "${1:-}" ]]; then
  hex=home/pi/Filmkorn-Raw-Scanner/scan-controller/build/arduino.avr.pro/scan-controller.ino.with_bootloader.hex
  [[ "$(sha256sum "$hex")" == "$1  $hex" ]] || { echo "Controller HEX changed during capture." >&2; exit 1; }
fi

# Fail closed if a profile or recovery copy slipped through the source filter.
find . \( -name 'system-connections*' -o -name '*.nmconnection*' -o \
          -name '.wifi_networks*' -o -path './etc/wpa_supplicant/*.conf*' -o \
          -path '*/.config/filmkorn' -o -name '.exposure_lock*' -o \
          -path './home/pi/.ssh/filmkorn_owner.json*' -o -path './home/pi/.ssh/filmkorn_transaction.json*' -o \
          -path './home/pi/.ssh/filmkorn_quarantine*' -o -path './var/lib/filmkorn/*' -o \
          -name 'filmkorn-password.conf*' -o -name 'otp_expires_at*' -o \
          -path './etc/shadow-*' -o -path './etc/gshadow-*' -o -name 'machine-id' -o \
          -name 'imaging-*.tgz' -o -path './etc/.git' \) -print -quit > /unexpected
# Also catch profiles copied under another name and legacy interfaces files.
# Only grep's "no match" status is safe. Never print a matching line.
status=0
grep -rIqE '^[[:space:]]*(psk[[:space:]]*=|wpa-psk[[:space:]]+)' \
  etc home root boot var/lib/NetworkManager > /dev/null 2>&1 || status=$?
if [[ -s /unexpected || "$status" != 1 ]]; then
  echo "Found private network or backup data. Image creation stopped." >&2
  exit 1
fi
# Keep account names and permissions, but ship no source passwords, even locked hashes.
for db in etc/shadow etc/gshadow; do
  [[ -s "$db" && ! -L "$db" ]]
  awk -F: 'BEGIN {OFS=":"} NF < 3 {exit 1} {$2="!"; print}' "$db" > /locked
  cat /locked > "$db"
done
awk -F: '$1=="pi" && $2=="!" {pi=1} END {exit !pi}' etc/shadow
awk -F: '$2!="x" && $2!="!" && $2!="*" {exit 1}' etc/passwd
install -m 0444 /dev/null etc/machine-id
mkdir -p var/lib/dbus
ln -s /etc/machine-id var/lib/dbus/machine-id
install -d -m 700 etc/NetworkManager/system-connections
# The destination Pi supplies its own Bonjour identity on first boot.
rm -f etc/avahi/services/filmkorn.service etc/avahi/services/filmkorn.service.new
if [[ -f etc/avahi/avahi-daemon.conf ]]; then
  sed -Ei '/^host-name=filmkorn-scanner-[0-9a-f]{16}$/d' etc/avahi/avahi-daemon.conf
fi
install -Dm755 "$app/scanner-helpers/filmkorn-firstboot.sh" usr/local/sbin/filmkorn-firstboot.sh
install -Dm644 "$app/systemd/filmkorn-firstboot.service" etc/systemd/system/filmkorn-firstboot.service
mkdir -p etc/systemd/system/multi-user.target.wants
ln -sfn ../filmkorn-firstboot.service etc/systemd/system/multi-user.target.wants/filmkorn-firstboot.service
ln -sfn lsyncd-local-hd.conf "$app/lsyncd.active.conf"

# Late systemd messages on tty1 show through beside the camera preview.
sed -Ei '1 {
  s/[[:space:]]*$/ /
  :remove_status
  s/(^|[[:blank:]])systemd\.show_status(=[^[:blank:]]*)?[[:blank:]]/\1/
  t remove_status
  s/$/systemd.show_status=false/
}' "$boot/cmdline.txt"

# Fresh filesystems exclude deleted files, the old journal and unused sectors.
truncate -s "$((boot_size * 512))" /boot.fat
mkfs.fat -F 32 -n bootfs -i "${boot_id/-/}" -h "$boot_start" /boot.fat >&2
mv "$boot" /firmware
mkdir "$boot"
shopt -s dotglob
mcopy -i /boot.fat -s /firmware/* ::/
fsck.fat -n /boot.fat >&2
truncate -s "$((root_size * 512))" /root.ext4
mkfs.ext4 -q -F -U "$root_id" -L rootfs -d . /root.ext4 >&2
e2fsck -fn /root.ext4 >&2
{
  cat /mbr
  head -c "$(((boot_start - 1) * 512))" /dev/zero
  cat /boot.fat
  head -c "$(((root_start - boot_start - boot_size) * 512))" /dev/zero
  cat /root.ext4
} | pigz -1
