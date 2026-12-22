# Sourced by the updater, its preflight hook and the standalone installer.
# Descriptor 9 stays locked across checkout, flashing, installation and rollback.
storage_guard() {
    local helper lock=/tmp/filmkorn-scan.lock
    helper="$(dirname "${BASH_SOURCE[0]}")/../storage_guard.py"
    if [[ ! /proc/self/fd/9 -ef "$lock" ]]; then
        sudo -u pi python3 -B "$helper" lock
        [[ -f "$lock" && ! -L "$lock" ]] || return 1
        exec 9<"$lock"
    fi
    if ! flock -xn 9; then
        echo "Scanner busy. Finish scanning or pairing before updating." >&2
        return 75
    fi
    sudo -u pi python3 -B "$helper" "$1"
}
