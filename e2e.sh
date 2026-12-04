#!/usr/bin/env bash
set -euo pipefail
cd /home/rfioly/agentd
set -a
[ -f .env ] && . ./.env
set +a

out=$(.venv/bin/python scripts/seed_dev.py)
echo "$out"
key=$(echo "$out" | sed -n 's/.*api_key=//p')
echo "$key" > /tmp/demo_key.txt

echo "=== submit ==="
resp=$(curl -s -m 10 -X POST http://127.0.0.1:8000/v1/tasks \
  -H "Authorization: Bearer $key" \
  -H 'Content-Type: application/json' \
  -d '{"input":"列出 /work 目录下的文件，然后告诉我总共几个"}')
echo "$resp"
tid=$(echo "$resp" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
echo "task=$tid"

echo "=== stream (8s) ==="
timeout 8 curl -sN -m 9 \
  -H "Authorization: Bearer $key" \
  -H 'Accept: text/event-stream' \
  "http://127.0.0.1:8000/v1/tasks/$tid/stream" | head -60 || true

echo
echo "=== final detail ==="
curl -s -m 5 -H "Authorization: Bearer $key" "http://127.0.0.1:8000/v1/tasks/$tid" | head -c 1200
echo
