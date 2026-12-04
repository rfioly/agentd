#!/usr/bin/env bash
set -euo pipefail
cd /home/rfioly/agentd/web
pkill -f "vite" 2>/dev/null || true
sleep 1
mkdir -p /tmp/agentd-logs
setsid nohup /usr/local/bin/npx vite --host 127.0.0.1 --port 5173 --strictPort \
  > /tmp/agentd-logs/vite.log 2>&1 < /dev/null &
disown || true
for i in $(seq 1 40); do
  code=$(curl -s -m 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:5173/ || true)
  if [ "$code" = "200" ]; then echo "vite ready after $((i*250))ms"; break; fi
  sleep 0.25
done
ss -ltn | grep 5173 || echo "no listener"
