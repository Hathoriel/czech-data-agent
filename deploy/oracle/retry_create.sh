#!/bin/bash
# Tries to create the Always Free VM until Oracle has Ampere capacity, then stops trying.
# Needs the OCI CLI (`uv tool install oci-cli`) and an API key in ~/.oci/config (Profile →
# User settings → API keys → Add API key). deploy/oracle/install_retry.sh runs it every
# 5 minutes with launchd; run it by hand to try once.
#
# Each run: makes sure the network exists (VCN, internet gateway, public subnet, ports 22/80/443
# open), then tries every availability domain at 2 OCPU / 12 GB, then 1 OCPU / 6 GB (both
# Always Free). On success it writes the address to oracle.env in STATE (outside ~/Documents,
# which launchd jobs may not touch; the CLI reads it there too), shows a notification
# and removes its own launchd job.
set -euo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export SUPPRESS_LABEL_WARNING=True
NAME=czech-open-data
PUBKEY="${PUBKEY:-$HOME/.ssh/id_ed25519.pub}"
LABEL=cz.czech-open-data.oracle-retry
STATE="$HOME/Library/Application Support/czech-open-data"
mkdir -p "$STATE"
ENV_FILE="$STATE/oracle.env"
log() { echo "$(date '+%F %T') $*"; }

done_job() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
}

T=$(awk -F= '/^tenancy/{gsub(/ /,"",$2); print $2; exit}' "$HOME/.oci/config")
[ -n "$T" ] || { log "no tenancy in ~/.oci/config"; exit 1; }

# Already there (an earlier run won, or it was created by hand)?
existing=$(oci compute instance list -c "$T" --display-name $NAME \
  --query 'data[?"lifecycle-state"!=`TERMINATED` && "lifecycle-state"!=`TERMINATING`] | [0].id' --raw-output 2>/dev/null || true)
if [ -n "$existing" ] && [ "$existing" != "null" ]; then
  ip=$(oci compute instance list-vnics --instance-id "$existing" --query 'data[0]."public-ip"' --raw-output)
  log "VM exists: $existing, public IP $ip"
  done_job
  exit 0
fi

# Network: created once, found by name afterwards.
vcn=$(oci network vcn list -c "$T" --display-name $NAME --query 'data[0].id' --raw-output 2>/dev/null || true)
if [ -z "$vcn" ] || [ "$vcn" = "null" ]; then
  log "creating the network"
  vcn=$(oci network vcn create -c "$T" --display-name $NAME --cidr-blocks '["10.0.0.0/16"]' \
    --dns-label czechopendata --wait-for-state AVAILABLE --query 'data.id' --raw-output)
  igw=$(oci network internet-gateway create -c "$T" --vcn-id "$vcn" --is-enabled true \
    --display-name $NAME --wait-for-state AVAILABLE --query 'data.id' --raw-output)
  rt=$(oci network vcn get --vcn-id "$vcn" --query 'data."default-route-table-id"' --raw-output)
  oci network route-table update --rt-id "$rt" --force --route-rules \
    "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$igw\"}]" >/dev/null
  sl=$(oci network vcn get --vcn-id "$vcn" --query 'data."default-security-list-id"' --raw-output)
  rule() { echo "{\"source\":\"0.0.0.0/0\",\"protocol\":\"6\",\"tcpOptions\":{\"destinationPortRange\":{\"min\":$1,\"max\":$1}}}"; }
  oci network security-list update --security-list-id "$sl" --force \
    --ingress-security-rules "[$(rule 22),$(rule 80),$(rule 443)]" \
    --egress-security-rules '[{"destination":"0.0.0.0/0","protocol":"all"}]' >/dev/null
  oci network subnet create -c "$T" --vcn-id "$vcn" --display-name $NAME --cidr-block 10.0.0.0/24 \
    --dns-label public --wait-for-state AVAILABLE >/dev/null
fi
subnet=$(oci network subnet list -c "$T" --vcn-id "$vcn" --query 'data[0].id' --raw-output)

image=$(oci compute image list -c "$T" --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
  --shape VM.Standard.A1.Flex --sort-by TIMECREATED --sort-order DESC \
  --query 'data[?!contains("display-name", `Minimal`)] | [0].id' --raw-output)
ads=$(oci iam availability-domain list -c "$T" --query 'data[].name' --raw-output | tr -d '[]", ' | grep .)

for size in '{"ocpus":2,"memoryInGBs":12}' '{"ocpus":1,"memoryInGBs":6}'; do
  for ad in $ads; do
    if out=$(oci compute instance launch --no-retry -c "$T" --availability-domain "$ad" --display-name $NAME \
        --shape VM.Standard.A1.Flex --shape-config "$size" --image-id "$image" --subnet-id "$subnet" \
        --assign-public-ip true --boot-volume-size-in-gbs 100 --ssh-authorized-keys-file "$PUBKEY" \
        --wait-for-state RUNNING --max-wait-seconds 900 --query 'data.id' --raw-output 2>&1); then
      id=$(echo "$out" | grep -o 'ocid1.instance[^" ]*' | tail -1)
      ip=$(oci compute instance list-vnics --instance-id "$id" --query 'data[0]."public-ip"' --raw-output)
      log "CREATED $size in $ad: $id, public IP $ip"
      touch "$ENV_FILE" && chmod 600 "$ENV_FILE"
      grep -v -e '^ORACLE_IP=' -e '^CZECH_DATA_AGENT_ORACLE_HOST=' "$ENV_FILE" > "$ENV_FILE.tmp" || true
      printf "ORACLE_IP='%s'\nCZECH_DATA_AGENT_ORACLE_HOST='ubuntu@%s'\n" "$ip" "$ip" >> "$ENV_FILE.tmp"
      mv "$ENV_FILE.tmp" "$ENV_FILE"
      osascript -e "display notification \"VM created: $ip\" with title \"Oracle Cloud\" sound name \"Glass\"" || true
      done_job
      exit 0
    fi
    reason=$(echo "$out" | grep -o '"message": "[^"]*' | head -1 | cut -c13-)
    log "no luck: $size in ${ad##*:}: ${reason:-$(echo "$out" | tail -1)}"
    sleep 15  # faster tries get "Too many requests for the tenant"
  done
done
exit 0
