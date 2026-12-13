#!/bin/zsh
# Runs Sahayak as a macOS login service: starts at login, restarts if it crashes.
# Usage: scripts/service.sh install | uninstall | restart | status | log
set -euo pipefail
LABEL=com.openagents.mailagent
DIR=${0:A:h:h}
PLIST=~/Library/LaunchAgents/$LABEL.plist
LOG=~/Library/Logs/mailagent.log
TARGET=gui/$(id -u)

case ${1:-} in
install)
  [[ -x $DIR/.venv/bin/python ]] || { echo "Run 'uv sync' in $DIR first"; exit 1; }
  if lsof -nP -iTCP:8765 -sTCP:LISTEN >/dev/null; then
    echo "Something is already running on port 8765: stop the app you started by hand first (Ctrl+C)."; exit 1
  fi
  mkdir -p ~/Library/LaunchAgents ~/Library/Logs
  cat > $PLIST <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$DIR/.venv/bin/python</string><string>-m</string><string>mailagent</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF
  launchctl bootout $TARGET/$LABEL 2>/dev/null || true
  launchctl bootstrap $TARGET $PLIST
  echo "Installed. It starts at login and restarts after a crash. UI: http://127.0.0.1:8765  Log: $LOG"
  ;;
uninstall)
  launchctl bootout $TARGET/$LABEL 2>/dev/null || true
  rm -f $PLIST
  echo "Removed. Start it by hand with: uv run python -m mailagent"
  ;;
restart) launchctl kickstart -k $TARGET/$LABEL && echo "Restarted." ;;
status)  launchctl print $TARGET/$LABEL | grep -E "^\s*(state|pid|last exit code)" ;;
log)     tail -n 100 -f $LOG ;;
*) echo "Usage: $0 install | uninstall | restart | status | log"; exit 1 ;;
esac
