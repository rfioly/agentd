#!/usr/bin/env bash
# Run the local Agentd demo. Accept a key via AGENTD_API_KEY or a terminal prompt.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
base=${AGENTD_BASE_URL:-http://127.0.0.1:8000}
key=${1:-${AGENTD_API_KEY:-}}
if [[ -z "$key" && -t 0 ]]; then
    read -rsp '开发租户 API key: ' key
    printf '\n'
fi
if [[ -z "$key" ]]; then
    printf '请设置 AGENTD_API_KEY，或从终端运行脚本。\n' >&2
    exit 1
fi

request() {
    printf 'Authorization: Bearer %s\n' "$key" | curl -sS -H @- "$@"
}
submit() {
    request --fail --max-time 5 -H 'Content-Type: application/json' \
        -d '{"input":"列出当前目录的文件"}' "$base/v1/tasks"
}
field() {
    .venv/bin/python -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}
section() { printf '\n== %s ==\n' "$1"; }

section '服务健康'
curl -fsS --max-time 5 "$base/readyz"; printf '\n'

section '提交任务并回放'
since=$(date +%s)
response=$(submit)
printf '%s\n' "$response"
task=$(field id <<< "$response")
trace=$(field trace_id <<< "$response")
event_stream=$(request --fail --max-time 30 "$base/v1/tasks/$task/stream")
printf '%s\n' "$event_stream"
grep -q '^event: stream_end' <<< "$event_stream"

section '任务详情与工作区配额'
detail=$(request --fail --max-time 5 "$base/v1/tasks/$task")
printf '%s\n' "$detail" | .venv/bin/python -m json.tool
[[ "$(field status <<< "$detail")" == succeeded ]]

section '按 trace ID 查看容器事件'
docker events --since "$since" --until "$(date +%s.%N)" --filter type=container \
    --filter "label=agentd.trace_id=$trace" --format '{{.Action}} {{.Actor.ID}}'

section 'API 和 worker 指标'
curl -fsS --max-time 5 "$base/metrics" \
    | awk '/^agent_(worker_active_tasks|quota_rejections_total|queue_depth)/'
worker_metrics_url=${AGENTD_WORKER_METRICS_URL:-http://127.0.0.1:9102/metrics}
if worker_metrics=$(curl -fsS --max-time 5 "$worker_metrics_url"); then
    awk '/^agent_(tasks_total|sandbox_starts_total)/' <<< "$worker_metrics"
fi

section '取消与重试'
next=$(submit | field id)
cancelled=$(request --max-time 5 --write-out '\n%{http_code}' -X POST "$base/v1/tasks/$next/cancel")
code=${cancelled##*$'\n'}
printf '取消 HTTP %s\n' "$code"
case "$code" in
    200)
        for _ in {1..40}; do
            status=$(request --fail --max-time 5 "$base/v1/tasks/$next" | field status)
            case "$status" in
                cancelled)
                    request --fail --max-time 5 -X POST "$base/v1/tasks/$next/retry"
                    printf '\n'
                    exit 0
                    ;;
                succeeded|failed|timeout) break ;;
            esac
            sleep 0.25
        done
        printf '任务最后观测到的状态为 %s。\n' "$status"
        ;;
    409) printf '任务已结束，取消未执行。\n' ;;
    *) printf '%s\n' "$cancelled" >&2; exit 1 ;;
esac
