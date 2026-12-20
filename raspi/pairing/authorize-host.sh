#!/bin/bash
# Called over password-authenticated SSH with the Mac's public key on stdin.
set -euo pipefail

read -r client _ address _ <<< "${SSH_CONNECTION:?Run over SSH}"
if ! ip -4 -o addr show dev eth0 up | awk '{split($4, a, "/"); print a[1]}' | grep -Fxq "$address" ||
   ! ip -4 route get "$client" from "$address" | grep -Eq ' dev eth0( |$)'; then
    echo "Connect the scanner to the Mac by Ethernet before pairing." >&2
    exit 1
fi

IFS= read -r key
[[ "$key" == "ssh-ed25519 "* ]]
ssh-keygen -l -f - <<< "$key" >/dev/null
umask 077
mkdir -p ~/.ssh
touch ~/.ssh/authorized_keys
if ! grep -Fxq -- "$key" ~/.ssh/authorized_keys; then
    printf '\n%s\n' "$key" >> ~/.ssh/authorized_keys
fi
