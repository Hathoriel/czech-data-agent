#!/bin/bash
# Trial run on an Oracle Cloud VM: copies this checkout there, installs the server (setup.sh)
# and times real MCP calls against it. Touches nothing that is live (Worker, Modal).
#
# Usage: deploy/oracle/poc.sh ubuntu@IP
set -euo pipefail
host=$1
cd "$(dirname "$0")/../.."
ROOT=/srv/czech-open-data
log=$(mktemp)

echo "== copying the code to $host"
ssh "$host" "sudo mkdir -p $ROOT/app && sudo chown -R \$USER:\$USER $ROOT"
rsync -az --delete --exclude /data/ --exclude .venv --exclude .wrangler --exclude node_modules \
  --exclude __pycache__ --exclude .pytest_cache --exclude .ruff_cache ./ "$host:$ROOT/app/"

echo "== setting up (first run: ~10 min, mostly torch, the model and the index)"
ssh "$host" "PROXY_SECRET=${PROXY_SECRET:-} bash -s" < deploy/oracle/setup.sh | tee "$log"
url=$(grep -o 'https://[0-9-]*\.sslip\.io' "$log" | tail -1)/mcp

call() {
  curl -sS -o /dev/null -w "  %{http_code} in %{time_total}s  $1\n" "$url" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d "$2"
}
echo "== timing calls to $url"
call initialize '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"poc","version":"0"}}}'
for q in "nehody chodců v Brně" "počet obyvatel obcí" "nezaměstnanost podle krajů"; do
  call "search_datasets: $q" "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":{\"name\":\"search_datasets\",\"arguments\":{\"query\":\"$q\",\"limit\":5}}}"
done
echo "One answer in full:"
curl -sS "$url" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_datasets","arguments":{"query":"dopravní nehody podle krajů","limit":3}}}' \
  | head -c 1500; echo
ssh "$host" "free -h; df -h $ROOT | tail -1"
echo "Add $url as a custom connector in Claude to try it for real."
