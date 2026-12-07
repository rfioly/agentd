# agentd

多租户 AI Agent 执行平台。任务进入队列后由异步 worker 调度，模型生成的命令与 Python 代码在隔离容器中执行，全程事件流可回放，支持导出至 [trace2eval](https://github.com/rfioly/trace2eval) 构建回归评测集。

![架构总览](docs/images/architecture.png)

### 实时演练（`scripts/demo.sh` + `export_trace2eval.py`）

![实时演练](docs/images/demo.gif)

![控制台](docs/images/console-list.png)


## 本地起服务

需要 Python 3.12、Linux 或 WSL2 的 Docker 与 Compose 插件。控制台另外需要 Node.js 22。
从仓库根目录初始化开发环境。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
test -f .env || cp .env.example .env
make up
make migrate
make sandbox-image
.venv/bin/python scripts/seed_dev.py
```

`seed_dev.py` 会生成本地租户和一次性显示的 API key。把 key 留在本机，在控制台输入框里使用。
数据库和 Redis 的开发端口默认绑定 `127.0.0.1`。已有 Compose 环境在重建相应服务容器后
采用新的端口绑定。

```bash
# 终端一，前台启动 API 和 worker
bash scripts/restart.sh

# 终端二，安装并启动控制台
make web-install
bash scripts/dev.sh
```

在 [本机控制台](http://127.0.0.1:5173) 提交「列出当前目录的文件」即可验证完整链路。
`Ctrl+C` 停止对应终端启动的进程。工作区硬配额的宿主准备见下文。

```bash
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```

## Docker 沙箱

`shell` 和 `python_exec` 每次调用启动一个容器。首次使用时运行 `make sandbox-image`，
再启动 worker `./.venv/bin/arq agentd.worker.settings.WorkerSettings`。沙箱禁止联网，
根文件系统只读，任务目录挂载为 `/work`。worker 使用宿主的数字 UID/GID 读写这个目录。

沙箱 stdout 和 stderr 各保留最多 64 KiB。

### 工作区磁盘配额

在运行 Docker 的 Linux 宿主安装 `quota` 和 `e2fsprogs` 后运行 `make workspace-init`，
再执行 `make migrate`。默认在 `/var/lib/agentd/workspaces` 挂载支持 project quota 的
ext4 loop 文件系统。初始化脚本会保留已有镜像与数据。可以在首次初始化前通过
`AGENTD_WORKSPACE_DISK_GB` 指定稀疏镜像的 GiB 上限。镜像的宿主占用可增长到该上限，部署时按上限预留空间。
释放后的块供 loop 文件系统复用。

每次执行的 `/work` 共享同一个工作目录，默认硬限额为 64 MiB 和 4096 个 inode。
Docker 的单文件大小限制和每秒巡检也会生效。`disk_mb` 同时限制容器 `/tmp` tmpfs。
工具结果报告 `quota_enforced`、`quota_exceeded` 和结束时采样的 `disk_usage_bytes`。

生产 worker 设置 `REQUIRE_WORKSPACE_QUOTA=true`，配额无法建立时任务失败。
本地开发默认允许临时目录降级，结果显示 `quota_enforced=false`。该路径使用单文件上限与
每秒巡检，写入在两次采样之间仍可能增长。worker 需要在已配置的挂载点通过非交互 sudo
执行 `chattr` 和 `setquota`。生产授权应限定到专用挂载点和工作目录。

## 租户配额

提交任务按租户检查请求速率和日额度。速率窗口为 1 秒，日额度在 UTC 零点重置。超额请求返回
HTTP 429 和 `Retry-After`。每次接受的创建请求计入日额度，原任务的重试或恢复沿用原记录。

worker 认领时才占用并发名额。并发已满时任务保持 `pending`，并延迟重新投递。
名额随心跳续期，正常结束、取消或心跳过期后释放。

## 控制台（web/）

Vue 3 + TypeScript 前端，与 API 同源部署时无需 CORS。

```bash
cd web
npm install
npm run dev        # http://localhost:5173，/v1 与 /readyz 代理到 8000
npm run build      # vue-tsc --noEmit + vite build，产物在 web/dist
```

开发时 Vite 与 API 在同一台宿主机。Vite 的 `server.proxy` 会把
`/v1`、`/healthz`、`/readyz` 转发到 `http://127.0.0.1:8000`。

API key 存在 sessionStorage，关闭标签页即清除；不进构建产物、不写 localStorage。
Key 用 `Authorization: Bearer` 走自定义头，不塞进 URL。

### 实时事件流

`GET /v1/tasks/{task_id}/stream` 是 SSE 端点，不是 WebSocket：

- 控制台用 `fetch` 读取 SSE，并在意外断开后携带最后处理的 `Last-Event-ID` 重连。
  服务端按该序号增量回放。收到 `stream_end` 后结束重连。
- 每帧格式 `id: <seq>` / `event: task_event` / `data: <EventOut JSON>`，
  `seq` 而非 UUID，因为 seq 能直接做 `WHERE seq > after_seq`。
- 权威数据源是 PostgreSQL：Redis pub/sub 只作唤醒信号，帧内容始终从库里取。
  否则客户端会收到两种形状的数据（Redis 消息里没有 `Event.id` 和 `created_at`）。
- 任务到终态后补完最后一批事件再发 `event: stream_end`，客户端据此停止重连。
- 跨租户访问返回 404 而不是 403，避免泄露任务 ID 是否存在。
- 鉴权和任务归属查询的 session 在响应开始前关闭。流内每次查询使用独立的短事务。
  Redis 订阅不可用时，流继续按间隔轮询 PostgreSQL。

`web/src/api/sse.ts` 是手写的 `fetch` 流解析器，因为 `EventSource` 不支持自定义
请求头。`TextDecoder` 必须开 `{stream: true}`，否则 chunk 边界切断中文会乱码。

### 真实模型接入（OpenAI 兼容）

默认 `LLM_PROVIDER=local` 使用确定性本地桩，方便零成本跑 CI 和压测。切到真实模型只需在 `.env` 配置：

```bash
LLM_PROVIDER=openai
LLM_BASE_URL=https://api.deepseek.com/v1   # 或其他 OpenAI 兼容端点
LLM_API_KEY=sk-...
LLM_MODEL=deepseek-chat
LLM_MAX_TASK_TOKENS=32000                  # 可选，防死循环烧 token
```

支持 429/5xx 退避重试、畸形工具参数 JSON 回灌模型自修，并把每轮 `prompt_tokens` / `completion_tokens` 记入 `turn_end` 事件与 `agent_llm_tokens_total` 指标。

### 导出轨迹到 trace2eval

把已完成的任务日志导出为 [trace2eval](https://github.com/rfioly/trace2eval) 标准 JSONL，自动标记 `failed`/`timeout` 为负反馈、`attempts > 1` 为重试，直接构建回归评测集：

```bash
.venv/bin/python scripts/export_trace2eval.py -o traces.jsonl
trace2eval build traces.jsonl -o evalset/
```

### 本地执行器限制

`LocalLLM` 是确定性桩，只认三条指令：`列出当前目录的文件`、`列出当前目录文件`、
`list files in the current directory`（先去掉尾部标点再 casefold 比对）。
其他输入会让任务以 `本地执行器仅支持列出当前目录的文件` 失败。接真实模型后此限制消失。

## 可观测性

`/metrics` 暴露 Prometheus 指标。执行 `docker compose up -d prometheus grafana` 启动监控栈。
worker 的指标在同机 `9102` 端口，指标定义集中在 `src/agentd/core/metrics.py`。

`agent_llm_tokens_total` 未统计：`LocalLLM` 不返回 usage，编造数字不如不报。

### 启动与验证

在原生 Linux Docker 或 WSL2 中，先启动 API 和 worker，分别监听
`127.0.0.1:8000` 和 `127.0.0.1:9102`。然后执行以下命令。

```bash
docker compose up -d prometheus grafana
curl -fsS http://127.0.0.1:9090/-/ready
curl -fsS http://127.0.0.1:3000/api/health
curl -fsS http://127.0.0.1:9090/api/v1/targets | python3 -c \
  'import json, sys; print([(t["labels"]["job"], t["health"]) for t in json.load(sys.stdin)["data"]["activeTargets"]])'
curl -fsS http://127.0.0.1:8000/metrics
curl -fsS http://127.0.0.1:9102/metrics
```

Prometheus 每 10 秒采集一次，保留 7 天。两个 target 应为 `agentd-api` 和
`agentd-worker`，状态均为 `up`。Grafana 在
[本机看板](http://127.0.0.1:3000/d/agentd/agentd) 自动加载 10 个中文面板，
数据源 UID 固定为 `prometheus`。用 `job` 切换进程，默认显示全部。

`WORKER_METRICS_PORT` 可调整 worker 端口，设为 0 时停用该端点。
`WORKER_METRICS_HOST` 默认是 `127.0.0.1`。修改
`API_PORT` 或 worker 端口后，将 Prometheus 中对应的 target 一并改为实际端口。
`METRICS_BUDGET` 控制实时采集的单项超时秒数，`SLOW_QUERY_MS` 控制慢 SQL 阈值。

本地 Compose 用 host 网络，让 Prometheus 直接访问宿主的 loopback，Grafana 也能
访问同一网络里的 `127.0.0.1:9090`。两个监控服务都只绑定 loopback。
在 bridge 网络中，`extra_hosts: ["host.docker.internal:host-gateway"]` 解析到宿主桥接
地址，无法访问只绑定 `127.0.0.1` 的宿主进程。如果服务都容器化，使用专用监控网络的
服务名作为 targets，并用 `http://prometheus:9090` 作 Grafana 数据源。若仍从宿主采集，
需在桥接地址上配置仅监控网络可访问的监听或代理。两端 `/metrics` 均无鉴权，生产环境
必须通过网络策略限制到监控网段。Grafana 的匿名 Viewer 配置用于本地演示。

本地手动启动时，若 Redis 中断导致 ARQ 退出，恢复 Redis 后重新启动 worker。
常驻部署使用服务管理器恢复退出的 worker。

### 指标口径

- `agent_tasks_total` 统计由 `running` 提交为终态的执行尝试，每次重试的终态各计一次。
  直接取消 `pending` 或恢复到 `pending` 的任务没有这次终态观察。任务时延从认领到终态，
  直方图覆盖 300 秒的任务上限。
- 工具计数按工具和结果记录，工具耗时和 HTTP 时延均按秒分桶。HTTP 用路由模板聚合，
  看板的 HTTP P95 按路由聚合且过滤 `/metrics`。沙箱启动次数记录启动阶段的结果。
- 队列按 ARQ 有序集合的作业到期时间分为 `ready` 和 `delayed`，活跃名额按数据库的
  有效执行租约计数。采集失败会增加 `agent_metrics_collector_errors_total`，保留上次
  成功的观察值，`/metrics` 仍返回 200。
- 配额计数在两个进程各自写入，跨进程看板按原因聚合。慢查询按净化后的语句形状
  分组。指标标签不带请求 ID、任务 ID、租户 ID、Bearer key、SQL 绑定参数或任务内容。
- LLM 记录调用次数、结果和耗时。当前 `LocalLLM` 不返回 usage，因此不统计 token。

API 与 worker 各有一个进程内 registry，指标在模块级注册。两边是独立部署的进程，
所以各自被抓取。共享目录模式会耦合两边的启动和清理，还要求在注册指标前建好
`PROMETHEUS_MULTIPROC_DIR`。`MultiProcessCollector` 属于
`prometheus_client.multiprocess`。本阶段使用 Prometheus 文本格式，
exemplar 需要 OpenMetrics 输出以及从 Grafana 到 trace 查询的额外连接，当前通过
trace ID 关联日志与容器。不部署 OpenTelemetry 或 Jaeger，时间序列保存在 Prometheus。

### 通过 Trace ID 定位工具执行

提交时取响应头 `X-Trace-Id`，任务 JSON 和数据库任务行使用同一标识。
以下命令从终端读 key，经标准输入传给 curl。

```bash
HEADERS=$(mktemp)
read -rsp 'API key: ' KEY
printf '\n'
printf 'Authorization: Bearer %s\n' "$KEY" | curl -fsS -D "$HEADERS" -X POST \
  -H @- -H 'Content-Type: application/json' \
  -d '{"input":"列出当前目录的文件"}' http://127.0.0.1:8000/v1/tasks
unset KEY
TRACE=$(awk 'tolower($1) == "x-trace-id:" {gsub(/\r/,"",$2); print $2}' "$HEADERS")
rm -f "$HEADERS"
printf '\ntrace=%s\n' "$TRACE"

docker compose exec -T postgres psql -U agentd -d agentd -v trace="$TRACE" <<'SQL'
SELECT id, status, trace_id FROM tasks WHERE trace_id = :'trace';
SQL

docker ps --filter "label=agentd.trace_id=$TRACE" --format '{{.ID}} {{.Status}}'
docker events --since 5m --until "$(date --iso-8601=seconds)" \
  --filter type=container --filter "label=agentd.trace_id=$TRACE" \
  --format '{{.Action}} {{.ID}}'
journalctl -u agentd-worker --no-pager | grep -F -- "$TRACE"
```

容器运行时可按 ID 执行 `docker logs`。短任务容器结束即删除，此时 Docker 的近期事件
仍可按标签关联。当 worker 直接在终端启动时，对其标准输出日志执行相同的过滤。
按查到的任务 ID 请求任务详情或事件列表，可以继续查看持久化的工具记录。

## 文档

| 文件 | 内容 |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | 组件图、一次提交的生命周期、三条恢复路径、四层资源限制、选型理由 |
| [docs/ADR.md](docs/ADR.md) | 八个决策记录，每条都写了代价 |
| [docs/LOADTEST.md](docs/LOADTEST.md) | 压测报告与原始数字，含「这个报告不能声称什么」 |
| [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) | 十个阶段的验收证据与实测数字，含「没有做到的部分」 |
| [docs/acceptance/](docs/acceptance/) | 阶段 2 / 3 / 7 的原始验收记录 |
| [docs/results/](docs/results/) | 压测原始 JSON 输出 |
| [CHANGELOG.md](CHANGELOG.md) | 每个里程碑改了什么、为什么 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 开发环境、提交前检查、代码约定 |

## 命令

```bash
make test        # pytest
make lint        # ruff check
make fmt         # ruff format + fix
make typecheck   # mypy --strict
make down        # 停容器
make logs        # 看容器日志
```

## 设计要点

**`/healthz` 与 `/readyz` 是两件事。** 前者只回答进程还在不在，不碰数据库；
后者真 ping DB 和 Redis。把 liveness 写成会查数据库的，数据库抖一下所有 Pod
一起重启，雪崩。

**trace_id 走 contextvar。** 一次任务全链路一个 ID，跨 async 边界自动携带。
不用传参是因为调用链十几层，中间任何 helper 忘了传就断了。

**日志是 JSON。** 一行一条，字段可查询。要人看的格式在本地开
`LOG_LEVEL=DEBUG` 再管道给 jq。

## 阶段

- [x] 阶段 0 · 骨架与本地环境
- [x] 阶段 1 · Agent 循环 + 工具注册表
- [x] 阶段 2 · 服务化：API + 队列 + Worker
- [x] 阶段 3 · 持久化与断点恢复
- [x] 阶段 4 · Docker 沙箱执行
- [x] 阶段 4.5 · 工作区磁盘配额
- [x] 阶段 5 · 多租户与配额
- [x] 阶段 6 · 可观测性
- [x] 阶段 7 · Vue 3 + TypeScript 控制台 + SSE 事件流
- [x] 阶段 8 · 压测、文档、演示
