# 决策记录

每个决定都写：当时在选什么、为什么选这个、代价是什么。代价这一栏是必须写的——只写好处
的决策记录，半年后自己都不敢照着改。

---

## ADR-001 队列用 arq，不用 Celery

**背景**：整个执行链路是 asyncio，LLM 调用、Docker SDK 调用、数据库访问全是 await。

**选择**：arq。

**为什么不选 Celery**：Celery 的 worker 是同步模型。在 asyncio 里桥接它，只要有一处用了
`time.sleep` 或同步 DB 驱动，整个事件循环就被卡住，而且现象是「偶发变慢」，很难归因。
arq 的作业函数本身就是协程，没有这层阻抗。

**代价**：arq 生态小，没有 Celery 那些 beat / flower / 结果后端的花样，监控要自己做（本项目
是自己打 `/metrics`）。作业语义也比 Celery 简单，重试策略要手写。

---

## ADR-002 并发名额存数据库，不用 Redis 计数器

**背景**：`quota_concurrent` 要限制「同一租户同时在跑几个任务」。

**选择**：`task_slots` 表，一行一个名额，主键 `task_id` 单列，靠 `heartbeat_at` 判活。

**为什么不选 Redis `INCR`/`DECR`**：进程被 `kill -9` 时 `DECR` 根本不执行，名额永久泄漏，
而且泄漏是累积的——跑一周后租户再也拿不到名额，日志里没有任何错误。另外 ARQ 重投递会让
同一任务占两次名额。

**代价**：每次抢名额要开事务、锁租户行。同租户的并发提交因此串行化。这个代价是故意的：
名额本来就是这个租户的独占资源，串行化正是要的效果。跨租户之间不互相阻塞。

**主键为什么是 `task_id` 而不是 `(task_id, attempt)`**：retry 会 `attempts += 1`，复合主键
会多插一行，占两个名额。任务的身份是 `task_id`，attempt 只是它的重试次数。

---

## ADR-003 磁盘配额用 ext4 project quota

**背景**：`/work` 是 bind mount，容器往里写没有上限，一个任务能写满宿主磁盘，然后所有租户
的任务一起报 `no space left on device`，错误看起来像各自任务自己的 bug。

**选择**：loop 挂载的 ext4 镜像 + `prjquota`，每个工作目录一个 project id。

**否掉的三个备选**：
- **tmpfs 挂 `/work`**：能限大小，但 ①开 `read_only=True` 后 `put_archive` 直接 400
  `container rootfs is marked read-only`；②宿主看不到产物，得自己递归拆 tar；③每并发吃
  256MB 内存。
- **`ulimit fsize`**：只限单个文件。实测 5 个 60MB 文件合计 425MB 全部写入——总量挡不住。
  而且单位是字节不是 512 块（按 512 块传 131072 得到的是 128KB 上限）。留下作纵深防御。
- **`--storage-opt size=`**：只对容器可写层生效，管不到 bind mount 进来的 `/work`。

**代价**：需要 root 配置 loop 镜像与 sudoers（只放 `setquota` / `chattr` / `repquota` 三条
绝对路径）。`QuotaUnavailable` 时要降级运行并把 `quota_enforced=false` 写进结果——不能
假装配额生效了。

---

## ADR-004 实时推送用 SSE，不用 WebSocket

**背景**：控制台要看到任务事件流的实时增量。

**选择**：`GET /v1/tasks/{id}/stream`，`text/event-stream`。

**为什么不选 WebSocket**：①事件流是纯单向的，WS 的双向能力用不上；②`EventSource` 重连时
自动带 `Last-Event-ID` 头，正好可以直接当 `after_seq` 游标，断线续传不用自己写状态机；
③复用现有 HTTP 鉴权、反向代理和 CORS 配置。

**代价**：浏览器对同域 `EventSource` 连接数有上限（HTTP/1.1 下 6 个），多标签页会互相挤。
需要自定义请求头时 `EventSource` 做不到，前端因此改成手写 fetch 流解析器——多写了一个
SSE 帧解析器，但换来了完全控制重连与鉴权。

**为什么流内每次查询开短命 session**：如果复用请求作用域的 session，一个长连接会永久占住
连接池的一个槽位。实测 10 路并发流，`pg_stat_activity` 只显示 6 个连接、`:8000` 残留
established 为 0。

---

## ADR-005 指标用两个独立 Registry

**背景**：API 和 worker 是两个进程，各自暴露 `/metrics`。

**选择**：`API_REGISTRY` 与 `WORKER_REGISTRY` 各自独立。

**为什么不用默认全局 Registry**：混用会产生大量恒 0 序列——worker 上出现
`agent_http_requests_total 0`，API 上出现 `agent_worker_active_tasks 0`。看板上这些 0 会被
读成「真的没有」，比缺指标更糟，因为它给了错误的确信。

**代价**：指标定义要放在模块级常量里、按归属分流；新增指标时必须决定它属于哪一边。

---

## ADR-006 限流 fail-open，日额度 fail-closed

**背景**：两个检查都依赖外部存储，都可能不可用。

**选择**：Redis 限流不可用时放行并记 warning；Postgres 日额度不可用时正常抛错。

**理由**：限流是防滥用的软约束，Redis 宕机时把整个 API 打成 503 是拿小事换大事。日额度是
计费与公平性的硬约束，放行意味着租户可以无上限提交。

**代价**：Redis 挂掉期间租户能绕过速率限制。这一点必须写进运维文档，不能假设限流永远生效。

---

## ADR-007 worker 并发用 `max_jobs` 配置，不写死

**背景**：ARQ 默认 `max_jobs=10`。不设这个值，端到端并发永远停在 10，而且现象是「提交很快、
完成很慢」，容易被误判成数据库瓶颈。

**选择**：`Settings.worker_max_jobs`，默认 10，可用 `WORKER_MAX_JOBS` 覆盖。

**代价**：并发调高后，同时存活的沙箱容器数同步上升，内存与磁盘配额会被先打满。压测时
必须先确认 `/var/lib/agentd/workspaces` 与宿主内存够用。

---

## ADR-008 LocalLLM 是确定性桩，不是模型

**背景**：这个项目的目标是执行运行时，不是 LLM 能力。

**选择**：`LocalLLM` 只认三条指令（`列出当前目录的文件` 及其变体），其余一律返回
`本地执行器仅支持列出当前目录的文件`。

**代价**：压测数字里包含这个桩的成本，不代表真实模型延迟。所以压测报告把「API 准入层」
和「端到端」分开报，端到端单列容器冷启动耗时（实测 251–289ms），让读者能把 Docker 的
成本从这个服务的成本里剥离出去。

---

## ADR-009 OpenAI 兼容客户端与 LocalLLM 双轨并行

**背景**：项目作为 Agent 执行平台，若完全没有真实模型客户端，无法验证真实工具调用的
畸形 JSON 容错、上游 429/5xx 重试与 token 预算控制；但若把 CI 和压测绑死在外部 API，
又会引入费用与抖动。

**选择**：新增 `OpenAICompatibleLLM`（复用 `httpx`，兼容 OpenAI / DeepSeek / Ollama 等
`/v1/chat/completions` 接口），由 `LLM_PROVIDER=local|openai` 切换；默认保持 `local` 供
CI、离线测试与执行层基准压测使用。畸形 `tool_calls.arguments` 不抛异常中断任务，转成
`parse_error` 按 `tool_error` 回灌给模型自修；token 用量进入 `turn_end` 事件与
`agent_llm_tokens_total` 指标，并支持 `LLM_MAX_TASK_TOKENS` 硬上限。

**代价**：不引入官方 `openai` SDK，只实现 Chat Completions 所需的非流式工具调用子集；
若后续需要 token 级打字机流式输出，再在客户端层增量补 SSE 解析。

---

## ADR-010 `http_get` 宿主机 SSRF 与流式内存防护

**背景**：阶段 4 把 `shell` 和 `python_exec` 关进了禁网 Docker 沙箱，但 `http_get` 仍跑在
宿主机 worker 进程。初版仅用 6 条静态主机名黑名单，且开启 `follow_redirects=True` 并整包
读取响应体——存在四类真实绕过：`127.0.0.2`/私网段/`100.64.0.0/10`（CGNAT）/IPv4 映射 IPv6、
域名解析到内网 IP、302 跳转回环、以及大响应流打爆宿主机内存。

**选择**：请求前异步解析 DNS 并用 `ipaddress` 校验全部解析 IP 必须为公网地址；关闭自动
重定向，最多 3 跳且逐跳复检目标地址；改用 `client.stream` 按 128 KiB 字节上限提前中断
连接。

**代价**：DNS 预检与实际建连之间仍存在极短窗口（DNS 重绑定）；生产级多租户部署应在此
基础上把 `http_get` 经由独立出口代理或隔离网络命名空间发出。
