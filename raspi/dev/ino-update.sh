#!/bin/bash
# Run on an idle development Pi. Only --publish contacts GitHub to write changes.
set -euo pipefail

cd "$(dirname "$0")/../.."
branch=${1:-}
action=${2:---build}
if [[ -z "$branch" || $# -gt 2 ]] || ! git check-ref-format --branch "$branch" >/dev/null ||
   [[ "$branch" != "$(git symbolic-ref --quiet --short HEAD)" ]]; then
    echo "Specify the checked-out branch. Usage: $0 BRANCH [--build|--flash|--publish]" >&2
    exit 1
fi
case "$action" in --build|--flash|--publish) ;; *) exit 2 ;; esac
out=scan-controller/build/arduino.avr.pro
files=("$out/scan-controller.ino.hex" "$out/scan-controller.ino.with_bootloader.hex")
source_rev=$(git rev-parse HEAD)
check_source() {
    git diff --cached --quiet &&
    git diff --quiet -- . ":(exclude)${files[0]}" ":(exclude)${files[1]}" &&
    [[ -z "$(git ls-files --others --exclude-standard -- scan-controller)" &&
       "$(git rev-parse HEAD)" == "$source_rev" &&
       "$(git symbolic-ref --quiet --short HEAD)" == "$branch" ]] || {
        echo "Commit the source changes and clear the index before building." >&2
        exit 1
    }
}
check_source
ref="refs/heads/$branch"
remote_head() {
    git ls-remote --exit-code origin "$ref" | cut -f1
}
if [[ "$action" == --publish && "$(remote_head)" != "$source_rev" ]]; then
    echo "The source commit must match origin/$branch before publishing firmware." >&2
    exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
arduino-cli compile --fqbn arduino:avr:pro:cpu=8MHzatmega328 --output-dir "$work" scan-controller
check_source
for file in "${files[@]}"; do
    test -s "$work/${file##*/}"
    if ! git diff --quiet -- "$file" && ! cmp -s "$file" "$work/${file##*/}"; then
        echo "Keeping the existing local edit to $file." >&2
        exit 1
    fi
done
for file in "${files[@]}"; do
    cp "$work/${file##*/}" "$file"
done
case "$action" in
    --build) echo "Built firmware from $source_rev." ;;
    --flash)
        source raspi/systemd/storage-guard.sh
        storage_guard update
        service=filmkorn-scanner.service
        active=$(systemctl is-active "$service" || true)
        [[ "$active" == active || "$active" == inactive ]] || exit 1
        sudo systemctl stop "$service"
        [[ "$(systemctl is-active "$service" || true)" == inactive ]]
        check_source
        sudo python3 -B "$PWD/raspi/controller_firmware.py" --power-on
        flock -u 9
        if [[ "$active" == active ]]; then sudo systemctl start "$service"; fi
        ;;
    --publish)
        if git diff --quiet -- "${files[@]}"; then
            echo "Firmware unchanged."
            exit 0
        fi
        git commit --only -m "Build controller firmware for ${source_rev:0:12}" -- "${files[@]}"
        git push origin "HEAD:$ref"
        [[ "$(remote_head)" == "$(git rev-parse HEAD)" ]] || {
            echo "Could not verify origin/$branch after pushing." >&2
            exit 1
        }
        ;;
esac
