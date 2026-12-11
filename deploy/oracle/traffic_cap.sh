#!/bin/bash
# Stops serving once this month's outgoing traffic passes CAP_GB, so the VM never reaches
# Oracle's paid egress (10 TB a month is free); serves again when the month changes and the
# count starts over. setup.sh installs it with a systemd timer that runs it every 5 minutes.
# While Caddy is stopped the Worker gets no answer from the VM and sends calls to Modal.
set -euo pipefail
CAP_GB=${CAP_GB:-7000}
iface=$(ip route show default | awk '{print $5; exit}')
tx=$(vnstat -i "$iface" --json m 1 | python3 -c '
import json, sys
month = json.load(sys.stdin)["interfaces"][0]["traffic"]["month"]
print(month[0]["tx"] if month else 0)')
if (( tx > CAP_GB * 1000 ** 3 )); then
  if systemctl is-active -q caddy; then
    systemctl stop caddy
    logger -t traffic-cap "stopped caddy: $((tx / 1000 ** 3)) GB sent this month (cap $CAP_GB GB)"
  fi
elif ! systemctl is-active -q caddy; then
  systemctl start caddy
  logger -t traffic-cap "started caddy: $((tx / 1000 ** 3)) GB sent this month (cap $CAP_GB GB)"
fi
