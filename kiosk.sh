#!/bin/bash
# Opens the HMI page full screen on the Pi's display. Started by the desktop at login
# (setup_pi.sh adds ~/.config/autostart/dsif-hmi-kiosk.desktop).
#
#   kiosk.sh [port]          default port 8080

PORT="${1:-8080}"
URL="http://localhost:${PORT}/?kiosk=1"

# 1. Wait (up to 2 minutes) for the HMI server to answer, so the screen doesn't
#    open on a "can't reach this page" error while the Pi is still booting.
for _ in $(seq 120); do
    if python3 - "$PORT" <<'EOF' 2>/dev/null
import sys, urllib.request
urllib.request.urlopen(f"http://localhost:{sys.argv[1]}/api/status", timeout=2)
EOF
    then break; fi
    sleep 1
done

# 2. Find Chromium (called "chromium" on newer Raspberry Pi OS, "chromium-browser" on older).
BROWSER="$(command -v chromium || command -v chromium-browser)"
if [ -z "$BROWSER" ]; then
    echo "Chromium not found. Install it with: sudo apt install chromium" >&2
    exit 1
fi

# 3. After a power cut Chromium thinks it crashed and shows a "Restore pages?" bubble.
#    Mark the last session as closed normally.
PREFS="$HOME/.config/chromium/Default/Preferences"
if [ -f "$PREFS" ]; then
    sed -i 's/"exited_cleanly":false/"exited_cleanly":true/; s/"exit_type":"[^"]*"/"exit_type":"Normal"/' "$PREFS"
fi

# 4. Full screen, no pop-ups, no swipe-back, no pinch zoom, no keyring prompt.
exec "$BROWSER" \
    --kiosk \
    --noerrdialogs \
    --disable-infobars \
    --no-first-run \
    --disable-session-crashed-bubble \
    --disable-features=Translate \
    --overscroll-history-navigation=0 \
    --disable-pinch \
    --password-store=basic \
    --check-for-update-interval=31536000 \
    "$URL"
