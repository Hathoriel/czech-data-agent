#!/bin/bash
# Uploads a locally built index to the Oracle VM: `czech-data-agent refresh --push` runs it when
# CZECH_DATA_AGENT_ORACLE_HOST (e.g. ubuntu@1.2.3.4) is set.
#
# Usage: deploy/oracle/push_index.sh USER@HOST DATA_DIR
#
# The files go into a new version folder (unchanged files hard-linked from the current one, so
# only what changed travels), then `current` is pointed at it and the server restarted. During
# the restart (~30 s) the Worker sends calls to Modal.
set -euo pipefail
host=$1
data=${2%/}
ROOT=/srv/czech-open-data
VERSIONS_KEPT=2
[ -f "$data/snapshot-info.json" ] && [ -d "$data/chroma" ] || { echo "$data holds no built index" >&2; exit 1; }
name=$(date -u +%Y%m%dT%H%M%SZ)

rsync -a --delete --link-dest=$ROOT/current/ \
  --exclude nkod.trig --exclude cache --exclude usage --exclude pushed.txt \
  --exclude '*.part' --exclude '*.tmp' --exclude '*.log' --exclude .DS_Store \
  --exclude warm.tmp \
  "$data/" "$host:$ROOT/index/$name/"

ssh "$host" bash -s <<EOF
set -euo pipefail
ln -sfn $ROOT/cache $ROOT/index/$name/cache
ln -sfn $ROOT/index/$name $ROOT/current.tmp && mv -T $ROOT/current.tmp $ROOT/current
sudo systemctl restart czech-open-data
ls -1dt $ROOT/index/*/ | tail -n +\$(($VERSIONS_KEPT + 1)) | xargs -r rm -rf
echo "Oracle: serving $name (\$(du -sh $ROOT/index/$name | cut -f1))"
EOF
