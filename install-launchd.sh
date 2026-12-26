#!/bin/sh
# Install (or reinstall) the daily price sync as a launchd agent.
#   ./install-launchd.sh            install and load
#   ./install-launchd.sh uninstall  remove
set -eu
LABEL=local.coles-sync
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DIR=$(cd "$(dirname "$0")" && pwd)
LOG="$HOME/Library/Logs/coles-sync.log"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = uninstall ]; then
    rm -f "$PLIST"
    echo "removed $LABEL"
    exit 0
fi

[ -x "$DIR/.venv/bin/python" ] || { echo "missing $DIR/.venv" >&2; exit 1; }
[ -f "$DIR/watchlist.json" ] || { echo "create $DIR/watchlist.json first (see watchlist.example.json)" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$DIR/.venv/bin/python</string>
        <string>$DIR/sync.py</string>
    </array>
    <key>WorkingDirectory</key><string>$DIR</string>
    <key>StartCalendarInterval</key>
    <array>
        <dict><key>Hour</key><integer>7</integer><key>Minute</key><integer>30</integer></dict>
        <dict><key>Hour</key><integer>17</integer><key>Minute</key><integer>30</integer></dict>
    </array>
    <key>EnvironmentVariables</key>
    <dict><key>COLES_SYNC_JITTER</key><string>3600</string></dict>
    <key>StandardOutPath</key><string>$LOG</string>
    <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
plutil -lint "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "loaded $LABEL (random time 07:30-08:30 and 17:30-18:30). Test now:  COLES_SYNC_JITTER=0 .venv/bin/python sync.py"
echo "log: $LOG"
