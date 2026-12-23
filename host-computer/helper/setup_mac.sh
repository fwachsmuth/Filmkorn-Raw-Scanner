#!/usr/bin/env bash
#
# Installs Homebrew (if missing), then installs rsync 3.x (if missing),
# and ensures the current shell can find brew/rsync.
#
# Usage:
#   bash setup_mac.sh
#
# Notes:
# - This script targets macOS.
# - It does NOT uninstall or modify Apple's /usr/bin/rsync.
# - It installs Homebrew into the default location:
#     Apple Silicon: /opt/homebrew
#     Intel:         /usr/local
#
set -euo pipefail
# ---------- helpers ----------
if [ -t 1 ]; then
  _BOLD="$(printf '\033[1m')"
  _GREEN="$(printf '\033[32m')"
  _YELLOW="$(printf '\033[33m')"
  _RED="$(printf '\033[31m')"
  _RESET="$(printf '\033[0m')"
else
  _BOLD=""
  _GREEN=""
  _YELLOW=""
  _RED=""
  _RESET=""
fi

log()  { printf "%s%s%s\n" "${_BOLD}${_GREEN}" "$*" "${_RESET}"; }
warn() { printf "%s%s%s\n" "${_BOLD}${_YELLOW}" "$*" "${_RESET}"; }
err()  { printf "%s%s%s\n" "${_BOLD}${_RED}" "$*" "${_RESET}"; }
die()  { err "$*"; exit 1; }

have_cmd() { command -v "$1" >/dev/null 2>&1; }

# ---------- preflight ----------
if [ -f /proc/device-tree/model ] && grep -qi "raspberry pi" /proc/device-tree/model; then
  die "This script must run on the host computer, not on the Raspi."
fi
[[ "$(uname -s)" == "Darwin" ]] || die "This script is for macOS (Darwin) only."

arch="$(uname -m)"
if [[ "$arch" == "arm64" ]]; then
  brew_prefix="/opt/homebrew"
else
  brew_prefix="/usr/local"
fi
brew_bin="${brew_prefix}/bin/brew"

# Xcode Command Line Tools check (Homebrew will often trigger this anyway, but we can guide)
if ! xcode-select -p >/dev/null 2>&1; then
  warn "Xcode Command Line Tools not found."
  warn "macOS should prompt you to install them. If it doesn't, run:"
  warn "  xcode-select --install"
  # Don’t hard-fail here; Homebrew may still proceed and prompt.
fi

# ---------- ensure Homebrew ----------
ensure_brew_in_shell() {
  # Make brew usable in THIS process without relying on the user’s dotfiles
  if [[ -x "$brew_bin" ]]; then
    # shellcheck disable=SC1090
    eval "$("$brew_bin" shellenv)"
  else
    # If brew is on PATH already, just use it
    if have_cmd brew; then
      # shellcheck disable=SC1090
      eval "$(brew shellenv)"
    fi
  fi
}

install_homebrew() {
  log "Installing Homebrew…"
  local installer
  if ! installer="$(curl -fsL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"; then
    die "Couldn’t download Homebrew. Check your internet connection and try again."
  fi
  # Keep the installer's consent and administrator prompts visible.
  if ! /bin/bash -c "$installer"; then
    die "Homebrew couldn’t finish. Check your internet connection and administrator access."
  fi
}

if ! have_cmd brew && [[ ! -x "$brew_bin" ]]; then
  install_homebrew
fi

ensure_brew_in_shell
have_cmd brew || die "Homebrew installed but 'brew' is not available in PATH for this shell."

# ---------- ensure rsync ----------
hb_rsync="$(brew --prefix)/bin/rsync"
if [[ ! -x "$hb_rsync" ]]; then
  log "Installing rsync…"
  if ! brew install rsync >/dev/null 2>&1; then
    die "Couldn’t install rsync. Check your internet connection and try again."
  fi
fi
[[ -x "$hb_rsync" ]] || die "Homebrew couldn’t find rsync after installation."

current_user="$(whoami)"
remote_login_status="$(/usr/sbin/systemsetup -getremotelogin 2>/dev/null || true)"
remote_login_enabled=false
if [[ "$remote_login_status" == *"On"* ]]; then
  remote_login_enabled=true
elif command -v nc >/dev/null 2>&1 && nc -z 127.0.0.1 22 >/dev/null 2>&1; then
  remote_login_enabled=true
fi
have_sudo=false
ensure_sudo() {
  if $have_sudo; then
    return 0
  fi
  log "Enter your Mac password to set up Remote Login."
  if sudo -v; then
    have_sudo=true
    return 0
  fi
  die "Setting up Remote Login requires a Mac administrator account."
}

if ! $remote_login_enabled; then
  ensure_sudo
  log "Turn on Remote Login in System Settings → General → Sharing."
  read -r -p "Open Sharing settings now? [y/N] " open_sharing
  if [[ "${open_sharing:-}" =~ ^[Yy]$ ]]; then
    open "x-apple.systempreferences:com.apple.Sharing-Settings.extension"
  fi
  while true; do
    remote_login_status="$(sudo systemsetup -getremotelogin 2>/dev/null || true)"
    if [[ "$remote_login_status" == *"On"* ]] || nc -z 127.0.0.1 22 >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
fi

if ! dseditgroup -o checkmember -m "$current_user" com.apple.access_ssh >/dev/null 2>&1; then
  ensure_sudo
  if ! sudo dseditgroup -o edit -a "$current_user" -t user com.apple.access_ssh >/dev/null 2>&1; then
    warn "Check that your account has access under Remote Login."
  fi
fi
if $have_sudo; then
  sudo dseditgroup -o edit -d "$current_user" -t user com.apple.access_ssh-disabled >/dev/null 2>&1 || true
fi

if ! dseditgroup -o checkmember -m "$current_user" com.apple.access_ssh >/dev/null 2>&1; then
  warn "Check that Remote Login allows your Mac account."
fi
