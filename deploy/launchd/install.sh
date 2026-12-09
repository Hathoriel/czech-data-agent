#!/bin/sh
# Installs the nightly `refresh --push` job for the current user (uninstall: launchctl bootout).
set -e
repo=$(cd "$(dirname "$0")/../.." && pwd)
label=cz.czech-open-data.refresh
target="$HOME/Library/LaunchAgents/$label.plist"
sed -e "s|__REPO__|$repo|g" -e "s|__LOGS__|$HOME/Library/Logs|g" "$repo/deploy/launchd/$label.plist" > "$target"
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$target"
echo "Installed $target; log: ~/Library/Logs/czech-open-data-refresh.log"
