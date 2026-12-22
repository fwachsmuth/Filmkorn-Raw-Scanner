#!/usr/bin/env bash
set -euo pipefail

# Create and mount a tmpfs RAM disk at /mnt/ramdisk.
# Size is computed to leave ~1 GiB free for the camera.

MNT="/mnt/ramdisk"
LEAVE_KIB=1048576  # 1 GiB in KiB

# Total RAM in KiB
TOTAL_KIB="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"

# Keep at least 256 MiB ramdisk if something is weird
if [[ -z "${TOTAL_KIB}" || "${TOTAL_KIB}" -le $((LEAVE_KIB + 262144)) ]]; then
  SIZE_KIB=262144
else
  SIZE_KIB=$((TOTAL_KIB - LEAVE_KIB))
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
