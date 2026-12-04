#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

for command in python uvicorn arq; do
    if [[ ! -x ".venv/bin/$command" ]]; then
        printf 'Missing .venv/bin/%s. Set up the project virtual environment first.\n' "$command" >&2
        exit 1
    fi
done

# Read .env through Settings. Check listeners without sourcing it as shell code.
endpoint=$(.venv/bin/python - <<'PY'
import socket

from agentd.config import get_settings

settings = get_settings()
endpoints = [(settings.api_host, settings.api_port)]
if settings.worker_metrics_port:
    endpoints.append((settings.worker_metrics_host, settings.worker_metrics_port))
for host, port in endpoints:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((host, port))
    except OSError as exc:
        raise SystemExit(f"Cannot bind {host}:{port}: {exc}") from None
print(settings.api_host)
print(settings.api_port)
PY
)
readarray -t api <<< "$endpoint"

api_pid=''
worker_pid=''
stop_children() {
    local pid
    while IFS= read -r pid; do
        if [[ "$pid" == "$api_pid" || "$pid" == "$worker_pid" ]]; then
            kill -TERM -- "$pid" 2>/dev/null || true
        fi
    done < <(jobs -pr)
    wait || true
}
trap stop_children EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

.venv/bin/uvicorn agentd.main:app --host "${api[0]}" --port "${api[1]}" &
api_pid=$!
.venv/bin/arq agentd.worker.settings.WorkerSettings &
worker_pid=$!
printf 'API PID %s, worker PID %s. Press Ctrl+C to stop both.\n' "$api_pid" "$worker_pid"
wait -n "$api_pid" "$worker_pid"
