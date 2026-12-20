#!/bin/bash
set -euo pipefail

# This script updates the destination client & path for storing the captured raw files on a remote host.

helpFunction() {
  echo ""
  echo "Usage: $0 -h user@host -p path"
  echo -e "\t-h username and name of your Mac, e.g. janedoe@macbook-pro.local"
  echo -e "\t-p Path on your Mac where the scans should go. This should have plenty of space."
  exit 1 # Exit script after printing help
}

if [ -t 1 ] || [ "${FORCE_COLOR:-}" = "1" ]; then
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

if ! [ -f /proc/device-tree/model ] || ! grep -qi "raspberry pi" /proc/device-tree/model; then
  warn "This script must run on the Raspi."
  exit 1
fi

while getopts "h:p:" opt
do
  case "$opt" in
    h ) userhost="$OPTARG" ;;
    p ) rawpath="$OPTARG" ;;
    ? ) helpFunction ;; # Print helpFunction in case parameter is non-existent
  esac
done

# Print helpFunction in case parameters are empty
if [ -z "${userhost:-}" ] || [ -z "${rawpath:-}" ]; then
  warn "Some or all of the parameters are empty"
  helpFunction
fi

repo_root="${HOME}/Filmkorn-Raw-Scanner"
dest_path="${repo_root}/raspi/.scan_destination"
user_and_host_path="${repo_root}/raspi/.user_and_host"
host_path_path="${repo_root}/raspi/.host_path"
rawpath="${rawpath%/}"

export FILMKORN_PAIR_HOST="${userhost#*@}"
wired=(-o ControlPath=none -o ProxyUseFdpass=yes -o "ProxyCommand=${repo_root}/raspi/ethernet.py")
info "Validating host and path over Ethernet..."
if ! ssh "${wired[@]}" -i /home/pi/.ssh/id_filmkorn-scanner_ed25519 \
  -o BatchMode=yes \
  -o ConnectTimeout=10 \
  -o StrictHostKeyChecking=accept-new \
  "${userhost}" \
  "mkdir -p \"${rawpath}\" && test -w \"${rawpath}\""
then
  warn "🐧 Remote path on the host not writable: ${rawpath}"
  if [[ "${rawpath}" == /Volumes/* ]]; then
    warn "🐧 Tip: On macOS, enable General -> Sharing -> Remote Login -> (i) -> 'Allow full disk access for remote users',"
    warn "🐧 and make sure it is mounted and you have write permissions."
  else
    warn "🐧 make sure it is mounted and you have write permissions."
  fi
  exit 1
fi

info "🐧 Checking remote rsync path..."
if ! ssh "${wired[@]}" -i /home/pi/.ssh/id_filmkorn-scanner_ed25519 \
  -o BatchMode=yes \
  -o ConnectTimeout=10 \
  -o StrictHostKeyChecking=accept-new \
  "${userhost}" \
  "/opt/homebrew/bin/rsync --version >/dev/null 2>&1"
then
  warn "🐧 Proper rsync 3.x binary not found at /opt/homebrew/bin/rsync on your host -- did you run install_remote_scanning.sh yet?"
  exit 1
fi

echo "${rawpath}" > "$dest_path"
echo "${userhost}" > "$user_and_host_path"
echo "${rawpath}" > "$host_path_path"

info "🐧 New host: ${userhost}"
info "🐧 New path: ${rawpath}"
echo ""
info "🐧 Restarting services to apply changes..."
sudo systemctl restart filmkorn-scanner.service
echo ""
# info "🐧 Service status:"
# sudo systemctl status --no-pager -n 20 filmkorn-lsyncd.service
# echo
info "🐧 Configuration updated."
