#!/bin/sh
set -eu
stamp=/home/node/.n8n/flyaway-import
mkdir -p /home/node/.n8n
revision=$(sha256sum /graphs/*.json /demo/mailpit.json | sha256sum)
if [ ! -f "$stamp" ] || [ "$(cat "$stamp")" != "$revision" ]; then
    # Only `n8n start` seeds rotation keys on a brand new SQLite volume.
    # Bootstrap the passwordless Mailpit entry using the instance key.
    N8N_ENV_FEAT_ENCRYPTION_KEY_ROTATION=false n8n import:credentials --input=/demo/mailpit.json
    n8n import:workflow --separate --input=/graphs/
    for id in FlyAwayErrors FlyAwayNotify FlyAwayDaily2027; do
        n8n publish:workflow --id="$id"
    done
    echo "$revision" > "$stamp"
fi
exec n8n start
