#!/bin/bash
# =============================================================================
# Template script for launching a browser profile on Linux
# =============================================================================
# Copy this file and configure it for each account:
#   cp accounts/example_profile.sh accounts/MyProfile.sh
#
# First-time setup (run manually once per profile):
#   bash accounts/MyProfile.sh
#   1. Log into https://bandit.camp/
#   2. Load/verify the RainAssistant extension and set PROFILE_NAME in its popup
#
# Note: Do NOT pass https://bandit.camp/ on the command line here.
# RainAssistant opens a profile-titled tab for window pairing, and RainCollector
# switches/opens bandit.camp via the extension after pairing.
# =============================================================================

# === SETTINGS (customize for your profile) ===
PROFILE_NAME="ExampleProfile"
PROFILE_DIR="$HOME/.config/raincollector-profiles/$PROFILE_NAME"
# System Chrome/Chromium binary path:
CHROME_BIN="/usr/bin/google-chrome"
# Alternatives:
#   /usr/bin/chromium
#   /usr/bin/chromium-browser
#   /path/to/chrome.AppImage

mkdir -p "$PROFILE_DIR"

export DISPLAY="${DISPLAY:-:0}"

if [ -f "$CHROME_BIN" ] && [ ! -x "$CHROME_BIN" ]; then
    chmod +x "$CHROME_BIN" 2>/dev/null || true
fi

CHROME_ARGS=(
    --user-data-dir="$PROFILE_DIR"
    --password-store=basic
    --no-first-run
    --no-default-browser-check
    --window-size=1920,1080
    --window-position=0,0
)

# Apply a 5-minute safety timeout only when launched by RainCollector.
# Manual runs stay open indefinitely so you can configure the profile safely.
if [ "${RAINCOLLECTOR_MANAGED:-0}" = "1" ]; then
    exec timeout 5m "$CHROME_BIN" "${CHROME_ARGS[@]}"
else
    exec "$CHROME_BIN" "${CHROME_ARGS[@]}"
fi
