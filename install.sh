#!/usr/bin/env bash
#
# ReoLapse easy installer — Debian/Ubuntu + systemd.
#
#   curl -fsSL https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/install.sh | bash
#
# Piping a script straight into your shell means running it sight-unseen. Fair
# enough to read it first (always a good habit for any curl|bash):
#
#   curl -fsSL https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/install.sh -o install.sh
#   less install.sh
#   bash install.sh
#
# Run as a normal user with sudo access — NOT as root. The code stays owned by
# you; the services run as a dedicated no-login `reolapse` user inside a systemd
# sandbox, so a compromise of the web app can't touch your account or the code.
# The script calls sudo only where it must. It won't start capturing until
# you've filled in config.yaml and .env — it prints the next steps.
#
# By default it installs the latest stable release; when run interactively it
# offers a choice between that and `main` (latest development code).
#
# Env-var options:
#   REOLAPSE_DIR=/opt/reolapse     where to install
#   REOLAPSE_REF=main              install this tag/branch instead (skips the
#                                  prompt; e.g. REOLAPSE_REF=main for dev code,
#                                  or REOLAPSE_REF=v0.1.0 to pin a release)
#   REOLAPSE_YES=1                 non-interactive: take the default (stable)
#   REOLAPSE_USER=reolapse         name of the service account to create/use
#
# Every line below lives in a function called from main() at the very end, so a
# truncated download can't execute a half-command.

set -euo pipefail

REPO_URL="https://github.com/SeriesOfTubez/reolapse.git"
DEST="${REOLAPSE_DIR:-/opt/reolapse}"
REF=""  # resolved in main() after git is installed (latest release, or a choice)

if [ -t 1 ]; then
  c_bold=$'\033[1m'; c_grn=$'\033[32m'; c_ylw=$'\033[33m'; c_red=$'\033[31m'; c_rst=$'\033[0m'
else
  c_bold=""; c_grn=""; c_ylw=""; c_red=""; c_rst=""
fi
info() { printf '%s==>%s %s\n' "$c_grn" "$c_rst" "$*"; }
warn() { printf '%s!!  %s%s\n' "$c_ylw" "$*" "$c_rst"; }
err()  { printf '%sxx  %s%s\n' "$c_red" "$*" "$c_rst" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

# --- Service user, ownership and systemd units (RL-1) -------------------------
# The services run as a dedicated no-login user, never as the admin who runs
# this script. The admin owns the code (so a compromised service can't rewrite
# it); the service user owns only the data and can write only the two config
# files. This block is identical in install.sh and upgrade.sh: both are fetched
# on their own (curl | bash), so they can't share a file.

SVC_USER="${REOLAPSE_USER:-reolapse}"
SVC_GROUP="$SVC_USER"
ADMIN_USER="$(id -un)"
ADMIN_GROUP="$(id -gn)"
SYSTEMD_DIR="/etc/systemd/system"
SUDOERS_FILE="/etc/sudoers.d/reolapse"
SVC_NAMES=(reolapse-capture reolapse-web reolapse-daily reolapse-yearly)
STORAGE_ROOT=""   # set by resolve_storage_root
DEST_REAL=""      # $DEST with symlinks resolved, set by resolve_storage_root
SERVICES_STOPPED=0
UNITS_CHANGED=0

changed()   { info "$*"; }
unchanged() { printf '    ok: %s\n' "$*"; }

validate_service_user() {
  if ! [[ "$SVC_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || [ "$SVC_USER" = "root" ]; then
    err "REOLAPSE_USER='$SVC_USER' is not a usable service account name."
    return 1
  fi
  if [ "$SVC_USER" = "$ADMIN_USER" ]; then
    err "REOLAPSE_USER must not be the account that owns the code ($ADMIN_USER)."
    return 1
  fi
}

# Sets STORAGE_ROOT from config.yaml, resolving it the way common.load_config
# does (a relative root is relative to config.yaml's directory). Falls back to
# $DEST/data with a warning when that can't be read.
resolve_storage_root() {
  local cfg="$DEST/config.yaml" out="" py_code
  DEST_REAL="$(realpath -m -- "$DEST")"
  py_code='
import sys
from pathlib import Path
import yaml
p = Path(sys.argv[1]).resolve()
with open(p, encoding="utf-8") as f:
    cfg = yaml.safe_load(f)
root = str(cfg["storage"]["root"])
if chr(36) in root:   # an env-var reference: let the caller fall back
    sys.exit(3)
root = Path(root)
if not root.is_absolute():
    root = (p.parent / root).resolve()
print(root)
'
  if [ -r "$cfg" ] && [ -x "$DEST/venv/bin/python" ] \
      && out="$("$DEST/venv/bin/python" -c "$py_code" "$cfg" 2>/dev/null)" && [ -n "$out" ]; then
    STORAGE_ROOT="$(realpath -m -- "$out")"
  else
    warn "Could not read storage.root from $cfg — assuming $DEST/data."
    STORAGE_ROOT="$DEST_REAL/data"
  fi
  # The storage root gets handed to the service user, so refuse anything that
  # would also hand it the code (or the whole disk).
  local top
  case "$STORAGE_ROOT" in
    *[$'\n"\\']*) err "storage.root contains a quote, backslash or newline — not supported."; return 1 ;;
  esac
  if [ "$STORAGE_ROOT" = "/" ] || [ "$STORAGE_ROOT" = "$DEST_REAL" ] \
      || [[ "$DEST_REAL/" == "$STORAGE_ROOT/"* ]]; then
    err "storage.root ($STORAGE_ROOT) is, or contains, the install dir ($DEST_REAL). Point it at a data directory."
    return 1
  fi
  if [[ "$STORAGE_ROOT/" == "$DEST_REAL/"* ]] && [[ "$STORAGE_ROOT/" != "$DEST_REAL/data/"* ]]; then
    top="${STORAGE_ROOT#"$DEST_REAL"/}"; top="${top%%/*}"
    if [ "$top" = "venv" ] || [ "$top" = ".git" ] \
        || [ -n "$(git -C "$DEST" ls-files -- "$top" 2>/dev/null | head -n 1)" ]; then
      err "storage.root ($STORAGE_ROOT) is inside the code at $DEST_REAL/$top. Point it at a data directory."
      return 1
    fi
  fi
}

ensure_service_user() {
  local did=0
  if ! getent group "$SVC_GROUP" >/dev/null; then
    sudo groupadd --system "$SVC_GROUP"; did=1
  fi
  if ! id -u "$SVC_USER" >/dev/null 2>&1; then
    sudo useradd --system --gid "$SVC_GROUP" --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin --comment "ReoLapse service" "$SVC_USER"; did=1
  fi
  if [ "$did" -eq 1 ]; then
    changed "Created service user and group '$SVC_USER' (no login, no home)."
  else
    unchanged "service user '$SVC_USER' already migrated"
  fi
}

# set_owner_mode PATH OWNER GROUP MODE: only touches the file if it differs.
# Returns 0 and prints the change when it did something.
set_owner_mode() {
  local path="$1" owner="$2" group="$3" mode="$4" cur
  cur="$(sudo stat -c '%U:%G %a' -- "$path")"
  if [ "$cur" = "$owner:$group $mode" ]; then
    unchanged "$path is $owner:$group $mode"
    return 0
  fi
  sudo chown -h "$owner:$group" -- "$path"
  sudo chmod "$mode" -- "$path"
  changed "$path: $cur -> $owner:$group $mode"
}

# Code and venv belong to the admin and are not writable by the service user.
# Skips what the service user owns or shares (data, storage root, config, .env).
fix_code_ownership() {
  local skip=( \( -path "$STORAGE_ROOT" -o -path "$DEST_REAL/data" -o -path "$DEST_REAL/config.yaml" \
                  -o -path "$DEST_REAL/config.yaml.bak" -o -path "$DEST_REAL/.env" \) -prune )
  local bad
  bad="$(sudo find "$DEST_REAL" "${skip[@]}" -o \( ! -user "$ADMIN_USER" -o ! -group "$ADMIN_GROUP" \) -print -quit)"
  if [ -n "$bad" ]; then
    sudo find "$DEST_REAL" "${skip[@]}" -o \( ! -user "$ADMIN_USER" -o ! -group "$ADMIN_GROUP" \) \
      -exec chown -h "$ADMIN_USER:$ADMIN_GROUP" {} +
    changed "Code and venv in $DEST are now owned by $ADMIN_USER:$ADMIN_GROUP."
  else
    unchanged "code and venv already owned by $ADMIN_USER:$ADMIN_GROUP"
  fi
  # The service user needs to read the code and the venv (o+rX), nothing more.
  bad="$(sudo find "$DEST_REAL" "${skip[@]}" -o \( \( -type d ! -perm -o=rx \) -o \( -type f ! -perm -o=r \) \) -print -quit)"
  if [ -n "$bad" ]; then
    sudo find "$DEST_REAL" "${skip[@]}" -o \( \( -type d ! -perm -o=rx \) -o \( -type f ! -perm -o=r \) \) \
      -exec chmod o+rX {} +
    changed "Added o+rX on code and venv in $DEST so $SVC_USER can read it (code only, not config/data)."
  else
    unchanged "code and venv already readable by $SVC_USER"
  fi
}

# config.yaml / config.yaml.bak: the admin edits them, the web app (group) saves
# them. .env: the service reads it, never writes it. The .bak is created here so
# the Config page never needs to create a file in $DEST.
fix_config_files() {
  if [ ! -f "$DEST/config.yaml" ]; then
    warn "No $DEST/config.yaml yet — skipping its ownership."
  else
    if [ ! -e "$DEST/config.yaml.bak" ]; then
      cp "$DEST/config.yaml" "$DEST/config.yaml.bak"
      changed "Created $DEST/config.yaml.bak (copy of config.yaml)."
    fi
    set_owner_mode "$DEST/config.yaml" "$ADMIN_USER" "$SVC_GROUP" 660
    set_owner_mode "$DEST/config.yaml.bak" "$ADMIN_USER" "$SVC_GROUP" 660
  fi
  if [ -f "$DEST/.env" ]; then
    set_owner_mode "$DEST/.env" "$ADMIN_USER" "$SVC_GROUP" 640
  else
    warn "No $DEST/.env yet — skipping its ownership."
  fi
}

# Stop the services before taking data away from the old (admin/root) account,
# otherwise a running capture would lose write access mid-upgrade.
stop_services_once() {
  if [ "$SERVICES_STOPPED" -eq 0 ]; then
    info "Stopping capture and web while data ownership changes…"
    sudo systemctl stop reolapse-capture.service reolapse-web.service || true
    SERVICES_STOPPED=1
  fi
}

fix_data_ownership() {
  local created=0 bad
  if [ ! -d "$STORAGE_ROOT" ]; then
    sudo mkdir -p -- "$STORAGE_ROOT"; created=1
    changed "Created storage root $STORAGE_ROOT."
  fi
  bad="$(sudo find "$STORAGE_ROOT" \( ! -user "$SVC_USER" -o ! -group "$SVC_GROUP" \) -print -quit)"
  if [ -n "$bad" ]; then
    [ "$created" -eq 1 ] || stop_services_once
    sudo find "$STORAGE_ROOT" \( ! -user "$SVC_USER" -o ! -group "$SVC_GROUP" \) \
      -exec chown -h "$SVC_USER:$SVC_GROUP" {} +
    changed "Data in $STORAGE_ROOT is now owned by $SVC_USER:$SVC_GROUP."
  else
    unchanged "data in $STORAGE_ROOT already owned by $SVC_USER:$SVC_GROUP"
  fi
}

# Drop-in letting the sandbox write to a storage.root outside $DEST/data (and
# reach /home or /root when the storage root or the install lives there).
# Removed again when the root is back inside $DEST/data.
install_storage_dropins() {
  local svc dir file want="" home_ro=0 rw
  if [[ "$STORAGE_ROOT/" != "$DEST_REAL/data/"* ]]; then
    rw="${STORAGE_ROOT//%/%%}"
    want="[Service]"$'\n'"# Written by install.sh/upgrade.sh from storage.root in config.yaml."$'\n'"ReadWritePaths=\"$rw\""$'\n'
  fi
  if [[ "$STORAGE_ROOT/" == /home/* || "$STORAGE_ROOT/" == /root/* \
        || "$DEST_REAL/" == /home/* || "$DEST_REAL/" == /root/* ]]; then
    home_ro=1
  fi
  if [ "$home_ro" -eq 1 ]; then
    [ -n "$want" ] || want="[Service]"$'\n'"# Written by install.sh/upgrade.sh: the install lives under /home."$'\n'
    want+="ProtectHome=read-only"$'\n'
  fi
  for svc in "${SVC_NAMES[@]}"; do
    dir="$SYSTEMD_DIR/$svc.service.d"
    file="$dir/10-storage.conf"
    if [ -n "$want" ]; then
      if [ "$(sudo cat "$file" 2>/dev/null || true)" = "${want%$'\n'}" ]; then
        unchanged "$file already current"
      else
        sudo mkdir -p -- "$dir"
        printf '%s' "$want" | sudo tee "$file" >/dev/null
        sudo chmod 644 "$file"
        UNITS_CHANGED=1
        changed "Wrote $file (storage outside $DEST/data)."
      fi
    elif sudo test -e "$file"; then
      sudo rm -f -- "$file"
      sudo rmdir --ignore-fail-on-non-empty "$dir"
      UNITS_CHANGED=1
      changed "Removed stale $file."
    fi
  done
  [ -n "$want" ] || unchanged "storage is inside $DEST/data — no drop-ins needed"
}

# Installs the shipped units (User= placeholder and paths rewritten) only where they
# differ from what is installed.
install_units() {
  local tmp sctl f name n=0
  sctl="$(command -v systemctl)"
  tmp="$(mktemp -d)"
  for f in "$DEST"/deploy/reolapse-*.service "$DEST"/deploy/reolapse-*.timer "$DEST"/deploy/reolapse-*.path; do
    name="$(basename "$f")"
    sed -e "s|^User=ubuntu\$|User=$SVC_USER|" \
        -e "s|/opt/reolapse|$DEST|g" -e "s|^ExecStart=/usr/bin/systemctl |ExecStart=$sctl |" \
        "$f" > "$tmp/$name"
    if sudo cmp -s "$tmp/$name" "$SYSTEMD_DIR/$name" 2>/dev/null; then
      continue
    fi
    sudo install -m 0644 -o root -g root "$tmp/$name" "$SYSTEMD_DIR/$name"
    changed "Installed $SYSTEMD_DIR/$name."
    n=$((n + 1))
  done
  rm -rf "$tmp"
  if [ "$n" -gt 0 ]; then UNITS_CHANGED=1; else unchanged "systemd units already current"; fi
}

# The old Restart-button sudo rule is replaced by the restart trigger; nothing
# should keep passwordless sudo for this service.
remove_old_sudoers() {
  if sudo test -e "$SUDOERS_FILE"; then
    sudo rm -f -- "$SUDOERS_FILE"
    changed "Removed $SUDOERS_FILE (the Restart button no longer needs sudo)."
  else
    unchanged "no $SUDOERS_FILE to remove"
  fi
}

enable_restart_path() {
  if sudo systemctl is-enabled --quiet reolapse-restart.path 2>/dev/null; then
    unchanged "reolapse-restart.path already enabled"
  else
    sudo systemctl enable reolapse-restart.path
    changed "Enabled reolapse-restart.path."
  fi
  # Idempotent when running; picks up an edited path unit after daemon-reload.
  sudo systemctl restart reolapse-restart.path
}

# Warn (never fail) if the service user can't do what it needs to.
verify_service_access() {
  local bad=0
  { sudo -u "$SVC_USER" test -r "$DEST/capture.py" && sudo -u "$SVC_USER" test -x "$DEST/venv/bin/python"; } \
    || { warn "$SVC_USER can't read the code or venv in $DEST (parent directory permissions?)."; bad=1; }
  if [ -f "$DEST/config.yaml" ]; then
    { sudo -u "$SVC_USER" test -r "$DEST/config.yaml" && sudo -u "$SVC_USER" test -w "$DEST/config.yaml"; } \
      || { warn "$SVC_USER can't read+write $DEST/config.yaml."; bad=1; }
  fi
  [ ! -f "$DEST/.env" ] || sudo -u "$SVC_USER" test -r "$DEST/.env" \
    || { warn "$SVC_USER can't read $DEST/.env."; bad=1; }
  sudo -u "$SVC_USER" test -w "$STORAGE_ROOT" \
    || { warn "$SVC_USER can't write $STORAGE_ROOT (check the permissions of its parent directories)."; bad=1; }
  [ "$bad" -eq 1 ] || unchanged "service user can read the code and write its data"
}

# Idempotent: safe on a fresh install, on an install still running as the admin
# or root, and on an already-migrated one (prints "ok:" lines, changes nothing).
migrate_service_user() {
  info "Setting up the '$SVC_USER' service user (code owned by $ADMIN_USER)…"
  validate_service_user
  resolve_storage_root
  ensure_service_user
  fix_code_ownership
  fix_config_files
  fix_data_ownership
  install_units
  install_storage_dropins
  remove_old_sudoers
  if [ "$UNITS_CHANGED" -eq 1 ]; then sudo systemctl daemon-reload; fi
  enable_restart_path
  verify_service_access
}


preflight() {
  if [ "$(id -u)" -eq 0 ]; then
    err "Run this as a normal user with sudo — not as root."
    err "The code stays owned by your normal account; the script uses sudo where needed."
    exit 1
  fi
  have sudo    || { err "sudo is required."; exit 1; }
  have apt-get || { err "This installer targets Debian/Ubuntu (apt). Use the README's manual steps on other distros."; exit 1; }
  [ -d /run/systemd/system ] || { err "systemd not detected. On Docker, use the 'Quick start (Docker)' method instead."; exit 1; }
}

install_packages() {
  info "Installing system packages (git, ffmpeg, python3, venv)…"
  sudo apt-get update -y
  sudo apt-get install -y git ffmpeg python3 python3-venv
}

# Which ref to install: an explicit REOLAPSE_REF wins; otherwise the latest
# release tag, offered against `main` via an interactive prompt (read from
# /dev/tty so it works even through `curl | bash`). Non-interactive or no
# releases yet -> sensible default.
pick_ref() {
  if [ -n "${REOLAPSE_REF:-}" ]; then echo "$REOLAPSE_REF"; return; fi
  local latest
  latest="$(git ls-remote --tags --refs "$REPO_URL" 'v*' 2>/dev/null \
            | awk -F/ '{print $NF}' | sort -V | tail -1)"
  if [ -z "$latest" ]; then echo "main"; return; fi          # no releases yet
  if [ "${REOLAPSE_YES:-}" = "1" ] || [ ! -e /dev/tty ]; then
    echo "$latest"; return                                    # non-interactive
  fi
  {
    printf '\nInstall which version?\n'
    printf '  1) %s   (latest stable release — recommended)\n' "$latest"
    printf '  2) main  (latest development code)\n'
    printf 'Choice [1]: '
  } > /dev/tty
  local choice=""
  read -r choice < /dev/tty || true
  case "$choice" in
    2|main|dev|development) echo "main" ;;
    *) echo "$latest" ;;
  esac
}

fetch_source() {
  sudo mkdir -p "$DEST"
  # Just the top directory (so the clone below works). Everything inside is
  # fixed by migrate_service_user, which never blind-chowns the data.
  sudo chown "$ADMIN_USER:$ADMIN_GROUP" "$DEST"
  if [ -d "$DEST/.git" ]; then
    info "Updating existing checkout at $DEST to $REF…"
    git -C "$DEST" fetch --tags --force origin
    local rev
    rev="$(git -C "$DEST" rev-parse -q --verify "origin/$REF" \
           || git -C "$DEST" rev-parse -q --verify "$REF")" \
      || { err "Could not resolve ref '$REF'."; exit 1; }
    git -C "$DEST" reset --hard "$rev"
  elif [ -z "$(ls -A "$DEST" 2>/dev/null)" ]; then
    info "Cloning ReoLapse ($REF) into $DEST…"
    git clone --branch "$REF" --depth 1 "$REPO_URL" "$DEST"
  else
    err "$DEST exists, isn't a ReoLapse checkout, and isn't empty. Move it or set REOLAPSE_DIR."
    exit 1
  fi
}

setup_venv() {
  info "Creating the Python venv and installing dependencies…"
  python3 -m venv "$DEST/venv"
  "$DEST/venv/bin/pip" install --quiet --upgrade pip
  "$DEST/venv/bin/pip" install -r "$DEST/requirements.txt"
}

setup_config() {
  if [ ! -f "$DEST/config.yaml" ]; then
    cp "$DEST/config.example.yaml" "$DEST/config.yaml"
    info "Created config.yaml from the example — edit it for your cameras."
  else
    warn "config.yaml already exists — left untouched."
  fi
  if [ ! -f "$DEST/.env" ]; then
    cp "$DEST/.env.example" "$DEST/.env"
    info "Created .env from the example — set REOLINK_PASSWORD."
  else
    warn ".env already exists — left untouched."
  fi
  # Ownership and modes (admin:reolapse 0660 / 0640) are applied in
  # migrate_service_user, once the service user exists.
}

enable_services() {
  info "Enabling the nightly build timers (the restart path unit is enabled above)…"
  sudo systemctl enable --now reolapse-daily.timer reolapse-yearly.timer
  info "Enabling the capture service (NOT starting it — it needs your config first)…"
  sudo systemctl enable reolapse-capture.service
  info "Starting the web UI…"
  if ! sudo systemctl enable --now reolapse-web.service; then
    warn "Web service didn't start cleanly — check: journalctl -u reolapse-web.service -n 30"
  fi
}

print_next_steps() {
  local ip; ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  printf '\n%sReoLapse is installed.%s\n\n' "$c_bold" "$c_rst"
  cat <<EOF
Next steps:
  1. Set your cameras + credentials, either by editing:
       $DEST/config.yaml   (cameras, location, capture settings)
       $DEST/.env          (set REOLINK_PASSWORD)
     …or from the web UI's Config tab:
       http://${ip:-<this-host>}:8080/
  2. Once configured, start capturing:
       sudo systemctl start reolapse-capture.service
     The services run as the '$SVC_USER' user. Edit config.yaml and .env as
     yourself — no sudo needed (you own them; the service reads them).
  3. Set the machine timezone so capture days match local midnight:
       sudo timedatectl set-timezone America/Chicago   # your zone

The web UI and nightly build timers are already running.

Reminder: ReoLapse has no login on the video pages and ships no TLS — keep it on
your LAN, behind a VPN or reverse proxy for any remote access.
EOF
}

main() {
  trap 'err "Install failed (line $LINENO). Nothing was started; fix the error and re-run."' ERR
  preflight
  install_packages
  REF="$(pick_ref)"
  info "Installing ref: $REF"
  fetch_source
  setup_venv
  setup_config
  migrate_service_user
  enable_services
  print_next_steps
}

main "$@"
