#!/usr/bin/env bash
set -euo pipefail
cd /home/rfioly/agentd

pkill -f "uvicorn agentd.main:app" 2>/dev/null || true
pkill -f "arq agentd.worker.settings.WorkerSettings" 2>/dev/null || true
sleep 1.5

set -a
[ -f .env ] && . ./.env
set +a

mkdir -p /tmp/agentd-logs
nohup .venv/bin/uvicorn agentd.main:app --host 127.0.0.1 --port 8000 \
  > /tmp/agentd-logs/api.log 2>&1 &
echo "api pid $!"

nohup .venv/bin/arq agentd.worker.settings.WorkerSettings \
  > /tmp/agentd-logs/worker.log 2>&1 &
echo "worker pid $!"

for i in $(seq 1 30); do
  code=$(curl -s -m 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/healthz || true)
  if [ "$code" = "200" ]; then echo "api ready after ${i}00ms"; break; fi
  sleep 0.4
done

curl -s -m 3 http://127.0.0.1:8000/readyz; echo
tail -3 /tmp/agentd-logs/api.log
