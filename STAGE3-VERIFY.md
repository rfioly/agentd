# agentd 阶段 3 验收

2026-12-04，Asia/Shanghai。环境为 WSL Ubuntu-24.04 的 `/home/rfioly/agentd`，使用 Compose 的 PostgreSQL 和 Redis。API 监听 `127.0.0.1:8000`，验收结束后 API 和正常 worker 继续运行。

## 迁移与服务

```text
$ ./.venv/bin/alembic upgrade head
INFO  [alembic.runtime.migration] Running upgrade 0001 -> 0002, Add the task heartbeat and its recovery index.

$ ./.venv/bin/alembic current
0002 (head)

$ ./.venv/bin/alembic check
No new upgrade operations detected.
```

`0002_heartbeat.py` 新增可空的 `TIMESTAMPTZ` 字段和 `ix_tasks_status_heartbeat (status, heartbeat_at)`。`/readyz` 返回 200，database 和 redis 均为 `ok: true`。

## 四步端到端验收

1. **启动 worker**

   ```text
   $ ./.venv/bin/arq agentd.worker.settings.WorkerSettings
   15:44:05: Starting worker for 2 functions: run_agent_task, cron:reconcile_tasks
   ```

2. **创建开发租户和 API key**

   ```text
   $ ./.venv/bin/python scripts/seed_dev.py
   tenant=61a2a2cf-afdd-426c-8e77-5bf1c00c5667  api_key=[redacted]
   ```

3. **提交任务**

   ```bash
   curl -i -X POST http://localhost:8000/v1/tasks \
     -H "Authorization: Bearer $KEY" \
     -H "Content-Type: application/json" \
     -d '{"input":"列出当前目录的文件"}'
   ```

   ```text
   POST /v1/tasks HTTP 202 {"id":"5dd88c3a-bec6-4607-88cc-c4ceeeb1df87","status":"pending","trace_id":"34b45f0840454ab79e2728a2466c6ab9"}
   ```

4. **读取任务详情并回放事件**

   ```text
   GET /v1/tasks/5dd88c3a-bec6-4607-88cc-c4ceeeb1df87 HTTP 200 status=succeeded
   tool_calls[0] shell ok duration_ms=11
   Redis task channel: pending -> running -> succeeded
   Redis seq 1..9 match PostgreSQL replay
   ```

   提交前订阅了真实 Redis 的 `task:*`，按任务 ID 选出对应频道。收到的 9 条消息逐条匹配 `GET /v1/tasks/{id}/events` 返回的 `seq`、`type` 和 `payload`。

## 崩溃恢复实测

任务 ID `4fb0ed92-7bd1-447a-bf5a-f98906272cd1`。专用验收 worker 在指定任务的第一次 LLM 调用内等待，真实 ARQ 和 PostgreSQL 认领路径继续运行。下表保留 PostgreSQL 原始 UTC 时间戳。

| PostgreSQL 观测 | 时间戳 |
| --- | --- |
| 首次认领 `started_at` | `2026-12-04T07:43:10.748770+00:00` |
| 第一次周期心跳 | `2026-12-04T07:43:20.758531+00:00` |
| 第二次周期心跳 | `2026-12-04T07:43:30.766389+00:00` |
| 恢复后认领 `started_at` | `2026-12-04T07:44:05.534361+00:00` |
| 成功 `finished_at` | `2026-12-04T07:44:05.590355+00:00` |

```text
Observed heartbeat interval: 10.008s
Sending SIGKILL (kill -9) to dedicated test worker PID 78499
Dedicated test worker exit: 137 (128 + SIGKILL)
Heartbeat unchanged for 32.419s while task remained running
Redis original ARQ lease arq:in-progress:4fb0ed92-7bd1-447a-bf5a-f98906272cd1:1 PTTL=255695ms
Starting normal worker: .venv/bin/arq agentd.worker.settings.WorkerSettings
15:44:05:   0.00s → 4fb0ed92-7bd1-447a-bf5a-f98906272cd1:1:recovery:4:run_agent_task('4fb0ed92-7bd1-447a-bf5a-f98906272cd1')
Redis original ARQ lease arq:in-progress:4fb0ed92-7bd1-447a-bf5a-f98906272cd1:1 PTTL=254147ms
Final status=succeeded attempts=1 output=当前任务工作目录为空。
Task detail tool_calls=1; HTTP and PostgreSQL agree
Incremental replay: after_seq=2 returned seq 3..12
```

PostgreSQL 和 HTTP 回放均确认全量 `seq` 为 1 到 12。状态事件如下。

| seq | status | reason | attempts |
| --- | --- | --- | --- |
| 1 | pending | | 1 |
| 2 | running | | 1 |
| 4 | pending | worker_recovery | 1 |
| 5 | running | | 1 |
| 12 | succeeded | | 1 |

恢复在同一 attempt 内从 Agent 循环起点重新执行，保留崩溃前的已提交事件。运行任务的旧 ARQ 租约仍有效时，worker 使用带恢复事件序号的投递 ID，认领时校验原任务 ID 和 attempt。若进程在 ARQ 取单后、数据库认领前退出，任务仍为 `pending`，由 ARQ 租约到期后重投。原始验收日志保存在 WSL `/tmp/agentd-stage3.aCKkPR/acceptance.log`。

## 自动化检查

### pytest

```text
$ ./.venv/bin/pytest -q
.....................................................................    [100%]
69 passed in 3.04s
```

并发序号、无锁唯一约束冲突、周期心跳及发布前可见性测试使用真实 PostgreSQL 的临时 schema。阶段 2 的 50 项测试断言均保留。

### Ruff

```text
$ ./.venv/bin/ruff check src tests scripts migrations
All checks passed!
```

### mypy

```text
$ ./.venv/bin/mypy
Success: no issues found in 31 source files
```

## 接口变更

- `task_state.append_event` 和 `task_state.change_status` 现在返回构造的 `Event`。API 和 worker 在提交后用它发布到 Redis，原参数继续适用。
- `worker.tasks.recover_stale_tasks` 现在返回已提交的 `list[Event]`。启动和定时扫描用它发布恢复状态事件，直接调用方可忽略返回值。
- Agent 循环的 `tool_result` 事件新增 `result` 和 `error`，`tool_error` 新增 `error`。worker 将完成事件关联到原 `tool_call` 的 `call_seq`，并在同一事务写入对应的 `tool_calls` 行。现有 emit 回调继续使用原调用签名。
- `GET /v1/tasks/{task_id}/events` 支持租户隔离的增量回放。空页保留传入的 `after_seq`。阶段 2 历史记录仍可从 `events` 回放，`tool_calls` 的结构化结果和耗时从阶段 3 的实际执行开始积累。
