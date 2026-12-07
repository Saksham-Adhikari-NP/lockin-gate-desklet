#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "Installing LOCK IN — GATE CS 2028 desklet..."

HAS_GTK=0
if python3 -c "import gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk; import cairo" 2>/dev/null; then
    HAS_GTK=1
fi

IS_CINNAMON=0
if [[ "${XDG_CURRENT_DESKTOP:-}" == *Cinnamon* ]] || pgrep -x cinnamon >/dev/null 2>&1; then
    IS_CINNAMON=1
fi

if [[ "$HAS_GTK" -eq 1 && "$IS_CINNAMON" -eq 1 ]]; then
    echo "Detected Linux Mint Cinnamon + GTK3 — installing native Cinnamon wallpaper desklet!"
    python3 "$DIR/gate_widget.py" --install
    nohup python3 "$DIR/gate_widget.py" >/tmp/lockin-gate.log 2>&1 &
    echo "Done! Your wallpaper desklet is live (it starts automatically on login)."
    exit 0
fi

if [[ "$HAS_GTK" -eq 1 ]]; then
    EXEC_CMD="/usr/bin/python3 \"$DIR/gate_widget.py\" --desktop"
    echo "Detected Linux + GTK3 — installing desktop widget + autostart!"
else
    EXEC_CMD="/usr/bin/python3 \"$DIR/lockin_desktop.py\""
    echo "Installing portable desktop widget (Tkinter) + autostart!"
fi

mkdir -p "$HOME/.local/share/applications" "$HOME/.config/autostart"
cat > "$HOME/.local/share/applications/gate-lock-in.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LOCK IN — GATE CS 2028
Comment=Study timer, floating HUD, syllabus tracker & rival sync
Exec=$EXEC_CMD
Icon=$DIR/icon.svg
Terminal=false
Categories=Education;Utility;
StartupNotify=false
X-GNOME-Autostart-enabled=true
EOF
chmod +x "$HOME/.local/share/applications/gate-lock-in.desktop"
cp "$HOME/.local/share/applications/gate-lock-in.desktop" "$HOME/.config/autostart/gate-lock-in.desktop"

nohup bash -c "$EXEC_CMD" >/tmp/lockin-gate.log 2>&1 &
echo "Done! LOCK IN is running and added to your startup apps."
