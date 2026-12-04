# agentd

多租户 Agent 执行平台。给一个任务，平台在隔离沙箱里跑完，全程有事件流可回放。

## 本地起服务

```bash
cp .env.example .env
make up          # docker compose up -d：Postgres + Redis
make dev         # uvicorn --reload，http://localhost:8000
```

验证：

```bash
curl -s localhost:8000/healthz   # {"status":"ok"}
curl -s localhost:8000/readyz    # 依赖全通时 200，任一挂掉 503
```

## Docker 沙箱

`shell` 和 `python_exec` 每次调用启动一个容器。首次使用时运行 `make sandbox-image`，
再启动 worker `./.venv/bin/arq agentd.worker.settings.WorkerSettings`。沙箱禁止联网，
根文件系统只读，任务目录挂载为 `/work`。worker 使用宿主的数字 UID/GID 读写这个目录。

`disk_mb` 约束容器的 `/tmp` tmpfs。`/work` 是宿主 bind mount，其容量由宿主文件系统
管理。沙箱 stdout 和 stderr 各保留最多 64 KiB。

## 租户配额

提交任务按租户检查请求速率和日额度。速率窗口为 1 秒，日额度在 UTC 零点重置。超额请求返回
HTTP 429 和 `Retry-After`。每次接受的创建请求计入日额度，原任务的重试或恢复沿用原记录。

worker 认领时才占用并发名额。并发已满时任务保持 `pending`，并延迟重新投递。
名额随心跳续期，正常结束、取消或心跳过期后释放。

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
- [x] 阶段 5 · 多租户与配额
- [ ] 阶段 6 · 可观测性
- [ ] 阶段 7 · Vue 3 + TypeScript 控制台
- [ ] 阶段 8 · 压测、文档、演示
