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
    # The scanner flashes a prebuilt controller HEX. Only developer
    # checkouts need the Arduino toolchain. APT can rebuild its indexes.
    './home/pi/.arduino15' './home/pi/bin/arduino-cli' './var/lib/apt/lists/*'
    './var/log/*' './tmp/*' './var/tmp/*' './var/cache/apt/archives/*'
    './run/*' './proc/*' './sys/*' './dev/*' './mnt/*/*' './media/*/*'
    "$app"/{.user_and_host,.scan_destination,.host_path,lsyncd-to-host.conf}
    "$app"/{.locale,.mcu_hex_hash,.motor_calibration,.board_revision}
    "$app"/{scanner.log,.capture_latency,.exposure_lock*,.awb_mode,.filmend_mode,.scan_target_mode}
    ./home/pi/.config/filmkorn ./root/.config/filmkorn
    # Pairing transactions and ownership belong to the source controller,
    # even on a private image that keeps the operator's SSH keys.
    './home/pi/.ssh/filmkorn_owner.json*' './home/pi/.ssh/filmkorn_transaction.json*'
    './home/pi/.ssh/filmkorn_quarantine*'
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

# Files copied by raspi/systemd/install_services.sh. First boot installs none
# of these, so a clean checkout alone cannot confirm the image is usable.
service_files() {
  local name
  for name in filmkorn-{scanner,ramdisk,lsyncd,system-update,sleep,wake,otp-schedule,wifi@} usb-{mount-largest,umount}@; do
    echo "644 systemd/$name.service etc/systemd/system/$name.service"
  done
  for name in filmkorn-{otp,pairing}; do
    echo "644 systemd/$name.conf etc/systemd/system/ssh.service.d/$name.conf"
  done
  for name in mount-largest-usb filmkorn-{otp-revoke,otp-schedule,sleep,wake}; do
    echo "755 scanner-helpers/$name.sh usr/local/sbin/$name.sh"
  done
  echo '755 system_update.py usr/local/sbin/filmkorn-system-update'
  echo '755 scanner-helpers/filmkorn_otp.py usr/local/sbin/filmkorn-otp'
  echo '755 scanner-helpers/create_ramdisk.sh usr/local/sbin/filmkorn-create-ramdisk.sh'
  echo '644 systemd/99-usb-mount-largest.rules etc/udev/rules.d/99-usb-mount-largest.rules'
  echo '644 systemd/50-filmkorn-network-manager.rules etc/polkit-1/rules.d/50-filmkorn-network-manager.rules'
}

verify_services() {
  local app=home/pi/Filmkorn-Raw-Scanner/raspi mode source installed name link
  while read -r mode source installed; do
    if [[ ! -f "$installed" || -L "$installed" ||
          "$(stat -c '%u:%g:%a' "$installed")" != "0:0:$mode" ]] ||
       ! cmp -s "$app/$source" "$installed"; then
      echo "Check /$installed. Run raspi/systemd/install_services.sh on the scanner before imaging." >&2
      return 1
    fi
  done < <(service_files)
  # A disabled service can have the correct contents and still never boot.
  # Check the literal target because absolute links refer to the Pi's root.
  for name in filmkorn-{scanner,ramdisk,lsyncd,otp-schedule,system-update}.service; do
    link=etc/systemd/system/multi-user.target.wants/$name
    case "$(readlink "$link" || true)" in
      "../$name"|"/etc/systemd/system/$name") ;;
      *) echo "Enable $name before imaging." >&2; return 1 ;;
    esac
  done
}

# Run in the unpacked image. The source Pi already has host keys, but a
# fresh card must create its own before sshd checks its configuration.
install_firstboot() {
  local app=home/pi/Filmkorn-Raw-Scanner/raspi
  local wants=etc/systemd/system/multi-user.target.wants
  mkdir -p usr/local/sbin "$wants"
  install -m755 "$app/scanner-helpers/filmkorn-firstboot.sh" usr/local/sbin/filmkorn-firstboot.sh
  install -m644 "$app/systemd/filmkorn-firstboot.service" etc/systemd/system/filmkorn-firstboot.service
  ln -sfn ../filmkorn-firstboot.service "$wants/filmkorn-firstboot.service"
  # First boot enables SSH after it verifies the new host key.
  rm -f "$wants/ssh.service"
}

source_identity() {
  local repo=/home/pi/Filmkorn-Raw-Scanner revision changes digest
  revision=$(sudo -u pi git -C "$repo" rev-parse --verify HEAD) || return 1
  changes=$(sudo -u pi git -C "$repo" status --porcelain --untracked-files=normal) || return 1
  if [[ -n "$changes" ]]; then
    echo "The scanner checkout has local changes. Commit or remove them before imaging." >&2
    return 1
  fi
  if [[ -e /var/lib/filmkorn/update || -e /var/lib/filmkorn/system-update ]]; then
    echo "Finish scanner maintenance before capturing the image." >&2
    return 1
  fi
  verify_services || return 1
  python3 -I -B /usr/local/sbin/filmkorn-system-update --check-base || return 1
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
