#!/bin/bash
# =============================================================================
# RainCollector — Linux startup script
# =============================================================================
# Requires X11 with an HDMI dummy plug or Xvfb.
# Ensure xdotool is installed: sudo apt install xdotool
# =============================================================================

set -e

cd "$(dirname "$0")"

# Ensure scripts are executable automatically
chmod +x start.sh rainctl 2>/dev/null || true
if compgen -G "accounts/*.sh" > /dev/null; then
    chmod +x accounts/*.sh 2>/dev/null || true
fi

# Initialize config.yaml on first run if absent
if [ ! -f "config.yaml" ] && [ -f "config.example.yaml" ]; then
    cp config.example.yaml config.yaml
    echo "Created default config.yaml from config.example.yaml"
fi

# X11 display (for HDMI dummy plug / Xvfb)
export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"

# Activate virtual environment
if [ -d "venv" ]; then
    source venv/bin/activate
fi

echo "Starting RainCollector..."
echo "  DISPLAY=$DISPLAY"
echo "  Python: $(python3 --version)"

python3 main.py
