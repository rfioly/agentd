# 架构

一个把「大模型决定调什么工具」落到「工具真的被执行、且不会把机器搞坏」的执行运行时。
请求进来是 HTTP，出去是容器里的一个进程，中间靠自己写的队列、恢复、配额和观测把这段路管住。

## 组件

![架构总览](docs/images/architecture.png)

```
                        ┌──────────────────────────────────────────┐
                        │  web/  Vue 3 + TS 控制台                  │
                        │  列表 / 详情 / 事件流 / 取消 / 重试        │
                        └───────────┬──────────────┬───────────────┘
                        REST        │              │  SSE (text/event-stream)
                                    ▼              ▼
┌───────────────────────────────────────────────────────────────────────┐
│  api  (uvicorn, 单进程多协程)                                          │
│  ┌─────────────┬──────────────┬──────────────┬──────────────────┐    │
│  │ ops         │ tasks        │ stream       │ limits           │    │
│  │ /healthz    │ POST /v1/... │ GET .../stream│ 限流 日额度      │    │
│  │ /readyz     │ GET/POST/... │              │                  │    │
│  └─────────────┴──────────────┴──────────────┴──────────────────┘    │
│  trace_middleware → structlog contextvars → X-Trace-Id               │
└──────┬──────────────────────────┬──────────────────────┬─────────────┘
       │ asyncpg                  │ redis                │ prometheus
       ▼                          ▼                      ▼
┌──────────────┐        ┌──────────────────┐      ┌────────────┐
│ PostgreSQL   │        │ Redis            │      │Prometheus  │
│ tenants      │        │ arq:queue (zset) │      │ + Grafana  │
│ tasks        │        │ arq:in-progress  │      └────────────┘
│ events       │        │ rl:<tenant>:<s>  │
│ tool_calls   │        │ task:<id> (pubsub)│
│ task_slots   │        └────────┬─────────┘
└──────────────┘                 │ BRPOP
                                 ▼
┌───────────────────────────────────────────────────────────────────────┐
│  worker  (arq, max_jobs 可配)                                          │
│                                                                       │
│  run_agent_task(task_id, attempts)                                    │
│    │                                                                  │
│    ├─ _claim()  ── FOR UPDATE 租户行 ── try_acquire_slot()             │
│    │      └─ SKIP / DEFER / RUN                                       │
│    ├─ _heartbeat 协程  ── 每 10s 刷新 task.heartbeat_at + slot          │
│    ├─ run_agent() 循环                                                │
│    │      ├─ LLM.chat()  ─────────────► 决定调什么工具                 │
│    │      ├─ registry.get(name)                                        │
│    │      └─ tool.run()  ──► DockerSandbox ──► 容器                    │
│    └─ change_status() + append_event() + publish_event()               │
└───────────────────────────────────────────────────────────────────────┘
                                 │ docker SDK
                                 ▼
                    ┌────────────────────────────┐
                    │ agentd-sandbox:latest      │
                    │ read_only / no network     │
                    │ mem 256m / cpu .5 / pids 64│
                    │ /work → ext4 project quota │
                    └────────────────────────────┘
```

## 一次提交的生命周期

1. `POST /v1/tasks`。`get_tenant` 用 `sha256(salt + key)` 查 `api_keys`，拿不到就 401。
2. `enforce_rate_limit` 在 Redis 做固定窗口计数（`rl:<tenant>:<epoch秒>`，TTL 2s），超了 429 + `Retry-After: 1`。Redis 不可用时 fail-open 并记 warning —— 限流失效好过整个 API 不可用。
3. `enforce_daily_quota` 带 `SELECT ... FOR UPDATE` 锁租户行，再 `COUNT` 当天任务数。锁必须在这里拿，否则同一租户并发提交可以一起通过检查再一起插入。
4. 插 `tasks` 行（`status=pending`），`202` 返回 `id` + `trace_id`。
5. `enqueue_job`，`_job_id = f"{task_id}:{attempts}"`。ARQ 对同 `_job_id` 第二次入队返回 `None`，所以重投递不会堆积重复作业。
6. worker `BRPOP` 到作业 → `_claim()`：锁租户行 → `count_live_slots() < quota_concurrent` → 插入/刷新 `task_slots`（主键 `task_id` 单列）→ `status=running`。
7. 心跳协程每 10 秒同时刷 `tasks.heartbeat_at` 和 `task_slots.heartbeat_at`。**两个都要刷**，只刷一个的话长任务跑到 30 秒后名额被当成过期回收。
8. `run_agent()` 循环里每个工具调用走 `DockerSandbox.run()`：创建容器 → 启动 → `wait(timeout)` → 取日志 + `State.OOMKilled` → kill → remove。
9. 每次状态变化都写 `events` 行并 `PUBLISH` 到 `task:<id>`。SSE 端同时订阅 Redis 和轮询 DB —— Redis 丢消息时靠 DB 兜底，DB 慢时靠 Redis 抢先。
10. 终态：`change_status` 设 `finished_at`，`release_slot` 释放名额，SSE 发 `stream_end`。

## 三条恢复路径

| 症状 | 谁来发现 | 怎么修 |
|---|---|---|
| worker 被 `kill -9`，任务停在 running | `recover_stale_tasks`（cron 每 15 秒）扫 `coalesce(heartbeat_at, started_at) < now - 30s` | 状态改回 `pending` 并重新入队；`task_slots` 同理出局，名额自动回收 |
| 作业还在 ARQ 租约里但 worker 已死 | `enqueue_pending_tasks` 用 `Job(id).status() == in_progress` 判断 | 投递 `{id}:recovery:{seq}` 绕开租约，`attempt_id` 提取时剥掉后缀 |
| 容器没被 remove（进程在 kill 与 remove 之间死掉） | `cleanup_orphans()`（worker 启动 + 每 15 秒 cron）扫 `agentd.managed=true` 且创建超过 300 秒的容器 | 强制 remove |

## 四层资源限制

| 层 | 手段 | 挡什么 | 实测 |
|---|---|---|---|
| 内存 | `mem_limit` + `memswap_limit` 同值 | 分配 1GB 触发 OOM kill | 128m 上限下 0.33s 被杀，`OOMKilled=true` |
| CPU | `nano_cpus=500_000_000` | 死循环吃满核 | 2 秒墙钟得 `cpu_seconds 1.01` |
| 进程 | `pids_limit` | fork 炸弹 | 32 上限下 `fork: retry: Resource temporarily unavailable` |
| 磁盘 | ext4 project quota 挂 `/work` + `ulimit fsize` 兜单文件 | 写满宿主 | 32MB 配额下 `dd` 停在 31MiB，`repquota` 显示 `31748/32768` |

外加 `read_only=True` 根文件系统、`security_opt=["no-new-privileges"]`、`network_disabled=True`（`http_get` 例外）。

## 为什么是这些选型

| 决定 | 备选 | 为什么选这个 |
|---|---|---|
| SSE 不用 WebSocket | WS | 事件流是单向的；`EventSource` 重连自动带 `Last-Event-ID`，断点续传不用写状态机；复用 HTTP 反代与鉴权 |
| 名额存 DB 不用 Redis 计数 | Redis `INCR`/`DECR` | 进程被 `kill -9` 时 `DECR` 不会执行，名额永久泄漏；重投递还会双占。DB 行 + 心跳过期，崩溃自动出局 |
| 并发在 worker 判定不在 API | API 判定 | 提交那一刻数出来的是「排队数」，不是「正在跑数」，两者不是一回事 |
| 磁盘用 ext4 project quota | tmpfs / `ulimit fsize` / `--storage-opt` | tmpfs 吃内存且宿主看不到产物；fsize 只限单文件不限总量；`--storage-opt` 只对容器可写层生效，不改挂载点 |
| 队列用 arq 不用 Celery | Celery | Celery 的 worker 是同步模型，与 asyncio 桥接后极易写出阻塞事件循环的代码 |
| 指标两个独立 Registry | 一个 Registry | API 与 worker 是两个进程，混用会产生大量恒 0 序列，比缺指标更糟 |

## 目录

```
src/agentd/
├── agent/        loop.py 循环  llm.py 协议  registry.py 工具表  context.py 截断
├── api/          ops.py 健康  tasks.py 任务  stream.py SSE  limits.py 配额
├── core/         logging.py  trace.py  metrics.py  constants.py  slow_query.py
├── sandbox/      docker_sandbox.py  quota.py  watchdog.py  limits.py
├── tools/        base.py  builtin.py  fs_read/write  shell  python_exec  http_get  sandboxed.py
├── worker/       settings.py  tasks.py  tool_calls.py  local_llm.py  workspaces.py
├── models.py     六张表
├── slot.py       并发名额
├── task_state.py 状态机与事件
└── queue.py      job id、序列化、发布
web/src/          api/ stores/ views/ components/
```
