#!/bin/bash
set -euo pipefail

sudo ssh-keygen -A
sudo systemctl restart ssh
sudo systemctl status ssh --no-pager
echo "If the scanner's SSH key changed, forget this scanner in the Mac app."
echo "Select Start Pairing on the scanner and check its fingerprint before pairing again."
