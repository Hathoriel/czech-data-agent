#!/bin/sh
# Runs deploy/oracle/retry_create.sh every 5 minutes until the VM exists (it then removes this
# job itself). Uninstall early: launchctl bootout gui/$(id -u)/cz.czech-open-data.oracle-retry
set -e
repo=$(cd "$(dirname "$0")/../.." && pwd)
label=cz.czech-open-data.oracle-retry
target="$HOME/Library/LaunchAgents/$label.plist"
cat > "$target" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$repo/deploy/oracle/retry_create.sh</string></array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/czech-open-data-oracle-retry.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/czech-open-data-oracle-retry.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$target"
echo "Installed; log: ~/Library/Logs/czech-open-data-oracle-retry.log"
