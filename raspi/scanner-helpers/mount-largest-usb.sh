#!/bin/bash
set -euo pipefail

DISK="${1:-}"        # e.g. sda
MNT="/mnt/usb"
LOCK="/run/mount-largest-usb.lock"

CHECKED=/run/filmkorn-usb.checked
FAILED=/run/filmkorn-usb.failed
CHECKING=/run/filmkorn-usb.checking

exec 9>"$LOCK"
flock -x 9

[[ "$DISK" =~ ^sd[a-z][0-9]*$ ]] || exit 2
# Only the lock holder can be checking a disk. Clear any interrupted check.
rm -f "$CHECKING"
if [[ "${2:-}" == remove ]]; then
  if [[ -f "$FAILED" && "$(cat "$FAILED")" == "$DISK" ]]; then
    rm -f "$FAILED"
  fi
  source="$(findmnt -rn -M "$MNT" -o SOURCE || true)"
  if [[ "$source" =~ ^/dev/${DISK%%[0-9]*}[0-9]+$ ]]; then
    rm -f "$CHECKED"
    umount "$MNT" || umount -l "$MNT"
  fi
  exit 0
fi

DEV="/dev/$DISK"
# Accept either disk (sda) or partition (sda2). If partition, derive parent disk.
if [[ -b "$DEV" ]]; then
  pk="$(lsblk -nr -o PKNAME "$DEV" 2>/dev/null | head -n1 || true)"
  if [[ -n "$pk" ]]; then
    DISK="$pk"
    DEV="/dev/$DISK"
  fi
fi

# If disk node isn't there yet, make this a transient failure so systemd can retry
[[ -b "$DEV" ]] || { echo "Disk device $DEV not present (yet)" >&2; exit 1; }

mkdir -p "$MNT"

# udev race: partitions/FSTYPE can appear shortly after the disk event
for _ in $(seq 1 50); do
  if lsblk -nr -o TYPE,FSTYPE "$DEV" 2>/dev/null \
    | awk '$1=="part" && ($2=="ext4"||$2=="ext3"||$2=="ext2"||$2=="exfat") {found=1} END{exit(found?0:1)}'
  then
    break
  fi
  sleep 0.1
done

best_part="$(
  lsblk -b -nr -o NAME,SIZE,TYPE,FSTYPE "$DEV" \
    | awk '$3=="part" && ($4=="ext4" || $4=="ext3" || $4=="ext2" || $4=="exfat") {print $1, $2, $4}' \
    | sort -k2,2nr \
    | head -n1 \
    | awk '{print $1}'
)"

if [[ -z "${best_part:-}" ]]; then
  echo "No ext2/3/4 or exfat partition found on $DEV (yet)" >&2
  exit 1
fi

PART="/dev/$best_part"
FSTYPE="$(blkid -p -s TYPE -o value "$PART")"
case "$FSTYPE" in
  ext2|ext3|ext4|exfat) ;;
  *) exit 1 ;;
esac

if mountpoint -q "$MNT"; then
  # A second disk never takes over the current mount.
  [[ "$(findmnt -rn -M "$MNT" -o SOURCE)" == "$PART" ]] || exit 0
  if [[ -f "$CHECKED" && "$(cut -d' ' -f1 "$CHECKED")" == "$(findmnt -rn -M "$MNT" -o ID)" ]]; then
    exit 0
  fi
  # The drive may still be mounted by the previous firmware. Never force it off.
  umount "$MNT"
fi

uuid="$(blkid -p -s UUID -o value "$PART")"
[[ -n "$uuid" ]] || exit 1
runuser -u pi -- python3 -B /home/pi/Filmkorn-Raw-Scanner/raspi/storage_guard.py usb "$uuid"

rm -f "$CHECKED"
if findmnt -rn -S "$PART" >/dev/null; then
  echo "Cannot check a mounted partition" >&2
  exit 1
fi
trap 'rm -f "$CHECKING"' EXIT
echo "$DISK" > "$CHECKING"
if ! "fsck.$FSTYPE" -n "$PART"; then
  echo "$DISK" > "$FAILED"
  echo "Check $PART on a computer before scanning" >&2
  exit 4
fi
[[ "$(blkid -p -s UUID -o value "$PART")" == "$uuid" ]] || exit 1

if [[ "$FSTYPE" == "exfat" ]]; then
  UID_PI="$(id -u pi 2>/dev/null || echo 1000)"
  GID_PI="$(id -g pi 2>/dev/null || echo 1000)"
  mount -t exfat -o "noatime,lazytime,uid=$UID_PI,gid=$GID_PI,fmask=0022,dmask=0022" "$PART" "$MNT"
else
  mount -t "$FSTYPE" -o "noatime,lazytime" "$PART" "$MNT"
fi

mount_id="$(findmnt -rn -M "$MNT" -o ID)"
[[ -n "$mount_id" && "$(findmnt -rn -M "$MNT" -o SOURCE)" == "$PART" ]] || exit 1
printf '%s %s\n' "$mount_id" "$uuid" > "$CHECKED"
rm -f "$FAILED"
