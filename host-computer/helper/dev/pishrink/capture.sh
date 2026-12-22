# These functions run on the scanner. Only the partition table, filesystem
# identifiers and selected files cross the SSH connection.
archive_files() {
  local keep_ssh="$1" keep_hostkeys="$2" keep_history="$3"
  local app=./home/pi/Filmkorn-Raw-Scanner/raspi
  local -a excluded
  excluded=(
    # Include hidden files and backups in the exclusions. Etckeeper may
    # retain old profiles even after NetworkManager deletes them.
    'system-connections*' '*.nmconnection*' '.wifi_networks*'
    './etc/wpa_supplicant/*.conf*' './etc/wpa_supplicant.conf*'
    './boot/*wpa_supplicant*.conf*' './etc/.git' './etc/netplan/*.yaml*'
    './var/lib/NetworkManager/*' './var/lib/systemd/random-seed'
    './etc/machine-id*' './var/lib/dbus/machine-id*' './var/lib/filmkorn/*'
    './etc/ssh/sshd_config.d/filmkorn-password.conf*' './etc/shadow-*'
    './etc/gshadow-*' './etc/passwd-' './etc/group-' './etc/security/opasswd*'
    './var/lib/filmkorn-imaging*' 'imaging-*.tgz' './var/backups/*'
    './boot/*userconf*' './boot/*firstrun.sh' './boot/*network-config'
    './var/lib/filmkorn/firstboot.done' './var/swap' './zero.fill'
    './var/log/*' './tmp/*' './var/tmp/*' './var/cache/apt/archives/*'
    './run/*' './proc/*' './sys/*' './dev/*' './mnt/*/*' './media/*/*'
    "$app"/{.user_and_host,.scan_destination,.host_path,lsyncd-to-host.conf}
    "$app"/{.locale,.mcu_hex_hash,.motor_calibration,.board_revision}
    "$app"/{scanner.log,.capture_latency,.exposure_lock*,.awb_mode,.filmend_mode,.scan_target_mode}
    ./home/pi/.config/filmkorn ./root/.config/filmkorn
  )
  if [[ "$keep_ssh" != true ]]; then
    excluded+=(./home/pi/.ssh ./root/.ssh)
  fi
  if [[ "$keep_hostkeys" != true ]]; then
    excluded+=('./etc/ssh/ssh_host_*')
  fi
  if [[ "$keep_history" != true ]]; then
    excluded+=(./{home/pi,root}/{.bash_history,.zsh_history,.viminfo,.nano_history,.python_history,.gitconfig})
  fi
  # The boot partition is a separate mount. Include it explicitly and
  # leave all other mounted filesystems on the scanner.
  tar --one-file-system --numeric-owner --acls --xattrs --sparse \
    "${excluded[@]/#/--exclude=}" -I 'gzip -1' -cf - . ./boot/firmware
}

source_identity() {
  local repo=/home/pi/Filmkorn-Raw-Scanner revision changes digest
  revision=$(sudo -u pi git -C "$repo" rev-parse --verify HEAD) || return 1
  changes=$(sudo -u pi git -C "$repo" status --porcelain --untracked-files=normal) || return 1
  if [[ -n "$changes" ]]; then
    echo "The scanner checkout has local changes. Commit or remove them before imaging." >&2
    return 1
  fi
  digest=$(sha256sum "$repo/scan-controller/build/arduino.avr.pro/scan-controller.ino.with_bootloader.hex") || return 1
  printf '%s %s\n' "$revision" "${digest%% *}"
}

capture() {
  set -euo pipefail
  cd /
  # Some kernels report the root device as /dev/root.
  [[ -b /dev/mmcblk0p1 && -b /dev/mmcblk0p2 &&
     "$(findmnt -nro MAJ:MIN -M /)" == "$(lsblk -dnro MAJ:MIN /dev/mmcblk0p2)" &&
     "$(findmnt -nro MAJ:MIN -M /boot/firmware)" == "$(lsblk -dnro MAJ:MIN /dev/mmcblk0p1)" ]] || {
    echo "Expected the scanner SD card with boot on p1 and root on p2." >&2
    exit 1
  }
  local identity service
  identity=$(source_identity)
  source /home/pi/Filmkorn-Raw-Scanner/raspi/systemd/storage-guard.sh
  storage_guard update
  restart=()
  trap 'for service in "${restart[@]}"; do systemctl start "$service" >&2; done' EXIT
  for service in filmkorn-scanner.service filmkorn-lsyncd.service; do
    if systemctl is-active --quiet "$service"; then
      restart+=("$service")
      systemctl stop "$service" >&2
    fi
  done
  echo "$identity"
  dd if=/dev/mmcblk0 bs=512 count=1 status=none
  blkid -s UUID -o value /dev/mmcblk0p1
  blkid -s UUID -o value /dev/mmcblk0p2
  archive_files "$@"
  [[ "$(source_identity)" == "$identity" ]] || {
    echo "Scanner source changed during capture. Discarding image." >&2
    exit 1
  }
}
