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
- [ ] 阶段 1 · Agent 循环 + 工具注册表
- [ ] 阶段 2 · 服务化：API + 队列 + Worker
- [ ] 阶段 3 · 持久化与断点恢复
- [ ] 阶段 4 · Docker 沙箱执行
- [ ] 阶段 5 · 多租户与配额
- [ ] 阶段 6 · 可观测性
- [ ] 阶段 7 · Vue 3 + TypeScript 控制台
- [ ] 阶段 8 · 压测、文档、演示
