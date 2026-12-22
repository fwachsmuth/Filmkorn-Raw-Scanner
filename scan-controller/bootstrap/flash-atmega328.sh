#!/bin/bash
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
exec sudo -n python3 -B "$repo/raspi/controller_firmware.py" "$@"
