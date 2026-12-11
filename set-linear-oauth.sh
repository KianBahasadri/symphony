#!/usr/bin/env bash
set -euo pipefail

CLIENT_ID="${1:-}"
CLIENT_SECRET="${2:-}"

if [[ -z "$CLIENT_ID" ]]; then
  read -r -p "Linear OAuth Client ID: " CLIENT_ID
fi
if [[ -z "$CLIENT_SECRET" ]]; then
  read -r -s -p "Linear OAuth Client Secret: " CLIENT_SECRET
  echo
fi

if [[ -z "$CLIENT_ID" || -z "$CLIENT_SECRET" ]]; then
  echo "Usage: $0 [CLIENT_ID] [CLIENT_SECRET]" >&2
  exit 1
fi

echo "Verifying Linear OAuth client credentials..."
HTTP_CODE="$(curl -sS --max-time 15 -o /tmp/linear-oauth-check.$$ -w '%{http_code}' \
  -X POST https://api.linear.app/oauth/token \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data-urlencode "grant_type=client_credentials" \
  --data-urlencode "client_id=$CLIENT_ID" \
  --data-urlencode "client_secret=$CLIENT_SECRET" \
  --data-urlencode "scope=read write")"
trap 'rm -f /tmp/linear-oauth-check.$$' EXIT

if [[ "$HTTP_CODE" != "200" ]]; then
  echo "Linear rejected credentials (HTTP $HTTP_CODE):" >&2
  cat /tmp/linear-oauth-check.$$ >&2
  echo >&2
  exit 1
fi

PATCH_JSON="$(CLIENT_ID="$CLIENT_ID" CLIENT_SECRET="$CLIENT_SECRET" python3 -c '
import json, os
print(json.dumps({
    "stringData": {
        "LINEAR_OAUTH_CLIENT_ID": os.environ["CLIENT_ID"],
        "LINEAR_OAUTH_CLIENT_SECRET": os.environ["CLIENT_SECRET"],
    }
}))
')"

kubectl -n symphony patch secret symphony-api --type=merge -p "$PATCH_JSON"
echo "Saved LINEAR_OAUTH_CLIENT_ID and LINEAR_OAUTH_CLIENT_SECRET to secret/symphony-api."
