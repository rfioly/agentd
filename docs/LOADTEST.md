# 压测报告

一台机器：WSL2 Ubuntu 24.04，Intel/AMD 消费级 CPU，Docker 29.1.3，Postgres 16 与 Redis 7
都在同一台机器上跑容器，客户端经回环地址访问服务。

**所有数字都是真跑出来的**，脚本在 `scripts/loadtest.py`，原始输出在 `docs/results/`。
被测对象是**本仓库的代码**，不是 Docker 本身、也不是任何模型。

---

## 一句话结论

本机历史样本中，准入层最高 **88.3 次请求/秒**，端到端最高 **8.37 个任务/秒**。
独立容器运行测试的最高观测值为 **10.78 次/秒**。这三组测试的负载不同，数据表明
容器执行是重要成本之一。要确定吞吐瓶颈，还需要同次实验的分段计时和资源利用数据。

历史 JSON 的任务延迟从收到 202 到客户端轮询观察到终态，包含服务端等待与轮询延迟。
从 v0.9.1 起，脚本以每个 POST 发出时作为起点，两个版本的延迟需按各自口径阅读。

---

## 一、准入层：只打 POST，不含 worker

`--mode submit`。这条路径测的是 GO 顺序：bearer 鉴权 → Redis 限流 → Postgres 日额度
（带 `FOR UPDATE`）→ 插 tasks → ARQ 入队 → 202。

| 场景 | 请求数 | 并发 | 吞吐 | p50 | p95 | p99 | 429 |
|---|---|---|---|---|---|---|---|
| 50 并发 | 500 | 50 | **88.3/s** | 549ms | 666ms | 751ms | 0 |
| 100 并发 | 2000 | 100 | **71.2/s** | 1353ms | 1782ms | 1922ms | 0 |

两次都 0 个失败、0 个 429（租户配额已临时放宽到 `rate_limit_rps=2000` / `quota_daily=200000`）。

100 并发时，吞吐下降到 71.2/s，p50 上升到 1.35s。50 并发在这两组样本中表现更好。
连接池配置为 5 个常驻连接加 10 个溢出连接。本次测试未采集分段等待时间。

### 日额度查询样本

一次 `COUNT(*)` 查询使用了租户与创建时间复合索引。

```
Aggregate  (actual time=0.048..0.049 rows=1)
  ->  Index Only Scan using ix_tasks_tenant_created_at  (actual time=0.047..0.047 rows=0)
        Heap Fetches: 0
        Buffers: shared hit=5
Execution Time: 0.286 ms
```

样本中查询耗时 0.286ms，索引命中 0 行。高任务量租户和不同数据分布下的查询成本仍需实测。

---

## 二、端到端：POST 到终态

`--mode e2e`。这个数字**包含** Docker create+start 与 `LocalLLM` 桩，所以不能直接当成
「服务性能」看，下文第三、四节把它拆开。

| 场景 | 任务数 | 并发 | 完成 | 吞吐 | 任务 p50 | 任务 p95 |
|---|---|---|---|---|---|---|
| 20 并发 | 200 | 20 | 200 | **7.67/s** | 13.3s | 22.5s |
| 50 并发 | 200 | 50 | 200 | **7.42/s** | 14.2s | 23.9s |

全部 `succeeded`，0 失败、0 超时、0 未完成。并发从 20 提到 50，吞吐不动、p50 涨 7%——
说明 20 并发时已经饱和，加并发只是让队列更长。

### 如何读任务延迟

p50 约为 13–14 秒，计入批量提交下排队、工具执行和客户端轮询。
20 并发样本中，最快观察到终态的任务为 2.665 秒。第四节的三个并发任务实验测得
407–625ms，两组负载和观察方式有差异。

---

## 三、worker 并发扫描

`WORKER_MAX_JOBS` 取 8、16 和 32，各跑 200 个任务，提交并发为 20。

| max_jobs | 吞吐 | 总墙钟 | 任务 p50 | 相对 8 |
|---|---|---|---|---|
| 8 | 6.52/s | 30.7s | 15.2s | 1.00× |
| 16 | 7.67/s | 26.1s | 13.4s | 1.18× |
| 32 | **8.37/s** | 23.9s | 13.7s | **1.28×** |

这组吞吐增幅为 28%。样本没有记录实际槽位占用轨迹。用槽位配置上限除以吞吐
只能在平均槽位占用达到上限时近似求出占槽时间。

---

## 四、容器运行与端到端样本

### 4.1 单个容器的成本

直接调 `DockerSandbox.run()`，绕开队列与 LLM，连跑 5 次 `ls`：

```
run 0: 281ms    run 1: 264ms    run 2: 289ms    run 3: 265ms    run 4: 251ms
```

五次都 exit=0，输出正确。**中位数 264ms**，方差很小（251–289ms）。

### 4.2 单任务的成本拆分

同一时刻跑 3 个任务，各自计时：

```
task 0: submit=37ms total=625ms events=9
task 1: submit=10ms total=407ms events=9
task 2: submit=11ms total=523ms events=9
```

这三个任务同时提交，记录的总墙钟为 407–625ms。4.1 节的 264ms 来自另一组
独立运行，既不能当作每个任务的容器时间，也无法据此拆出这些任务的非容器开销。

### 4.3 独立容器样本的吞吐

直接压 `DockerSandbox.run()`，不同并发下各跑 16–64 次：

| 并发 | 次数 | 墙钟 | 吞吐 |
|---|---|---|---|
| 1 | 16 | 5.09s | 3.14/s |
| 8 | 16 | 1.58s | **10.12/s** |
| 16 | 32 | 2.97s | **10.78/s** |
| 32 | 64 | 5.97s | **10.71/s** |

在所测 8 到 32 并发配置中，独立容器运行吞吐为 10.12–10.78/s。端到端样本峰值为
8.37/s，包含提交、排队、事件落库、容器执行和客户端轮询。两组数字适合分别报告。
进一步分析可在同一轮压测中同步采集容器生命周期及数据库、队列分段耗时。

---

## 五、多租户公平性

两个租户同时各打 500 个 @ 50 并发（`dev-cbbd0f32` 与新建的 `loadtest-b`）：

| 租户 | 请求数 | 吞吐 | p50 | p95 | p99 |
|---|---|---|---|---|---|
| A（同时进行） | 500 | 69.4/s | 661ms | 1001ms | 1147ms |
| B（同时进行） | 500 | 72.6/s | 638ms | 1027ms | 1209ms |

对比 500@50 单租户样本的 88.3/s，两租户在各自统计窗口内取得约 79% 和 82% 的
单租户吞吐。两份原始 JSON 的观测窗口长度不同，因此这里分别报告每个租户的吞吐。
同行通过租户行锁串行，跨租户允许独立提交。

---

## 六、配额拒绝路径

### 6.1 速率限制

把租户 `rate_limit_rps` 调到 2，然后一次打 6 个：

```
rate codes: [202, 202, 429, 429, 429, 429]
rate 429 Retry-After: 1 | Rate limit exceeded
```

前 2 个过，后 4 个全 429，`Retry-After: 1`（固定窗口的剩余秒数）。计数在 Redis
`rl:<tenant>:<epoch秒>`，TTL 2 秒。

### 6.2 日额度

把 `quota_daily` 调到 1：

```
daily codes: [429, 429, 429]
daily 429 Retry-After: 39148 | Daily task quota exhausted (1)
```

`Retry-After: 39148` 是到当天 UTC 24:00 的剩余秒数（约 10.9 小时）。这个值对客户端友好
——它知道该等多久，而不是盲目重试。

### 6.3 指标同步计数

```
agent_quota_rejections_total{reason="rate"} 4.0
agent_quota_rejections_total{reason="daily"} 3.0
```

和上面 4 次 + 3 次拒绝一一对上。拒绝是**可观测**的，不是只在日志里留一行。

---

## 七、崩溃恢复

### 7.1 `kill -9` worker

提交 40 个任务，等 4 秒让 7 个进入 running，然后 `kill -9`：

```
killing worker pid=680601 with SIGKILL

before kill:              after kill (2s):
succeeded  4361           succeeded  4361
running       7           running       7      ← 状态冻结，没人推进
slots         7           slots         7      ← 名额也没释放
```

`kill -9` 不给清理机会，所以 `running` 和名额都留在库里——这正是设计要处理的场景
（如果是优雅退出，`shutdown` 里会释放）。孤儿容器 0 个：容器在任务结束时就 remove 了，
此刻没在跑的自然没有残留。

### 7.2 重启后的回收

新 worker 起来，cron 每 15 秒扫一次 `coalesce(heartbeat_at, started_at) < now - 30s`：

```
t=3s   unfinished=7 slots=7 containers=0
...
t=27s  unfinished=7 slots=7 containers=0
t=30s  unfinished=7 slots=5 containers=0    ← 开始回收
t=33s  unfinished=0 slots=0 containers=0
```

**约 30 秒**后所有 7 个任务被判定死亡、状态改回 pending、名额出局，然后重新排队跑完：

```
final: succeeded 4368  cancelled 2  failed 1
leftover slots: 0
leftover containers: 0
```

`4361 + 7 = 4368`，一个不少。名额 0 残留、容器 0 残留、日志里 28 条 recover 相关记录。

30 秒为心跳过期阈值。启动扫描或每 15 秒的周期扫描识别过期任务，再重新入队。任务完成还包含排队和执行。开发机上的硬杀样本记录见阶段 3 原始验收。

---

## 八、这个报告不能声称什么

- **不是生产环境的数字**。单机、loopback、Postgres 与 Redis 都在同机容器里、没有反向代理、
  没有 TLS、没有网络抖动。
- **真实模型延迟待测。** `LocalLLM` 是确定性执行桩，只支持同一列目录意图的三个措辞。
- **8.37 次/秒是本机所测配置中的最高端到端吞吐。** 性能归因需要同一负载下的分段测量。
- **没有测多机**。`max_jobs` 调高只是单进程内的协程数；多 worker 进程、多机器的调度完全没做，
  也没有分布式锁的问题要解决——因为根本没往那个方向走。
- **没有测长稳**。所有测试都在几分钟内跑完，没有 24 小时漂移数据、没有内存增长曲线。

---

## 九、复现

端到端模式要求每条任务都被接收并观测到成功。提交被拒绝、执行失败或达到轮询时限时，
命令会返回非零退出码并保留统计字段。

```bash
# 先按 README 初始化，并在另一个终端运行 bash scripts/restart.sh。
read -rsp '开发压测租户的 API key: ' AGENTD_API_KEY
printf '\n'
export AGENTD_API_KEY

# 准入层
.venv/bin/python scripts/loadtest.py --mode submit \
  --count 500 --concurrency 50 --out /tmp/lt_submit.json

# 端到端（注意：需要先放宽租户配额，否则第 101 个就 429）
.venv/bin/python scripts/loadtest.py --mode e2e \
  --count 200 --concurrency 20 --deadline 420 --out /tmp/lt_e2e.json

# 汇总表
.venv/bin/python scripts/lt_summary.py \
  "submit=/tmp/lt_submit.json" "e2e=/tmp/lt_e2e.json"
```

压测前必须做的两件事，否则数字全是配额拒绝：

1. `UPDATE tenants SET quota_concurrent=64, quota_daily=200000, rate_limit_rps=2000 WHERE name='...'`
2. 复现 16 worker 并发样本时，在启动 worker 前设置 `WORKER_MAX_JOBS=16`。
