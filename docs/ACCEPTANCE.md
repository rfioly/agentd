# 验收记录

每个阶段都是「写完 → 真跑 → 记下数字」三步，不是「写完就算过」。
下面每行都能在链接的文档或 `docs/results/` 的原始输出里追到。

| 阶段 | 验收证据 | 关键数字 |
|---|---|---|
| 0 骨架 | 7 个测试 | `/healthz` 不碰依赖（把 probe 换成会抛异常的函数仍 200）、`/readyz` 依赖挂时 503 并点名、每响应带 32 位 trace_id |
| 1 Agent 循环 | 工具循环测试 | 5 个内置工具，超时/未知工具/坏参数三条换路径都覆盖 |
| 2 服务化 | [acceptance/stage2.md](acceptance/stage2.md) | 50 passed；一次任务 9 条事件 `pending → running → 9×events → succeeded` |
| 3 持久化与恢复 | [acceptance/stage3.md](acceptance/stage3.md) | 69 passed；心跳间隔实测 10.008s；`kill -9` 后心跳停止 32.419s，重启 worker 后重新入队并完成，`attempts` 保持 1；增量回放 `after_seq=2` 返回 3..12 |
| 4 Docker 沙箱 | 本文件末节 | OOM 0.33s 被杀（`oom_killed=true`）；`pids_limit` 触发 `Cannot fork`；禁网时 `Network is unreachable`；`nano_cpus=0.5` 跑 2 秒墙钟得 1.01 CPU 秒 |
| 4.5 磁盘配额 | 本文件末节 | 32 MiB 配额下 `dd` 停在 31 MiB，`repquota -P` 显示 `31748/32768`；多个 project 互不影响 |
| 5 租户配额 | 本文件末节 | `rate_limit_rps=2` 打 6 次 → `202,202,429,429,429,429`；`quota_daily=1` 后全 429；`agent_quota_rejections_total{reason="rate"} 4` |
| 6 可观测性 | 本文件末节 | 126 passed；两个 target 都 `up`；Grafana 自动加载 10 个面板；一个 `trace_id` 同时出现在 HTTP 响应头、PG 行、容器标签、worker 日志 |
| 7 控制台与 SSE | [acceptance/stage7.md](acceptance/stage7.md) | 136 passed；10 条已结束任务的并发回放后 `pg_stat_activity` 为 6 个连接；`Last-Event-ID: 5` 只回 6–9 |
| 8 压测与文档 | [LOADTEST.md](LOADTEST.md) | 140 passed；准入层 88.3/s（500 请求 @ 50 并发，p50 549ms）；端到端 8.37/s（`max_jobs=32`）；单容器 264ms 中位；`kill -9` 后 7 个 running 任务全部恢復，终态数 4361+7=4368 |

## v1.0.0 发布准备验收（2026-12-07）

| 项 | 实测结果 |
|---|---|
| 静态检查 | `ruff check src tests scripts migrations` 0 错误；`ruff format --check src tests` 70 files formatted；`mypy`（strict）48 source files 0 错误 |
| 迁移校验 | `alembic check` 输出 `No new upgrade operations detected.`（无表结构漂移） |
| 回归测试 | `pytest -q` 173 passed, 6 skipped（含新增 3 份测试文件：OpenAI 客户端与 token 预算/畸形参数回灌、http_get SSRF/302/流式截断、trace2eval 确定性导出） |
| 跨仓联测 | `export_tasks_to_jsonl` 导出 3 条终态任务（1 成功 / 1 失败重试 / 1 超时），直接送入真实 `trace2eval build` 解析通过并自动生成 2 条回归用例（`case-001` score 8.5、`case-002` score 7.0） |

## v0.9.1 发布复核

| 检查 | 本地结果 |
|---|---|
| Python | `make check` 通过，Ruff 格式检查覆盖 64 个文件，mypy 覆盖 45 个源文件，pytest 154 项通过 |
| Web | `npm test` 7 项通过，类型检查和生产构建通过 |
| 迁移 | 在全新的 PostgreSQL 上升级到 `0004 (head)`，`alembic check` 输出 `No new upgrade operations detected.` |
| 分发与配置 | wheel 和 OpenAPI 的版本均为 `0.9.1`，Compose 配置通过校验，使用 Debian 官方源构建沙箱镜像成功 |
| 真实任务 | 临时 PostgreSQL、Redis 和实际 Docker 沙箱中，任务提交返回 202 并执行成功，`shell` 工具调用落库。SSE 回放 seq 1–9，`Last-Event-ID: 8` 续传 seq 9 后收到 `stream_end` |
| 演示和压测脚本 | 演示中查到容器生命周期，取消返回 200，重试响应 `attempts=2`。端到端压测脚本冒烟收到 3 个任务，3 个成功，0 个失败 |

这次端到端验证使用临时工作区，ext4 硬配额采用可选配置。历史配额实测见下节。
现有开发服务继续运行，托管 CI 待实际推送后验证。

## 阶段 4 的资源限制实测

沙箱的四条限制都是撞到边界才算验过，不是「配了就算」：

| 限制 | 触发方式 | 观测 |
|---|---|---|
| 内存 128 MiB | 分配 1 GiB | `exit=137` `OOMKilled=True`，0.33–0.49 秒 |
| 进程数 | fork 炸弹 | `sh: 0: Cannot fork`；**断言只能看 cgroup 的 `pids.max`，不能看 exit code**——bash 用 `&` 会把失败吞掉，退出码仍是 0 |
| 网络 | 不设 `network_disabled` 时连 `1.1.1.1:80` | 设了之后 `OSError: [Errno 101] Network is unreachable` |
| CPU 0.5 核 | 跑 2 秒墙钟 | 累计 1.01 CPU 秒 |

两个踩过的坑：`container.wait(timeout=N)` 超时抛的是
`requests.exceptions.ConnectionError`（`docker.errors` 里没有 `ReadTimeout`，
按后者捕会漏）；超时后容器仍在 `running`，必须 `kill()` 再取日志再
`remove(force=True)`，而 `kill` 之后日志里仍有杀之前已产出的输出——那部分不要丢。

## 阶段 4.5 的磁盘配额实测

`disk_mb` 原本只作用于容器 `/tmp`，`/work` 是完全无上限的宿主目录：`dd` 写 300 MB
就真的落了 315 MB。扩大使用范围后这是跨租户故障放大器——一个租户写满盘，其他租户的
任务会以 `no space left on device` 随机失败，日志看起来像它们自己的 bug。

三种做法都实测过：

| 做法 | 结果 | 结论 |
|---|---|---|
| tmpfs 挂 `/work` | 可行，但 `read_only=true` 时 `put_archive` 报 `rootfs is marked read-only`；宿主看不到产物；每并发吃 256 MB 内存 | 不用 |
| Docker `ulimit fsize` | 只限单文件。60 MB 通过、200 MB 截断在 64 MiB；5×60 MB 照样占 425 MB | 留作纵深防御 |
| ext4 project quota + loop 镜像 | 32 MiB 配额下停在 31 MiB，`repquota -P` 可查，多 project 互不影响 | 主手段 |

## 阶段 5 的配额固定在一个位置上

并发名额只能在 worker 认领的事务里数——提交时数不准，因为排队中的任务还没占槽位。
日额度只能在 PostgreSQL 里数——放 Redis 意味着重启就变成无限额度。速率限制反过来
放 Redis，因为它是固定窗口计数，丢一秒的计数不影响正确性，而写 PG 会让每个请求多一次写。

`SIGKILL` 场景是这套设计的试金石：Redis 计数器方案在进程被 `kill -9` 时 `DECR` 不执行，
名额永久泄漏；改成数据库行之后，心跳停止 30 秒槽位自动出局，重启即自愈。

## 阶段 6 的三条口径

- `/metrics` 采集失败时**不写 0**，只增 `agent_metrics_collector_errors_total`。
  写 0 会让看板显示「队列空了」，而真相是「看不见了」。
- `/metrics` **不返回 500**。Prometheus 会把整个 target 标 down，该进程所有指标一起消失。
- HTTP 指标的 route 标签用 `request.scope["route"].path` 模板，不用 `request.url.path`，
  否则每个任务 ID 都是一条新时间序列。

## 没有做到的部分

- **没有压测多机部署。** 所有数字都是单机 loopback，8.37/s 是测试过的本机配置中的最高端到端吞吐。
- **没有长稳测试。** 没有 24 小时曲线，内存增长未知。
- **真实云端模型延迟未入历史压测。** `v1.0.0` 已实现 OpenAI 兼容客户端（`openai_llm.py`）、token 指标/预算与畸形参数回灌并通过 `MockTransport` 单测；历史压测与默认 CI 仍走 `LocalLLM` 桩，真实云端延迟需配线上 key 后实测。
- **没有 TLS、没有反向代理、没有登录页、没有计费。**
- **终端演练已生成 GIF。** `docs/images/demo.gif` 基于 `scripts/demo.sh` 与 `export_trace2eval.py` 实跑输出录制；带人声解说的长录像暂未录制。
