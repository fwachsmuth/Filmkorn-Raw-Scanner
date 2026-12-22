#!/usr/bin/env bash
# Build the SD image from a filtered file archive. Never copy raw card data
# beyond the partition table, even when the caller skips PiShrink.
set -euo pipefail

if [ -t 1 ]; then
  BOLD="$(printf '\033[1m')"
  GREEN="$(printf '\033[32m')"
  YELLOW="$(printf '\033[33m')"
  RESET="$(printf '\033[0m')"
else
  BOLD=""
  GREEN=""
  YELLOW=""
  RESET=""
fi

info() {
  echo "${BOLD}${GREEN}$*${RESET}"
}

warn() {
  echo "${BOLD}${YELLOW}$*${RESET}"
}

manual_shrink_hint() {
  local img_dir="$1"
  local fullsize_img="$2"
  local shrink_img="$3"
  warn "Docker isn't happy. Please complete manually:"
  warn "cd ${img_dir}"
  warn "pishrink ${fullsize_img} ${shrink_img}"
  warn "pigz  -9 -k ${shrink_img}"
}

HOST="${FILMKORN_SCANNER_HOST:-}"
USER="pi"
SSH_OPTS=(-o ConnectTimeout=30 -o ServerAliveInterval=60 -o ServerAliveCountMax=6 -o StrictHostKeyChecking=yes)
OUTPUT=""
KEEP_SSH=false
KEEP_HOSTKEYS=false
KEEP_HISTORY=false
DRY_RUN=false
PISHRINK_CMD="${PISHRINK_CMD:-}"

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Set FILMKORN_SCANNER_HOST to the paired scanner's full Bonjour name.

Options:
  --output <file>         Output image file (.img.gz)
  --skip-zeroing          Accepted for compatibility. New filesystems start empty.
  --keep-ssh              Do not remove /home/pi/.ssh and /root/.ssh from the image
  --keep-hostkeys         Do not remove /etc/ssh/ssh_host_* from the image
  --keep-history          Do not remove shell/editor history files from the image
  --dry-run               Print actions without executing them
  --help                  Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output)
      OUTPUT="${2:-}"
      shift 2
      ;;
    --skip-zeroing)
      shift
      ;;
    --keep-ssh)
      KEEP_SSH=true
      shift 1
      ;;
    --keep-hostkeys)
      KEEP_HOSTKEYS=true
      shift 1
      ;;
    --keep-history)
      KEEP_HISTORY=true
      shift 1
      ;;
    --dry-run)
      DRY_RUN=true
      shift 1
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      warn "Unknown argument: $1"
      exit 1
      ;;
  esac
done

DEV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$DEV_DIR/../../.." && pwd)"
OUTPUT_DIR="${REPO_DIR}/images"
source "$DEV_DIR/pishrink/capture.sh"

if [[ -z "$OUTPUT" ]]; then
  short_sha="$(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || true)"
  if [[ -z "$short_sha" ]]; then
    short_sha="unknown"
  fi
  OUTPUT="filmkorn-raspi-fullsize-$(date +%Y%m%d)-${short_sha}.img.gz"
fi
OUTPUT="${OUTPUT_DIR}/$(basename "$OUTPUT")"

if [[ "$DRY_RUN" == true ]]; then
  info "Would pause the scanner and lsyncd and copy files over SSH without saved Wi-Fi profiles."
  info "Would build fresh FAT32 and ext4 filesystems in Docker and verify them before saving $OUTPUT."
  exit 0
fi
if [[ ! "$HOST" =~ ^filmkorn-scanner-[0-9a-f]{16}\.local$ ]]; then
  warn "Set FILMKORN_SCANNER_HOST to the paired scanner's full Bonjour name."
  exit 1
fi
for tool in ssh gzip docker; do
  command -v "$tool" >/dev/null || { warn "$tool is required."; exit 1; }
done
if [[ "$KEEP_SSH" == true || "$KEEP_HOSTKEYS" == true || "$KEEP_HISTORY" == true ]]; then
  warn "This image will retain private data. Do not distribute it."
fi
info "Start Docker and check that the idle Pi has the intended commit, tag and controller firmware."
info "The scanner and lsyncd will pause during the copy. Wi-Fi and SSH will stay connected."
read -r -p "Press Enter to continue: " confirm
mkdir -p "$OUTPUT_DIR"
docker build -q -t filmkorn-imager "$DEV_DIR/pishrink"
umask 077
partial="$(mktemp "$OUTPUT_DIR/.imaging.XXXXXXXX")"
trap 'rm -f -- "$partial"' EXIT

info "Copying files from $HOST and building $OUTPUT..."
{
  declare -f archive_files capture
  printf 'capture %s %s %s\n' "$KEEP_SSH" "$KEEP_HOSTKEYS" "$KEEP_HISTORY"
} | ssh "${SSH_OPTS[@]}" "${USER}@${HOST}" "sudo bash -s" |
  docker run --rm -i --entrypoint bash filmkorn-imager /usr/local/bin/assemble.sh > "$partial"
gzip -t "$partial"
mv -f "$partial" "$OUTPUT"
trap - EXIT
info "Image created: $OUTPUT"

if command -v pishrink >/dev/null 2>&1; then
  img_dir="$(cd "$(dirname "$OUTPUT")" && pwd)"
  fullsize_gz="$(basename "$OUTPUT")"
  fullsize_img="${fullsize_gz%.gz}"
  shrink_img="${fullsize_img/filmkorn-raspi-fullsize-/filmkorn-raspi-}"
  if [[ "$shrink_img" == "$fullsize_img" ]]; then
    warn "Skipping pishrink: output name does not match filmkorn-raspi-fullsize-*"
    exit 0
  fi
  info "Expanding image to ${fullsize_img}..."
  gzip -dfk "${img_dir}/${fullsize_gz}"
  info "Shrinking image to ${shrink_img}..."
  (
    cd "$img_dir"
    if [[ -n "${PISHRINK_CMD:-}" ]]; then
      if bash -lc "$PISHRINK_CMD \"$fullsize_img\" \"$shrink_img\""; then
        info "Compressing shrunk image with pigz -9 -k..."
        pigz -9 -k "$shrink_img"
      else
        manual_shrink_hint "$img_dir" "$fullsize_img" "$shrink_img"
      fi
    else
      # Mount images dir so the expanded .img is visible inside the container
      if docker run --rm -it --privileged -v "$img_dir":/workdir -w /workdir filmkorn-imager "$fullsize_img" "$shrink_img"; then
        info "Compressing shrunk image with pigz -9 -k..."
        pigz -9 -k "$shrink_img"
      else
        manual_shrink_hint "$img_dir" "$fullsize_img" "$shrink_img"
      fi
    fi
  )
else
  warn "pishrink not found; skipping shrink step."
  img_dir="$(cd "$(dirname "$OUTPUT")" && pwd)"
  fullsize_gz="$(basename "$OUTPUT")"
  fullsize_img="${fullsize_gz%.gz}"
  shrink_img="${fullsize_img/filmkorn-raspi-fullsize-/filmkorn-raspi-}"
  manual_shrink_hint "$img_dir" "$fullsize_img" "$shrink_img"
fi
