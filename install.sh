#!/usr/bin/env bash
set -e

BIN="$HOME/.local/bin/timetracker"
APPS="$HOME/.local/share/applications/timetracker.desktop"

ln -sf "$(pwd)/timetracker.py" "$BIN"
chmod +x timetracker.py

sed "s|Exec=.*|Exec=python3 $BIN|" timetracker.desktop > "$APPS"

echo "Installed to $BIN"
echo "Desktop entry: $APPS"
