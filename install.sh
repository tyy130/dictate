#!/usr/bin/env bash
# Dictate v0.4.0 installer: venv, deps, systemd user service.
# Usage: bash install.sh             (install, don't start at login)
#        bash install.sh --autostart (also start at login)
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

for tool in pw-record xdotool; do
    command -v "$tool" >/dev/null || echo "Warning: $tool not found (sudo apt install ${tool/pw-record/pipewire-bin})"
done

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -r requirements.txt --quiet
.venv/bin/python -c "import faster_whisper, numpy, Xlib" && echo "Packages OK"

# Download the configured model once, so runtime can stay fully offline.
MODEL=$(.venv/bin/python -c "import json;print(json.load(open('config.json')).get('model','base'))" 2>/dev/null || echo base)
.venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('$MODEL', device='cpu', compute_type='int8')" \
    && echo "Model $MODEL cached"

# App menu entry (same mic icon as the panel applet)
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/dictate.desktop" <<DESKEOF
[Desktop Entry]
Type=Application
Name=Dictate
Comment=Voice to text: hold Ctrl+Space, speak, release
Exec=sh -c "systemctl --user start dictate.service; xlet-settings applet dictate@tacticdev"
Icon=$DIR/icons/dictate.svg
Terminal=false
Categories=Utility;Accessibility;
Keywords=voice;speech;dictation;transcribe;microphone;
StartupNotify=false
DESKEOF
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

UNIT="$HOME/.config/systemd/user/dictate.service"
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<UNITEOF
[Unit]
Description=Dictate voice-to-text (hold hotkey, speak, release)
After=graphical-session.target pipewire.service
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=$DIR/.venv/bin/python3 $DIR/dictate.py
Environment=HF_HUB_OFFLINE=1
Restart=on-failure
RestartSec=3
Slice=app.slice

[Install]
WantedBy=default.target
UNITEOF
systemctl --user daemon-reload

if [ "${1:-}" = "--autostart" ]; then
    systemctl --user enable --now dictate.service
    echo "Dictate is running and will start at login."
else
    echo "Installed. Start it with: systemctl --user start dictate.service"
    echo "Start at login with:    bash install.sh --autostart"
fi
