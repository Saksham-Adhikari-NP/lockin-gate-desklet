#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

if [[ -d ".git" ]]; then
    echo "Pulling latest update from GitHub (your data/ folder is untouched)..."
    git pull --ff-only
else
    echo "Not a git clone — re-download ZIP from GitHub and keep your existing data/ folder."
    exit 1
fi

# Re-sync Cinnamon desklet copy if installed
if [[ -d "$HOME/.local/share/cinnamon/desklets/lock-in-gate@local" ]]; then
    cp "$DIR/desklet.js" "$HOME/.local/share/cinnamon/desklets/lock-in-gate@local/desklet.js"
    echo "Updated Cinnamon desklet.js"
    if command -v gdbus >/dev/null 2>&1; then
        gdbus call --session --dest org.Cinnamon --object-path /org/Cinnamon \
            --method org.Cinnamon.ReloadXlet 'lock-in-gate@local' 'DESKLET' >/dev/null 2>&1 || true
    fi
fi

echo "Restarting LOCK IN..."
pkill -TERM -f "$DIR/gate_widget.py" 2>/dev/null || true
pkill -TERM -f "$DIR/lockin_desktop.py" 2>/dev/null || true
sleep 1

if [[ "$(uname -s)" == "Darwin" ]]; then
    nohup python3 "$DIR/lockin_desktop.py" >/tmp/lockin-gate.log 2>&1 &
    echo "Updated and relaunched LOCK IN on macOS!"
else
    ./install.sh
fi
