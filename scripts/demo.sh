#!/usr/bin/env bash
# 演示脚本：一条命令跑完整流程，输出同时写屏。
# 用法：bash scripts/demo.sh [API_KEY]
set -uo pipefail
cd "$(dirname "$0")/.."

KEY="${1:-$(cat /tmp/demo_key.txt 2>/dev/null || true)}"
BASE="http://127.0.0.1:8000"

if [ -z "$KEY" ]; then
  echo "缺少 API key。传入第一个参数，或放到 /tmp/demo_key.txt。"
  exit 1
fi

bold() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

bold "0. 服务健康"
curl -s -m 3 "$BASE/healthz"; echo
curl -s -m 3 "$BASE/readyz"; echo

bold "1. 提交一个任务"
resp=$(curl -s -m 5 -X POST "$BASE/v1/tasks" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"input":"列出当前目录的文件"}')
echo "$resp"
tid=$(printf '%s' "$resp" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
trace=$(printf '%s' "$resp" | sed -n 's/.*"trace_id":"\([^"]*\)".*/\1/p')
echo "task_id=$tid"
echo "trace_id=$trace"

bold "2. 跟踪 SSE 事件流（12 秒后自动断开）"
timeout 12 curl -sN "$BASE/v1/tasks/$tid/stream" \
  -H "Authorization: Bearer $KEY" || true

bold "3. 最终状态"
curl -s -m 5 "$BASE/v1/tasks/$tid" -H "Authorization: Bearer $KEY" \
  | python3 -m json.tool 2>/dev/null || curl -s "$BASE/v1/tasks/$tid" -H "Authorization: Bearer $KEY"

bold "4. 用 trace_id 找到容器"
docker ps -a --filter "label=agentd.trace_id=$trace" \
  --format 'table {{.ID}}\t{{.Status}}\t{{.Label "agentd.task_id"}}' || true
echo "（容器已在任务结束后销毁，这里通常为空——下面看历史日志）"

bold "5. 沙箱限制：往里写 500MB 会被配额挡住"
echo "配额目录：$(ls -d /var/lib/agentd/workspaces 2>/dev/null || echo '未配置')"
sudo repquota -P /var/lib/agentd/workspaces 2>/dev/null | head -5 || echo "（跳过，需要 root）"

bold "6. 指标"
curl -s -m 5 "$BASE/metrics" | grep -E '^agent_(tasks_total|quota_rejections_total)' | head -10
echo "--- worker ---"
curl -s -m 5 http://127.0.0.1:9102/metrics | grep -E '^agent_(worker_active_tasks|sandbox_starts_total)' | head -10

bold "7. 取消一个正在跑的任务"
resp2=$(curl -s -m 5 -X POST "$BASE/v1/tasks" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"input":"列出当前目录的文件"}')
tid2=$(printf '%s' "$resp2" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
curl -s -m 5 -X POST "$BASE/v1/tasks/$tid2/cancel" -H "Authorization: Bearer $KEY"; echo
echo "（任务可能已经跑完，取消会返回 409 —— 这是正确的）"

bold "完成"
echo "控制台: http://127.0.0.1:5173"
echo "Grafana: http://127.0.0.1:3000"
