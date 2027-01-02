#!/usr/bin/env bash
# Exercise the release image build without SSH or a physical scanner.
set -euo pipefail
cd "$(dirname "$0")"
docker build -q -t filmkorn-imager pishrink
docker run --rm -i --entrypoint bash -v "$PWD/pishrink:/scripts:ro" \
  -v "$PWD/../../../raspi/ota-updating/boot_settings.py:/usr/local/bin/boot_settings.py:ro" \
  --tmpfs /fixture/boot/firmware filmkorn-imager -s <<'TEST'
set -euo pipefail
source /scripts/capture.sh
cd /fixture
app=home/pi/Filmkorn-Raw-Scanner/raspi
profiles=etc/NetworkManager/system-connections
mkdir -p etc/avahi/services etc/ssh/sshd_config.d var/lib/dbus var/lib/filmkorn
echo 'pi:x:1000:1000::/home/pi:/bin/bash' > etc/passwd
echo 'pi:private-scanner-data:19700:0:99999:7:::' > etc/shadow
echo 'pi:private-scanner-data::' > etc/gshadow
for file in etc/shadow- etc/gshadow- etc/machine-id var/lib/dbus/machine-id \
    var/lib/filmkorn/otp_expires_at etc/ssh/sshd_config.d/filmkorn-password.conf; do
  echo 'private-test-data' > "$file"
done
echo 'host-name=filmkorn-scanner-0123456789abcdef' > etc/avahi/avahi-daemon.conf
echo 'id=0123456789abcdef' > etc/avahi/services/filmkorn.service
mkdir -p home/pi/.config/filmkorn/tmp "$profiles" etc/.git/objects etc/ssh home/pi/.ssh root var/lib/filmkorn-imaging var/lib/NetworkManager \
  "$app"/{scanner-helpers,systemd} etc/wpa_supplicant usr/share/dbus-1/system.d
mkdir -p home/pi/.arduino15 home/pi/bin var/lib/apt/lists
for path in home/pi/.arduino15/package_index.json home/pi/bin/arduino-cli var/lib/apt/lists/test-index; do
  echo 'excluded-build-cache' > "$path"
done
private_state=(
  home/pi/.ssh/filmkorn_{owner.json,transaction.json,quarantine}
  var/lib/filmkorn/controller/pending.eep var/lib/filmkorn/update/status.json var/lib/filmkorn/boot/cmdline.test.bak
)
mkdir -p var/lib/filmkorn/{controller,update,boot}
for path in "${private_state[@]}"; do
  echo 'private-controller-data' > "$path"
done
for file in "$profiles/Home Wi-Fi.nmconnection" "$profiles/.hidden" "$profiles/legacy" \
  "$app/.wifi_networks" 'etc/.git/objects/history' var/lib/filmkorn-imaging/imaging-config.tgz \
  etc/wpa_supplicant/wpa_supplicant.conf boot/firmware/wpa_supplicant.conf; do
  printf '[wifi-security]\npsk=synthetic-test-secret\n' > "$file"
done
for file in home/pi/.config/filmkorn/{remote.key,tmp/key,update-notice.json} "$app"/{.exposure_lock,.exposure_lock.tmp,.awb_mode,.filmend_mode,.scan_target_mode}; do
  echo 'private-scanner-data' > "$file"
done
for file in home/pi/.ssh/id_test home/pi/.bash_history etc/ssh/ssh_host_ed25519_key; do
  echo 'private-test-data' > "$file"
done
mkdir -p boot/firmware/overlays
for file in "$app"/{scanner.py,scanner-helpers/filmkorn-firstboot.sh,systemd/filmkorn-firstboot.service} \
  boot/firmware/{bcm2711-rpi-cm4.dtb,overlays/imx477.dtbo} usr/share/dbus-1/system.d/wpa_supplicant.conf; do
  echo 'expected-test-file' > "$file"
done
printf '%s\n' dtparam=i2c_arm=on camera_auto_detect=1 '[cm4]' otg_mode=1 \
  '[cm5]' dtoverlay=dwc2,dr_mode=host '[all]' hdmi_force_hotplug=1 > boot/firmware/config.txt
printf 'console=tty1 systemd.show_status=auto root=PARTUUID=abc12345-02 rootwait systemd.show_status=false\r\n' > boot/firmware/cmdline.txt
while read -r mode src dest; do
  echo "fixture $src" > "$app/$src"
  install -Dm "$mode" "$app/$src" "$dest"
done < <(service_files)
links=etc/systemd/system/multi-user.target.wants
mkdir -p "$links"
if verify_services 2>/error; then exit 1; fi
grep -q 'Enable filmkorn-scanner.service' /error
for name in filmkorn-{scanner,ramdisk,lsyncd,otp-schedule,system-update}.service; do
  ln -s "../$name" "$links/$name"
done
ln -sfn /dev/null "$links/filmkorn-scanner.service"
if verify_services 2>/error; then exit 1; fi
ln -sfn /etc/systemd/system/filmkorn-scanner.service "$links/filmkorn-scanner.service"
verify_services
otp=usr/local/sbin/filmkorn-otp
mv "$otp" /missing
if verify_services 2>/error; then exit 1; fi
grep -q "$otp" /error
mv /missing "$otp"
chmod 644 "$otp"
if verify_services 2>/error; then exit 1; fi
grep -q "$otp" /error
chmod 755 "$otp"
verify_services
truncate -s 194M /disk
parted -s /disk mklabel msdos mkpart primary fat32 1MiB 65MiB mkpart primary ext4 65MiB 193MiB
header() {
  head -c 512 /disk
  printf '1234-ABCD\n11223344-5566-7788-9900-aabbccddeeff\n'
}
archive_files true true true | tar -xzO > /retained
grep -aq private-test-data /retained
if grep -aEq 'synthetic-test-secret|private-controller-data' /retained; then exit 1; fi
# A stale unit in the archive must also fail the independent check inside Docker.
scanner=etc/systemd/system/filmkorn-scanner.service
echo 'Type=simple' > "$scanner"
if { header; archive_files false false false; } | bash /usr/local/bin/assemble.sh > /rejected 2>/error; then exit 1; fi
grep -q "$scanner" /error
[[ ! -s /rejected ]]
mv /tree /stale
cp "$app/systemd/filmkorn-scanner.service" "$scanner"
{ header; archive_files false false false; } | bash /usr/local/bin/assemble.sh | gzip -dc > /result
[[ $(stat -c%s /result) == $((193 * 1024 * 1024)) ]]
cmp -n 512 /result /disk
if grep -aEq 'private-test-data|private-scanner-data|private-controller-data|excluded-build-cache|synthetic-test-secret|[=-]0123456789abcdef' /result; then exit 1; fi
printf 'console=tty1 root=PARTUUID=abc12345-02 rootwait systemd.show_status=false\n' > /expected-cmdline
mtype -i /result@@1M ::cmdline.txt | cmp /expected-cmdline -
printf '%s\n' dtparam=i2c_arm=on camera_auto_detect=1 '[cm4]' otg_mode=1 camera_auto_detect=0 \
  dtoverlay=imx477 '[cm5]' dtoverlay=dwc2,dr_mode=host '[all]' hdmi_force_hotplug=1 > /expected-config
mtype -i /result@@1M ::config.txt | cmp /expected-config -
dd if=/result of=/rootfs bs=1M skip=65 status=none
debugfs -R "cat /etc/shadow" /rootfs | grep -q '^pi:!:19700:'
debugfs -R 'stat /etc/machine-id' /rootfs | grep -q 'Size: 0$'
debugfs -R "cat /$app/scanner.py" /rootfs | grep -q expected-test-file
debugfs -R 'cat /usr/share/dbus-1/system.d/wpa_supplicant.conf' /rootfs | grep -q expected-test-file
debugfs -R "ls -p /$profiles" /rootfs | grep -q '/\./'
grep -q synthetic-test-secret "$profiles/Home Wi-Fi.nmconnection"
# Simulate a broken source filter. The independent check must reject the archive.
mv /tree /checked
if { header; tar -czf - .; } | bash /usr/local/bin/assemble.sh > /rejected 2>/error; then exit 1; fi
grep -q 'Found private network' /error
[[ ! -s /rejected ]]
for path in "${private_state[@]}" home/pi/.config/filmkorn/remote.key "$app/.exposure_lock" etc/shadow- etc/machine-id \
    var/lib/dbus/machine-id var/lib/filmkorn/otp_expires_at etc/ssh/sshd_config.d/filmkorn-password.conf; do
  mv /tree "/unfiltered-${path//\//-}"
  mkdir -p "/injection/$(dirname "$path")"
  cp "$path" "/injection/$path"
  archive_files false false false | gzip -dc > /clean.tar
  tar -rf /clean.tar -C /injection "./$path"
  if { header; gzip -c /clean.tar; } | bash /usr/local/bin/assemble.sh > /rejected 2>/error; then exit 1; fi
  grep -q 'Found private network' /error
  [[ ! -s /rejected ]]
done
mv /tree /unfiltered
cp "$profiles/Home Wi-Fi.nmconnection" home/pi/renamed-backup
if { header; archive_files false false false; } | bash /usr/local/bin/assemble.sh > /rejected 2>/error; then exit 1; fi
grep -q 'Found private network' /error
[[ ! -s /rejected ]]
echo 'Image privacy and filesystem checks passed.'
TEST
