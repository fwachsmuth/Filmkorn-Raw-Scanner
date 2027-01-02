#!/usr/bin/env bash
# Exercise both update generations without contacting or rebooting a scanner.
set -euo pipefail
cd "$(dirname "$0")/../../.."
python3 -B -m unittest discover -s raspi/tests -p 'test_ota*.py'
python3 -B -m unittest discover -s raspi/tests -p test_update_storage.py
python3 -B -m unittest discover -s raspi/tests -p test_usb_mount.py
python3 -B -m unittest discover -s raspi/tests -p test_controller_firmware.py

dev="$PWD/host-computer/helper/dev"
bash "$dev/test-raspi-image.sh"

# A scanner starts the updater it already has. Only the hooks and services
# come from the release being installed. Run those scripts in a disposable Pi.
for release in v1.0.0 v1.1.1 v1.2.0; do
  echo "Testing OTA from $release"
  updater="$(git show "refs/tags/${release}:raspi/ota-updating/update.sh")"
  docker run --rm -i --network none --entrypoint bash --tmpfs /boot/firmware \
    -v "$PWD/raspi/systemd:/target/systemd:ro" \
    -v "$PWD/raspi/scanner-helpers:/target/scanner-helpers:ro" \
    -v "$PWD/raspi/ota-updating:/target/ota-updating:ro" \
    -v "$PWD/raspi/system_update.py:/target/system_update.py:ro" \
    -v "$PWD/raspi/scanner_releases.py:/target/scanner_releases.py:ro" \
    -v "$PWD/raspi/update_progress.py:/target/update_progress.py:ro" \
    -v "$PWD/raspi/console_display.py:/target/console_display.py:ro" \
    -v "$dev/pishrink/capture.sh:/capture.sh:ro" \
    -e "UPDATER=$updater" filmkorn-imager -s <<'TEST'
set -euo pipefail
repo=/home/pi/Filmkorn-Raw-Scanner
mkdir -p "$repo" /etc/{systemd/system,polkit-1/rules.d,udev/rules.d}
printf '%s\n' "$UPDATER" > /old-update.sh
printf 'console=tty1 systemd.show_status=auto root=PARTUUID=abc12345-02 rootwait systemd.show_status=false\r\n' > /original
cp /original /boot/firmware/cmdline.txt
printf '%s\n' dtparam=i2c_arm=on camera_auto_detect=1 '[cm4]' otg_mode=1 '[all]' hdmi_force_hotplug=1 > /original-config
cp /original-config /boot/firmware/config.txt
ln -s /bin/true /usr/local/bin/avrdude

# Simulate checkout, GPIO, installed packages and the service manager. Use
# the real service file copies, migration and boot partition mount check.
git() {
  if [[ $1 == checkout ]]; then
    if [[ $2 == -f ]]; then
      mv raspi /failed-checkout
      return 0
    fi
    cp -R /target raspi
    if [[ -e /package-target ]]; then touch raspi/ota-updating/system.json; fi
    echo 'storage_guard() { exec 9</dev/null; }' > raspi/systemd/storage-guard.sh
    mkdir -p scan-controller/build/arduino.avr.pro
    touch scan-controller/build/arduino.avr.pro/scan-controller.ino.with_bootloader.hex
  elif [[ $1 == rev-parse ]]; then
    echo previous
  fi
}
sudo() {
  if [[ $1 == -u ]]; then shift 2; fi
  case "$1" in
    git|install|python3|systemctl) "$@" ;;
    bash) if [[ $2 == */install_services.sh ]]; then "$@"; fi ;;
  esac
}
python3() {
  case "$*" in
    -) cat > /dev/null ;;
    *raspi/controller_firmware.py*) : ;;
    *raspi/update_progress.py*) echo "$3" >> /display-stages ;;
    *) /usr/bin/python3 "$@" ;;
  esac
}
# The legacy installer checks startup from Python as well as the shell.
cat > /usr/local/bin/systemctl <<'MOCK'
#!/bin/bash
set -eu
case "$1" in
  show)
    if [[ $2 == -p ]]; then
      printf 'Type=notify\nActiveState=active\nInvocationID=one\nNRestarts=0\n'
    elif [[ -e /running ]]; then echo active
    else echo inactive; fi ;;
  is-enabled) echo disabled ;;
  enable)
    mkdir -p /etc/systemd/system/multi-user.target.wants
    ln -sfn "../$2" "/etc/systemd/system/multi-user.target.wants/$2" ;;
  stop) if [[ $2 == filmkorn-scanner.service ]]; then rm -f /running; fi ;;
  start) if [[ $2 == filmkorn-scanner.service ]]; then touch /running; fi ;;
  restart)
    if [[ $2 == filmkorn-lsyncd.service && -e /fail-restart ]]; then
      rm /fail-restart
      exit 42
    fi ;;
esac
MOCK
chmod +x /usr/local/bin/systemctl
ln -s /bin/true /usr/local/bin/udevadm
logger() { :; }
dpkg() { echo "ii  $2"; }
export -f git sudo python3 logger dpkg
if [[ $UPDATER == *'trap on_exit EXIT'* ]]; then
  unit=/etc/systemd/system/filmkorn-scanner.service
  echo Type=simple > "$unit"
  # An installed shell updater must refuse a package target before flash.
  touch /package-target
  if bash /old-update.sh v1.5.1; then exit 1; fi
  [[ -d /failed-checkout && -e /running ]]
  grep -qx prerequisite /display-stages
  mv /failed-checkout /rejected-package
  mv /package-target /tested-package
  touch /fail-restart
  if bash /old-update.sh v1.5.0; then exit 1; fi
  [[ -d /failed-checkout && -e /running && ! -e /fail-restart ]]
  grep -qx 'Type=simple' "$unit"
  [[ ! -e /etc/systemd/system/ssh.service.d/filmkorn-pairing.conf ]]
  [[ ! -e /var/lib/filmkorn/update ]]
  cmp /original /boot/firmware/cmdline.txt
  cmp /original-config /boot/firmware/config.txt
  [[ ! -e /var/lib/filmkorn/boot ]]
  : > /display-stages
fi
bash /old-update.sh v1.5.0
printf 'prepare\ncontroller\nservices\n' | cmp - /display-stages
cd /
source /capture.sh
verify_services
# Repeating the migration must leave both files and their first backups intact.
stat -c '%i' /boot/firmware/{cmdline,config}.txt > /boot-inodes
python3 -B "$repo/raspi/ota-updating/boot_settings.py"
stat -c '%i' /boot/firmware/{cmdline,config}.txt | cmp /boot-inodes -
cmp /original /var/lib/filmkorn/boot/cmdline.*.bak
cmp /original-config /var/lib/filmkorn/boot/config.*.bak
printf 'console=tty1 root=PARTUUID=abc12345-02 rootwait systemd.show_status=false\n' | cmp - /boot/firmware/cmdline.txt
printf '%s\n' dtparam=i2c_arm=on camera_auto_detect=1 '[cm4]' otg_mode=1 camera_auto_detect=0 \
  dtoverlay=imx477 '[all]' hdmi_force_hotplug=1 | cmp - /boot/firmware/config.txt
echo "OTA boot settings and installed services match the SD image requirements."
TEST
done
