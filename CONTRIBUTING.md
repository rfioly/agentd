# 参与开发

## 环境

需要 Linux（或 WSL2）上的 Python 3.12、Docker、`node` 22。PostgreSQL 16 和
Redis 7 由 `docker compose` 提供。

```bash
cp .env.example .env
make up          # PostgreSQL + Redis
make migrate     # alembic upgrade head
make check       # lint + typecheck + test，提交前跑这个
```

## 提交前

`make check` 必须全绿。它等价于 CI 里跑的东西：

```bash
ruff check src tests scripts migrations
ruff format --check src tests
mypy
pytest -q
```

只改文档或前端时，分别用 `make format-check` 和 `cd web && npm run typecheck`。

## 改代码时的几条约定

- **不要为了通过测试而放宽 `mypy` 或 `ruff` 配置。** 需要豁免就写
  `[[tool.mypy.overrides]]` 并说明是哪个第三方库的问题。
- **测试里不要连真数据库以外的外部依赖。** 需要真实行锁的用例（`tests/test_events.py`、
  `tests/test_task_slots.py`）用临时 schema 跑真 PostgreSQL，其余用 SQLite 或 fakeredis。
- **新增指标要同时写进口径说明。** `README.md` 的「指标口径」一节存在的理由是：
  一个含义模糊的指标比没有指标更糟。
- **新增迁移必须能被 `alembic check` 通过**，否则 `make check` 里的
  `alembic check` 会失败。

## 目录

| 路径 | 内容 |
|---|---|
| `src/agentd/agent/` | Agent 循环、LLM 协议、工具注册表、上下文截断 |
| `src/agentd/api/` | HTTP 端点、限流、`/metrics`、SSE |
| `src/agentd/core/` | 日志、trace、指标注册表、慢查询、常量 |
| `src/agentd/sandbox/` | Docker 沙箱、资源上限、磁盘配额、巡检 |
| `src/agentd/tools/` | 五个内置工具与其沙箱包装 |
| `src/agentd/worker/` | ARQ 设置、任务执行、心跳、工作区管理 |
| `src/agentd/` 根 | 配置、ORM 模型、会话、依赖注入、任务状态机 |
| `web/` | Vue 3 + TypeScript 控制台 |
| `deploy/` | Prometheus 配置与告警规则、Grafana 数据源与看板 |
