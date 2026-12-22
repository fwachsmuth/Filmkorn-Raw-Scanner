#!/bin/bash
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! xcode-select -p >/dev/null 2>&1; then
  bash "$here/helper/setup_mac.sh"
fi
exec /usr/bin/python3 -B "$here/helper/scanners.py" manage "$@"
