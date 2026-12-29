#!/usr/bin/env bash
set -euo pipefail

MNT="/mnt/ramdisk"
GIB_KIB=$((1024 * 1024))
TOTAL_KIB="$(awk '/^MemTotal:/ && $2 ~ /^[0-9]+$/ {print $2; exit}' /proc/meminfo)"

# Linux reports less than the fitted RAM (about 906 MiB on a 1 GB Pi 4B).
# On larger boards, leave 1 GiB for the camera and the rest of the system.
if (( TOTAL_KIB >= 768 * 1024 && TOTAL_KIB <= GIB_KIB )); then
  SIZE_KIB=$((384 * 1024))
elif (( TOTAL_KIB > GIB_KIB + 256 * 1024 )); then
  SIZE_KIB=$((TOTAL_KIB - GIB_KIB))
else
  SIZE_KIB=$((256 * 1024))
fi

mkdir -p "${MNT}"

# An installed service can be inactive while the original queue is mounted.
if mountpoint -q "$MNT"; then
  [[ "$(findmnt -rn -M "$MNT" -o FSTYPE,FSROOT)" == "tmpfs /" ]]
  exit 0
fi
# Do not hide files left in the underlying directory.
[[ ! -L "$MNT" ]]
contents=$(find "$MNT" -mindepth 1 -maxdepth 1 -print -quit)
[[ -z "$contents" ]]

exec /usr/bin/mount -t tmpfs -o "size=${SIZE_KIB}k" tmpfs "${MNT}"
