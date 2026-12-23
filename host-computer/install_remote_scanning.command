#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ -t 1 ]]; then
  printf '\033[2J\033[H'
fi
exec /bin/bash "$SCRIPT_DIR/install_remote_scanning.sh"
