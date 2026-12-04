# agentd 阶段 2 验收

2026-12-04，Asia/Shanghai。环境为 WSL Ubuntu-24.04 的 `/home/rfioly/agentd`，使用 Compose 中的 PostgreSQL 和 Redis。

## 迁移与服务

```text
$ .venv/bin/alembic upgrade head
Running upgrade  -> 0001, Create the six agent service tables.
$ .venv/bin/alembic current
0001 (head)
$ .venv/bin/alembic check
No new upgrade operations detected.
```

现有 8000 端口的 Uvicorn 已重启并载入阶段 2 代码。`/readyz` 返回 200，database 和 redis 均为 `ok: true`。

## 四步端到端验收

1. **启动 worker**

   ```text
   $ .venv/bin/arq agentd.worker.settings.WorkerSettings
   13:37:45: Starting worker for 2 functions: run_agent_task, cron:reconcile_tasks
   ```

2. **创建开发租户和 API key**

   ```text
   $ .venv/bin/python scripts/seed_dev.py
   tenant=ee39a42a-c862-4245-a6e2-ba05e4e2cf5c  api_key=[redacted]
   ```

3. **提交任务**

   ```bash
   curl -i -X POST http://localhost:8000/v1/tasks \
     -H "Authorization: Bearer $KEY" \
     -H "Content-Type: application/json" \
     -d '{"input":"列出当前目录的文件"}'
   ```

   ```text
   HTTP 202
   {"id":"30442e47-16cd-405a-a5cf-958711501d07","status":"pending","trace_id":"72260985e7b04751bee43bd5343cd7f5"}
   ```

4. **轮询任务详情**

   ```bash
   curl http://localhost:8000/v1/tasks/30442e47-16cd-405a-a5cf-958711501d07 \
     -H "Authorization: Bearer $KEY"
   ```

   ```text
   GET 30442e47-16cd-405a-a5cf-958711501d07 HTTP 200 status=pending
   GET 30442e47-16cd-405a-a5cf-958711501d07 HTTP 200 status=running
   GET 30442e47-16cd-405a-a5cf-958711501d07 HTTP 200 status=succeeded
   ```

   最终详情中的 `output` 为「当前任务工作目录为空。」，`attempts` 为 1，`tool_calls` 为空数组。PostgreSQL 中该任务的事件如下。

   | seq | type | status |
   | --- | --- | --- |
   | 1 | status_changed | pending |
   | 2 | status_changed | running |
   | 3 | turn_start | |
   | 4 | tool_call | |
   | 5 | tool_result | |
   | 6 | turn_end | |
   | 7 | turn_start | |
   | 8 | turn_end | |
   | 9 | status_changed | succeeded |

默认 worker 使用本地脚本化 LLM，在任务专属临时目录调用既有 Agent 循环和固定的目录列举命令。它仅支持本次验收的列目录指令。实际工具调用写入 `events`，任务详情按顺序读取已有的 `tool_calls` 行。

## 补充的真实服务检查

```text
GET without bearer HTTP 401
Retry HTTP 200: pending, attempts=2, id and trace_id preserved
Orphan b22788bd-5827-4afa-aea9-2febd165fb66 recovered and succeeded with attempts=1
pending -> running -> succeeded|t
Live status filter and next_cursor returned distinct succeeded tasks
Cancel HTTP 200: f8e27fa3-c848-4bf6-88d9-049975f6ff8c cancelled
```

恢复用例在 PostgreSQL 中插入了一条已运行 11 分钟的孤立任务。周期扫描重置并重新入队，查询结果中的 `t` 表示状态事件带有 `worker_recovery` 原因。启动时和每 15 秒的周期扫描共用恢复逻辑。

## 自动化检查

```text
$ .venv/bin/pytest -q
50 passed in 1.28s
$ .venv/bin/ruff check src tests scripts migrations
All checks passed!
$ .venv/bin/mypy
Success: no issues found in 30 source files
```

`tests/test_api_tasks.py` 覆盖鉴权、创建、筛选、详情、取消、重试、隔租户访问和同一时间戳的游标分页。`tests/test_worker_tasks.py` 覆盖 Agent 事件、运行中取消、重复作业投递和超时运行任务的周期恢复。
