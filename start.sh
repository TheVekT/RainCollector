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

# Auto-detect and activate virtual environment (venv or .venv)
PYTHON_BIN=""
for candidate in "$PWD/venv" "$PWD/.venv"; do
    if [ -x "$candidate/bin/python3" ]; then
        source "$candidate/bin/activate"
        PYTHON_BIN="$candidate/bin/python3"
        break
    elif [ -x "$candidate/bin/python" ]; then
        source "$candidate/bin/activate"
        PYTHON_BIN="$candidate/bin/python"
        break
    fi
done
PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "Starting RainCollector..."
echo "  DISPLAY=$DISPLAY"
echo "  Python: $("$PYTHON_BIN" --version) ($PYTHON_BIN)"

"$PYTHON_BIN" main.py
