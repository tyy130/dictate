#!/usr/bin/env bash
# ===============================================
#   _____ _   ___ _____ ___ ___ ___  _____   __
#  |_   _/_\ / __|_   _|_ _/ __|   \| __\ \ / /
#    | |/ _ \ (__  | |  | | (__| |) | _| \ V /
#    |_/_/ \_\___| |_| |___\___|___/|___| \_/
#                                     v0.01.0-a
# ===============================================
# Dictate — One-shot installer
# Sets up venv, deps, and adds to desktop applications + autostart

set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo ""
echo "🎙️  Installing Dictate..."
echo ""

# 1. Venv
if [ ! -d ".venv" ]; then
    echo "📦 Creating virtual environment..."
    python3 -m venv --system-site-packages .venv
fi

source .venv/bin/activate
echo "📥 Installing Python packages..."
pip install -r requirements.txt --quiet

python3 -c "import gi, faster_whisper, pynput, sounddevice, Xlib; print('   ✅ All packages verified')"

# 2. Desktop entry (shows in app menu)
DESKTOP_FILE="$HOME/.local/share/applications/dictate.desktop"
mkdir -p "$(dirname "$DESKTOP_FILE")"
cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Dictate
Comment=Voice-to-Text — Hold Space to dictate
Exec=$DIR/.venv/bin/python3 $DIR/dictate.py
Icon=$DIR/icons/mic-listening.svg
Terminal=false
Categories=Utility;Accessibility;Audio;
Keywords=voice;speech;dictation;transcribe;
StartupNotify=false
EOF

# 3. Autostart entry (runs on login)
AUTOSTART_FILE="$HOME/.config/autostart/dictate.desktop"
mkdir -p "$(dirname "$AUTOSTART_FILE")"
cp "$DESKTOP_FILE" "$AUTOSTART_FILE"
echo "X-GNOME-Autostart-enabled=true" >> "$AUTOSTART_FILE"

# 4. Update desktop database
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

echo ""
echo "✅ Installed!"
echo ""
echo "   🔍 Find 'Dictate' in your app menu"
echo "   🔄 Auto-starts on login"
echo "   🎙️  Hold Space to record → release to type"
echo ""
echo "   Starting now..."
echo ""

# 5. Launch
nohup "$DIR/.venv/bin/python3" "$DIR/dictate.py" > "$DIR/dictate.log" 2>&1 &
echo "   🚀 Running (PID $!)"
