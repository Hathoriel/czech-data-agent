#!/bin/bash
# Sets up the always-on public server on an Oracle Cloud Always Free VM (Ampere A1, Ubuntu 24.04).
# deploy/oracle/poc.sh copies the code to the VM and runs it; safe to run again. Alone:
#
#   ssh ubuntu@IP "PROXY_SECRET=... bash -s" < deploy/oracle/setup.sh
#
# (then it clones the repo from GitHub when app/ is not there yet.)
# PROXY_SECRET is the Worker's secret of that name (the Modal secret czech-open-data-proxy
# holds the same value). The VM then serves https://<IP with dashes>.sslip.io; Caddy gets the
# certificate from Let's Encrypt. Layout under /srv/czech-open-data:
#   app/         the code (git clone) and its .venv
#   index/<ver>/ index versions written by deploy/oracle/push_index.sh; current -> the newest
#   cache/       downloaded data, shared by all versions
#   usage/       the usage log (`czech-data-agent stats --hosted`)
# A timer stops Caddy once a month's outgoing traffic passes CAP_GB (default 7000), below
# the 10 TB Oracle gives free (traffic_cap.sh).
set -euo pipefail

REPO=https://github.com/Hathoriel/czech-data-agent
DATASET=Hathoriel/czech-data-agent-index
ROOT=/srv/czech-open-data
PROXY_SECRET=${PROXY_SECRET:-}  # empty: rate limits count the Worker, fine for a trial
IP=$(curl -fsS https://api.ipify.org)
HOST="${IP//./-}.sslip.io"

echo "== packages"
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -yq git rsync curl vnstat debian-keyring \
  debian-archive-keyring apt-transport-https
if ! command -v caddy >/dev/null; then
  curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -q && sudo apt-get install -yq caddy
fi
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"

echo "== firewall (Oracle's Ubuntu image rejects everything but SSH in iptables)"
for port in 80 443; do
  sudo iptables -C INPUT -p tcp --dport $port -j ACCEPT 2>/dev/null \
    || sudo iptables -I INPUT 5 -p tcp --dport $port -j ACCEPT
done
sudo netfilter-persistent save >/dev/null 2>&1 || true

echo "== code"
sudo mkdir -p $ROOT && sudo chown "$USER:$USER" $ROOT
mkdir -p $ROOT/index $ROOT/cache $ROOT/usage $ROOT/hf
[ -d $ROOT/app/src ] || git clone -q $REPO $ROOT/app
cp $ROOT/app/deploy/oracle/install_code.sh /tmp/install_code.sh  # the checkout may change it
bash /tmp/install_code.sh "${CODE_REF:-}"

echo "== index (from Hugging Face until the first push_index.sh)"
if [ ! -e $ROOT/current ]; then
  version=hf-$(date -u +%Y%m%dT%H%M%SZ)
  $ROOT/app/.venv/bin/python -c "
from huggingface_hub import snapshot_download
snapshot_download('$DATASET', repo_type='dataset', local_dir='$ROOT/index/$version')"
  rm -rf $ROOT/index/$version/.cache
  ln -sfn $ROOT/cache $ROOT/index/$version/cache
  ln -sfn $ROOT/index/$version $ROOT/current
fi

echo "== service"
umask 077
cat > $ROOT/env <<EOF
CZECH_DATA_AGENT_PROXY_SECRET=$PROXY_SECRET
EOF
umask 022
sed -e "s|__USER__|$USER|g" $ROOT/app/deploy/oracle/czech-open-data.service \
  | sudo tee /etc/systemd/system/czech-open-data.service >/dev/null
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
$HOST {
	reverse_proxy 127.0.0.1:8000
}
EOF
echo "== traffic cap: stop serving past ${CAP_GB:-7000} GB sent in a month"
sudo install -m 755 $ROOT/app/deploy/oracle/traffic_cap.sh /usr/local/bin/czech-open-data-traffic-cap
sudo tee /etc/systemd/system/czech-open-data-traffic-cap.service >/dev/null <<UNIT
[Unit]
Description=Stop serving when this month's outgoing traffic passes the cap
[Service]
Type=oneshot
Environment=CAP_GB=${CAP_GB:-7000}
ExecStart=/usr/local/bin/czech-open-data-traffic-cap
UNIT
sudo tee /etc/systemd/system/czech-open-data-traffic-cap.timer >/dev/null <<UNIT
[Unit]
Description=Check the outgoing traffic cap every 5 minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
UNIT
sudo systemctl enable --now vnstat

sudo systemctl daemon-reload
sudo systemctl enable --now czech-open-data czech-open-data-traffic-cap.timer
sudo systemctl restart czech-open-data caddy

echo "== waiting for the server (loads the model, ~30 s the first time)"
for _ in $(seq 60); do
  curl -fsS http://127.0.0.1:8000/ >/dev/null 2>&1 && break
  sleep 5
done
curl -fsS http://127.0.0.1:8000/ && echo
echo "Done. Origin for the Worker: https://$HOST"
echo "In the Oracle console, the subnet's security list must allow TCP 80 and 443 from 0.0.0.0/0."
