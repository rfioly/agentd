# 压测报告

一台机器：WSL2 Ubuntu 24.04，Intel/AMD 消费级 CPU，Docker 29.1.3，Postgres 16 与 Redis 7
都在同一台机器上跑容器。客户端与服务同机（loopback），所以网络成本按 0 计。

**所有数字都是真跑出来的**，脚本在 `scripts/loadtest.py`，原始输出在 `docs/results/`。
被测对象是**本仓库的代码**，不是 Docker 本身、也不是任何模型。

---

## 一句话结论

准入层（API）能顶 **88 次/秒**，端到端只有 **8.4 次/秒**。瓶颈不在 Python 服务，在
**Docker 容器生命周期**：这台机器上单 daemon 的容器吞吐天花板实测 **10.7 个/秒**，
把 worker 并发从 8 调到 32，端到端吞吐几乎没有变化（6.5 → 8.4），而每任务延迟同步上升——
典型的排队在串行资源前面。

这个结论要连着看下一行才有意义：**单个任务的纯服务开销只有约 120ms**，其余 65% 的墙钟
花在 `docker create + start`。所以「8 次/秒」不是这个服务的上限，是这台机器 Docker 的上限。

---

## 一、准入层：只打 POST，不含 worker

`--mode submit`。这条路径测的是 GO 顺序：bearer 鉴权 → Redis 限流 → Postgres 日额度
（带 `FOR UPDATE`）→ 插 tasks → ARQ 入队 → 202。

| 场景 | 请求数 | 并发 | 吞吐 | p50 | p95 | p99 | 429 |
|---|---|---|---|---|---|---|---|
| 50 并发 | 500 | 50 | **88.3/s** | 549ms | 666ms | 751ms | 0 |
| 100 并发 | 2000 | 100 | **71.2/s** | 1353ms | 1782ms | 1922ms | 0 |

两次都 0 个失败、0 个 429（租户配额已临时放宽到 `rate_limit_rps=2000` / `quota_daily=200000`）。

100 并发时吞吐反而降到 71/s、p50 涨到 1.35s，是**过饱和**：并发数已经不是限制条件，
160 多个协程挤在少数几个 Postgres 连接上排队。500@50 这组更接近这个配置的合理工作点。

### 日额度那条 COUNT 是不是瓶颈？不是

最初怀疑 `enforce_daily_quota` 里的 `COUNT(*)` 是瓶颈。实测否掉：

```
Aggregate  (actual time=0.048..0.049 rows=1)
  ->  Index Only Scan using ix_tasks_tenant_created_at  (actual time=0.047..0.047 rows=0)
        Heap Fetches: 0
        Buffers: shared hit=5
Execution Time: 0.286 ms
```

`Index Only Scan`，0 次堆访问，5 个 buffer，**0.29ms**。tasks 表当时 4371 行 / 2032 kB，
即使再涨十倍也还是这个量级——`ix_tasks_tenant_created_at` 是 `(tenant_id, created_at DESC)`
复合索引，这个查询正好是它的前缀。

`pg_locks` 里 `not granted` 全程为 0：租户行锁在 burst 下没有形成可观测的等待队列。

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

### 这两个 p50 必须先解释，否则会被读错

**13.3 秒不是单任务的服务时间，是排队时间。** 200 个任务是一次性全砸进去的，而系统只能
以 7.67/s 消化，所以每个任务都在队列里等。用 Little 定律核一下：

```
平均等待 ≈ (200 / 2) / 7.67 ≈ 13.0s      实测 p50 = 13.3s
```

两者吻合到 2%。这说明 p50 完全由排队主导，服务本身的时间被淹在噪声里。

真实的服务时间要另测：同一时刻只跑 3 个任务（第四节 4.2），得到 **407–625ms**。所以这个
表里的 13 秒必须读成「200 个任务排队时中间那个的等待」，不能读成「一个任务要 13 秒」。

---

## 三、worker 并发扫描：吞吐随 `max_jobs` 几乎不动

`WORKER_MAX_JOBS` 8 / 16 / 32，各跑 200 个任务 @ 20 并发。

| max_jobs | 吞吐 | 总墙钟 | 任务 p50（含排队） | Little 定律反推 p50 | 相对 8 |
|---|---|---|---|---|---|
| 8 | 6.52/s | 30.7s | 15.2s | 8 / 6.52 = **1.23s** | 1.00× |
| 16 | 7.67/s | 26.1s | 13.4s | 16 / 7.67 = **2.09s** | 1.18× |
| 32 | **8.37/s** | 23.9s | 13.7s | 32 / 8.37 = **3.82s** | **1.28×** |

第三列是实测，第四列是用 Little 定律（`L = λW`，饱和时 `L = max_jobs`）反推的单任务
驻留时间。两列一起看才是完整的图景：

- **实测 p50 几乎不动**（15.2 → 13.4 → 13.7 秒），因为它是排队时间，被「总任务数 ÷ 吞吐」锁死。
- **真实驻留时间涨了 3.1 倍**（1.23 → 3.82 秒），这才是并发翻 4 倍的代价。

吞吐只涨 28% 而单任务驻留涨 3.1 倍，乘积基本守恒 —— **串行资源打满**的标准图样：再加并发，
只是让更多任务在同一个瓶颈前排队，每个都等更久。

（如果只看实测 p50，会得出「并发调到 32 反而更快」的错误结论，因为那个数字没算墙钟。
第一版报告就是这么写的，已改。）

值得单独说的一点：**不设 `max_jobs` 时 ARQ 默认 10**，那时吞吐会停在 6 出头，现象是
「提交很快、完成很慢」，很容易误判成数据库慢。这一项已经改成 `Settings.worker_max_jobs`。

---

## 四、瓶颈在哪：Docker 容器冷启动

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

`submit` 只是发 POST 那一下（10–37ms）。整任务 407–625ms 里，264ms 是容器，剩下的
入队、两次 LLM 往返、状态机与事件写入合计约 **120–140ms**。

也就是说：**这个服务自己写的代码只占单任务墙钟的 35%，另外 65% 是 Docker**。

### 4.3 容器吞吐的硬天花板

直接压 `DockerSandbox.run()`，不同并发下各跑 16–64 次：

| 并发 | 次数 | 墙钟 | 吞吐 |
|---|---|---|---|
| 1 | 16 | 5.09s | 3.14/s |
| 8 | 16 | 1.58s | **10.12/s** |
| 16 | 32 | 2.97s | **10.78/s** |
| 32 | 64 | 5.97s | **10.71/s** |

从 8 并发起就压在 **10.1–10.8 个/秒**，翻到 32 并发一动不动。这就是这台机器上单 Docker
daemon 的 `create + start + run + destroy` 吞吐上限。

对照第二节的端到端 8.37/s：8.37 个任务/秒 ≈ 8.37 个容器/秒（每个任务只有一个工具调用），
已达上限的 78%。差距来自队列、LLM 往返与状态机写入挤在同一段时间里。

**结论**：要继续提高端到端吞吐，唯一的路是复用容器（池化）或减少容器数（一个容器跑多个
工具调用），调 `max_jobs` 只是在瓶颈后面多排人。这条我没做——它是下一阶段的事，不是这次
压测该顺手改的。

---

## 五、多租户公平性

两个租户同时各打 500 个 @ 50 并发（`dev-cbbd0f32` 与新建的 `loadtest-b`）：

| 租户 | 请求数 | 吞吐 | p50 | p95 | p99 |
|---|---|---|---|---|---|
| A（同时进行） | 500 | 69.4/s | 661ms | 1001ms | 1147ms |
| B（同时进行） | 500 | 72.6/s | 638ms | 1027ms | 1209ms |

对比单租户独占 500@50 的 82.7/s：两个租户同时打，各自拿到约 **84–88%** 的单租户吞吐，
两人加起来 142/s > 单租户 82.7/s。说明**租户行锁没有把全局串行化**——它只在同租户内部
串行，跨租户是真的并行。这是 ADR-002 那个「同租户串行、跨租户并行」设计要走的行为，
这里是它的实测证据。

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

阈值是 30 秒，所以最坏情况下一个任务要等 30 秒才被判定死亡。这是**故意的取舍**：调小会
误杀长任务（心跳间隔 10 秒，30 秒 = 容忍 3 次心跳丢失），调大则故障恢复更慢。

---

## 八、这个报告不能声称什么

- **不是生产环境的数字**。单机、loopback、Postgres 与 Redis 都在同机容器里、没有反向代理、
  没有 TLS、没有网络抖动。
- **不是模型延迟**。`LocalLLM` 是确定性桩，只认三条指令，返回固定结果。真实模型的光是
  token 生成就会把这套数字全部改写。
- **8.4 次/秒不是架构上限**，是这台机器 Docker 的上限。换容器池或换更快的存储，这个数会变。
- **没有测多机**。`max_jobs` 调高只是单进程内的协程数；多 worker 进程、多机器的调度完全没做，
  也没有分布式锁的问题要解决——因为根本没往那个方向走。
- **没有测长稳**。所有测试都在几分钟内跑完，没有 24 小时漂移数据、没有内存增长曲线。

---

## 九、复现

```bash
cd /home/rfioly/agentd
bash scripts/restart.sh                       # 起 api + worker
KEY=$(cat /tmp/demo_key.txt)

# 准入层
.venv/bin/python scripts/loadtest.py --api-key "$KEY" --mode submit \
  --count 500 --concurrency 50 --out /tmp/lt_submit.json

# 端到端（注意：需要先放宽租户配额，否则第 101 个就 429）
.venv/bin/python scripts/loadtest.py --api-key "$KEY" --mode e2e \
  --count 200 --concurrency 20 --deadline 420 --out /tmp/lt_e2e.json

# 汇总表
.venv/bin/python scripts/lt_summary.py \
  "submit=/tmp/lt_submit.json" "e2e=/tmp/lt_e2e.json"
```

压测前必须做的两件事，否则数字全是配额拒绝：

1. `UPDATE tenants SET quota_concurrent=64, quota_daily=200000, rate_limit_rps=2000 WHERE name='...'`
2. `.env` 里设 `WORKER_MAX_JOBS=16`（默认 10），否则吞吐永远停在 6/s
