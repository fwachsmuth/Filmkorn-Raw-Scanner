#!/bin/bash
set -euo pipefail
umask 0077

OUT_DIR="/mnt/ramdisk"
if [[ ! -d "$OUT_DIR" || ! -w "$OUT_DIR" ]]; then
  echo "export-logs: cannot write to the RAM disk" >&2
  exit 1
fi

tmpdir="$(mktemp -d "$OUT_DIR/.diagnostics.XXXXXXXX")"
trap 'rm -rf "$tmpdir"' EXIT
timestamp="$(date +%Y%m%d-%H%M)"
outfile="${OUT_DIR}/scan-log-${timestamp}.zip"

# Older boots can include passwords in sudo invocations and arbitrary paths
# in exception messages. Export counts only, even for known services.
for unit in filmkorn-scanner filmkorn-lsyncd ssh; do
  {
    echo "$unit"
    systemctl show "$unit.service" --property=ActiveState,SubState,Result,NRestarts \
      | grep -E '^(ActiveState|SubState|Result|NRestarts)=[a-z0-9-]+$' || true
    journalctl -b --no-pager -u "$unit.service" -p warning -o cat \
      | awk '/[Pp]airing/{p++} /[Ww]i[Ff]i/{w++} /[Uu][Ss][Bb]/{u++} /[Cc]amera/{c++}
             END {printf "Warning and error lines %d, pairing %d, WiFi %d, USB %d, camera %d\n",NR,p,w,u,c}' || true
    echo
  } >> "$tmpdir/services.txt"
done

{
  date -u
  uptime
  git -C /home/pi/Filmkorn-Raw-Scanner rev-parse --short HEAD 2>/dev/null || true
  if [[ -f /proc/device-tree/model ]]; then
    tr -d '\0' < /proc/device-tree/model
    echo
  fi
  if [[ -f /sys/class/thermal/thermal_zone0/temp ]]; then
    awk '{printf "Temperature %.1f C\n", $1/1000}' /sys/class/thermal/thermal_zone0/temp
  fi
  if command -v vcgencmd >/dev/null 2>&1; then
    vcgencmd get_throttled
  fi
  uname -srmo
  free -h
  df -h --output=size,used,avail,pcent / "$OUT_DIR"
  lsblk -o NAME,TYPE,SIZE,FSTYPE
  if command -v nmcli >/dev/null 2>&1; then
    LC_ALL=C nmcli -t -f DEVICE,TYPE,STATE dev status \
      | grep -E '^(wlan0|eth0):(wifi|ethernet):[a-z ]+$' || true
  fi
} > "$tmpdir/system-info.txt"

# Never update a previous archive in place. It could contain old log entries.
(cd "$tmpdir" && zip -q report.zip services.txt system-info.txt)
chown pi:pi "$tmpdir/report.zip"
mv -n "$tmpdir/report.zip" "$outfile"
[[ ! -e "$tmpdir/report.zip" ]]
echo "$outfile"
