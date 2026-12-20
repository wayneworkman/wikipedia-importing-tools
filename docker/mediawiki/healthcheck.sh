#!/usr/bin/env bash
set -euo pipefail

if [[ -L /run/wiki-active-tls-cert || -f /run/wiki-active-tls-cert ]]; then
    exec curl -sf --cacert /run/wiki-active-tls-cert \
        --resolve "localhost:8080:127.0.0.1" \
        "https://localhost:8080/w/api.php?action=query&meta=siteinfo&format=json" >/dev/null
else
    exec curl -sf \
        "http://127.0.0.1:8080/w/api.php?action=query&meta=siteinfo&format=json" >/dev/null
fi
