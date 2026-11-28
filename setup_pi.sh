#!/bin/bash
# One-time setup of the DSIF live-progress HMI on a Raspberry Pi (Raspberry Pi OS with desktop).
#
#   bash setup_pi.sh              install, or update after copying new code
#   bash setup_pi.sh --dry-run    show what would be done, change nothing
#   bash setup_pi.sh --no-kiosk   server only, no full-screen browser (e.g. a Pi without a screen)
#   bash setup_pi.sh --uninstall  remove the service and the autostart entry
#
# Run it as your normal user from inside the RPI_Software_ADAM folder; it asks for
# your password (sudo) only for the steps that need it.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(id -un)"
SERVICE="dsif-hmi"
UNIT="/etc/systemd/system/${SERVICE}.service"
AUTOSTART="$HOME/.config/autostart/dsif-hmi-kiosk.desktop"
PY="${PYTHON:-python3}"
DRY=0; KIOSK=1; UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --dry-run)   DRY=1 ;;
        --no-kiosk)  KIOSK=0 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)   sed -n '2,10p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (see --help)"; exit 2 ;;
    esac
done

say() { printf '\n== %s\n' "$*"; }
# run CMD...: run it, or with --dry-run just print it.
run() { if [ "$DRY" = 1 ]; then echo "   would run: $*"; else "$@"; fi; }
# write FILE [sudo] <<EOF ... EOF: write stdin to FILE (as root if "sudo"), or print it.
write() {
    local file="$1" content
    content="$(cat)"
    if [ "$DRY" = 1 ]; then
        echo "   would write $file:"; printf '%s\n' "$content" | sed 's/^/     | /'; return
    fi
    if [ "${2:-}" = sudo ]; then
        printf '%s\n' "$content" | sudo tee "$file" > /dev/null
    else
        mkdir -p "$(dirname "$file")"; printf '%s\n' "$content" > "$file"
    fi
}

if [ "$(id -u)" = 0 ]; then
    echo "Run this as your normal user, not with sudo (it asks for sudo itself when needed)."
    exit 1
fi

# The server writes logs here and this script edits files here, so the folder must be
# yours. (Copies made with sudo, or from Windows, sometimes arrive read-only or owned by root.)
if [ ! -w "$HERE" ] || [ ! -w "$HERE/hmi.toml" ]; then
    echo "You ($USER_NAME) can't write to $HERE (owner: $(stat -c %U "$HERE"))."
    echo "Fix it with:"
    echo "    sudo chown -R $USER_NAME:$USER_NAME \"$HERE\" && chmod -R u+rwX \"$HERE\""
    echo "then run:  bash setup_pi.sh"
    exit 1
fi

# ------------------------------------------------------------------ uninstall
if [ "$UNINSTALL" = 1 ]; then
    say "Removing the HMI service and the kiosk autostart"
    run sudo systemctl disable --now "$SERVICE" || true
    run sudo rm -f "$UNIT"
    run sudo systemctl daemon-reload
    run rm -f "$AUTOSTART"
    echo "Done. $HERE, your job files and logs were left in place."
    exit 0
fi

# ------------------------------------------------------------------ 1. Python
say "1/6 Checking Python"
"$PY" - <<'EOF'
import sys
if sys.version_info < (3, 11):
    sys.exit(f"Python 3.11 or newer is needed (this is {sys.version.split()[0]}). "
             "Use a current Raspberry Pi OS (Bookworm or later).")
print("   Python", sys.version.split()[0], "- OK (only the standard library is used, nothing to install)")
EOF
PY_ABS="$(command -v "$PY")"

# Files copied from Windows can arrive with Windows line endings, which break bash scripts.
run sed -i 's/\r$//' "$HERE/kiosk.sh" "$HERE/setup_pi.sh"

# ------------------------------------------------------------------ 2. settings
say "2/6 Reading the settings (hmi.toml)"
read -r PORT DUET_HOST JOBS_DIR < <(cd "$HERE" && "$PY" -c '
from config import load_config
c = load_config()
print(c.server.port, c.duet.host or "-", c.jobs.folder)')
echo "   web port:  $PORT"
echo "   job files: $JOBS_DIR"
if [ "$DUET_HOST" = "-" ]; then
    echo "   Duet:      NOT SET YET. Edit $HERE/hmi.toml ([duet] host), then run:"
    echo "              sudo systemctl restart $SERVICE"
else
    echo "   Duet:      $DUET_HOST"
fi

# ------------------------------------------------------------------ 3. job folder
say "3/6 Folder for job files"
run mkdir -p "$JOBS_DIR"
echo "   $JOBS_DIR (send <part>.nc and <part>_job.json here from the PC)"

# ------------------------------------------------------------------ 4. service
say "4/6 Installing the server as a service ($SERVICE): starts at boot, restarts if it stops"
write "$UNIT" sudo <<EOF
[Unit]
Description=DSIF live-progress HMI (web page on port $PORT)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$HERE
ExecStart=$PY_ABS "$HERE/server.py"
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
run sudo systemctl daemon-reload
run sudo systemctl enable "$SERVICE"
run sudo systemctl restart "$SERVICE"

# ------------------------------------------------------------------ 5. kiosk
if [ "$KIOSK" = 1 ]; then
    say "5/6 Full-screen display when the desktop starts"
    run chmod +x "$HERE/kiosk.sh"
    write "$AUTOSTART" <<EOF
[Desktop Entry]
Type=Application
Name=DSIF HMI kiosk
Comment=Full-screen DSIF live-progress display
Exec="$HERE/kiosk.sh" $PORT
X-GNOME-Autostart-enabled=true
EOF
    if ! command -v chromium > /dev/null && ! command -v chromium-browser > /dev/null; then
        echo "   WARNING: Chromium is not installed. Install it with:  sudo apt install chromium"
    fi
    if command -v raspi-config > /dev/null; then
        echo "   Logging in to the desktop automatically at boot (no keyboard needed):"
        run sudo raspi-config nonint do_boot_behaviour B4
    fi
else
    say "5/6 Full-screen display: skipped (--no-kiosk)"
    run rm -f "$AUTOSTART"
fi

# ------------------------------------------------------------------ 6. screen blanking
say "6/6 Keeping the screen on (no blanking)"
if command -v raspi-config > /dev/null; then
    run sudo raspi-config nonint do_blanking 1
else
    echo "   raspi-config not found: turn off screen blanking in the desktop settings."
fi

# ------------------------------------------------------------------ check
if [ "$DRY" = 1 ]; then
    say "Dry run finished: nothing was changed."
    exit 0
fi
say "Checking the server"
sleep 3
if "$PY" - "$PORT" <<'EOF'
import json, sys, urllib.request
p = json.load(urllib.request.urlopen(f"http://localhost:{sys.argv[1]}/api/status", timeout=5))
print(f"   Server is running. Status: {p['phase']} - {p['message']}")
EOF
then
    IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
    echo
    echo "Done. The screen opens at the next login/reboot (or run: $HERE/kiosk.sh $PORT)."
    echo "From a laptop on the same network: http://${IP:-<pi address>}:$PORT"
    echo "Server messages:  journalctl -u $SERVICE -f"
else
    echo "   The server did not answer. See what went wrong with:  journalctl -u $SERVICE -n 50"
    exit 1
fi
