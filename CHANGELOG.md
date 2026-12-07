# 变更记录

版本号跟着里程碑走，每个 tag 对应一次验收记录（见 [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)）。
本文件只记「改了什么、为什么」，具体验收数字在验收记录里。

## [1.0.1] - 2026-12-07 · 真实云端模型端到端验收

### 验收补充
- 在完整 PostgreSQL 16 + Redis 7 + Docker 沙箱环境下，通过 `LLM_PROVIDER=openai` 实连阿里云百炼 `qwen-plus`（`https://dashscope.aliyuncs.com/compatible-mode/v1`）跑通两条真实多步工具任务（`fs_write` + `python_exec` 6.64s / 2,039 tokens；`shell` + `fs_read` 2.49s / 1,508 tokens）。
- 验证 Prometheus `agent_llm_tokens_total` / `agent_llm_calls_total` 指标与 `scripts/export_trace2eval.py` 导出 JSONL 中的 token 统计逐整数对齐，补记入 `docs/ACCEPTANCE.md`。

## [1.0.0] - 2026-12-07 · 真实 LLM、SSRF 防护与 trace2eval 导出

### 新增
- `src/agentd/agent/openai_llm.py` 与 `src/agentd/worker/llm_factory.py`：OpenAI 兼容 Chat Completions 异步客户端，支持 `LLM_PROVIDER=local|openai` 切换、429/5xx 指数退避重试（尊重 `Retry-After`）、畸形工具参数 JSON 回灌自修、token 用量事件落库与 `agent_llm_tokens_total` 指标、以及 `LLM_MAX_TASK_TOKENS` 单任务预算上限。
- `src/agentd/export_trace2eval.py` 与 `scripts/export_trace2eval.py`：把终态任务与事件流确定性导出为 `trace2eval` 标准 JSONL，打通“线上执行 → 失败轨迹导出 → 回归评测集”闭环。
- `docs/ADR.md` 新增 ADR-009 与 ADR-010。

### 修复
- `src/agentd/tools/http_get.py`：修复宿主机 worker 侧 SSRF 与大响应 OOM 漏洞——新增异步 DNS + `ipaddress` 全网段公网校验（拦截 `127.0.0.2`、RFC1918 私网、CGNAT `100.64.0.0/10`、链路本地及 IPv4 映射 IPv6）、关闭自动跳转改为最多 3 跳逐跳复检、改用 `client.stream` 在 128 KiB 字节上限处立即断流。

## [0.9.1] - 2026-12-05 · 发布复核修复

- SSE 在开始流式响应前释放鉴权查询的数据库连接，终态前补齐事件，Redis 订阅失效时回退到数据库轮询。
- 控制台切换租户时清理旧状态、请求和订阅。异常断流从最后的序号恢复，取消和重试保留详情结构。
- 开发数据库和 Redis 默认监听回环地址，开发脚本只管理本次启动的进程，CI 在测试前构建沙箱镜像。
- Python 包与 API 使用同一个版本来源。更新快速启动、压测计量口径和历史验收的适用范围。
- 端到端压测命令以非零退出码报告未接收任务、失败和超时，并按每个请求的实际发出时刻计时。

## [0.8.0] - 2026-12-04 · 压测、文档、演示

### 新增
- `scripts/loadtest.py`：准入层（`--mode submit`）与端到端（`--mode e2e`）两种压测模式。
  分两个模式的理由：混在一起会把 Docker 启动成本算到本服务头上。
- `scripts/demo.sh`：七段演练脚本。
- `ARCHITECTURE.md`、`docs/ADR.md`（8 条决策，每条写代价）、`docs/LOADTEST.md`。
- `docs/results/`：九份压测原始 JSON，报告里每个数字都能追到源文件。

### 修复
- **`WorkerSettings` 没有设置 `max_jobs`，端到端吞吐被 ARQ 默认值 10 卡住。**
  现象是「提交很快、完成很慢」，极易误判成数据库慢。现由 `WORKER_MAX_JOBS`
  控制，默认 10，实测 8 → 6.52/s、16 → 7.67/s、32 → 8.37/s。
- 压测报告三处读错：p50 被当成服务时间（实为含排队）、基准值手写、
  「服务 120ms 其中 65% 是 Docker」的余量算法错误。已在报告里逐条纠正并标注。

## [0.7.0] - 2026-12-04 · Vue 3 控制台与 SSE 事件流

### 新增
- `GET /v1/tasks/{task_id}/stream`：SSE 事件流，支持 `Last-Event-ID` 断点续传。
- `web/`：Vue 3.5 + TypeScript 5.7（`strict` + `noUncheckedIndexedAccess`）控制台，
  任务列表、详情、取消、重试、实时事件。
- `tests/test_stream.py` 10 个用例。

### 决策
- 用 SSE 不用 WebSocket：纯单向、`EventSource` 重连自带 `Last-Event-ID`、
  复用 HTTP 的鉴权与反代。代价是没有双向通道，将来要客户端推消息得另开。

### 修复
- 事件名 `status_changed` 与前端写的 `status_change` 不一致，实时更新静默失效。
- 终态任务不开流导致「未连接」被当故障渲染。
- 窄窗口下表格最后一列被裁掉。

## [0.6.0] - 2026-12-04 · 租户配额

### 新增
- `task_slots` 表与 `src/agentd/slot.py`：并发名额绑定 `task_id` + `attempt`，
  `ON CONFLICT DO UPDATE` 幂等，心跳过期自动出局。
- `src/agentd/api/limits.py`：速率（Redis 固定窗口）与日额度（PG `COUNT`）在提交时校验。
- `agent_quota_rejections_total{reason}` 指标。

### 决策
- 并发名额用数据库行而不是 Redis 计数器：`SIGKILL` 时 `DECR` 不执行，
  Redis 方案会永久泄漏名额。代价是每个名额多一次写。

## [0.5.1] - 2026-12-04 · 工作区磁盘配额

### 新增
- `src/agentd/sandbox/quota.py`：ext4 project quota + loop 镜像，
  每任务工作区默认 64 MiB / 4096 inode。
- `src/agentd/sandbox/watchdog.py`：每秒巡检兜底。
- `scripts/setup_workspace_quota.sh`。

### 修复
- **`disk_mb` 原本只限制容器 `/tmp`，`/work` 无上限**——容器可写满宿主磁盘，
  放大成跨租户故障：A 写满盘，B 的任务因 `no space left on device` 随机失败，
  日志看起来像 B 自己的 bug。

## [0.5.0] - 2026-12-04 · Docker 沙箱执行

### 新增
- `src/agentd/sandbox/docker_sandbox.py`：每工具调用一个容器，
  内存 / CPU / 进程数 / 时长四重限制，根文件系统只读，默认禁网，输出各截断 64 KiB。
- `cleanup_orphans()`：按 `agentd.managed=true` 标签清理被杀进程留下的容器。

## [0.4.0] - 2026-12-04 · 持久化与断点恢复

### 新增
- `tasks.heartbeat_at` 与 `ix_tasks_status_heartbeat`，10 秒一次心跳，30 秒判死。
- `events` / `tool_calls` 落库，`GET /v1/tasks/{id}/events` 支持增量回放。
- 恢复时用带 `:recovery:<seq>` 后缀的投递 ID，绕开仍有效的 ARQ 租约。

## [0.3.0] - 2026-12-04 · 服务化

### 新增
- FastAPI 服务、ARQ 队列、worker、6 张表与迁移。
- `POST/GET /v1/tasks`、`/cancel`、`/retry`，Bearer 鉴权与租户隔离。

## [0.2.0] - 2026-12-04 · Agent 循环与工具注册表

### 新增
- `agent/loop.py`：多轮工具调用循环，工具超时与错误换路径。
- 五个内置工具：`fs_read` / `fs_write` / `shell` / `http_get` / `python_exec`。
- `resolve_in_workdir()` 防目录穿越与软链越界。

## [0.1.0] - 2026-12-04 · 骨架

### 新增
- 配置（pydantic-settings）、structlog JSON 日志、`trace_id` contextvar、
  `/healthz` 与 `/readyz`（前者不碰依赖）、`docker compose` 的 PG 与 Redis。
