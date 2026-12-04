# 阶段 7 验收：Vue 3 控制台 + SSE 事件流

记录于 2026-12-04。所有数字来自本机实测，不是估算。

## 交付范围

| 部分 | 文件 |
|---|---|
| SSE 端点 | `src/agentd/api/stream.py` |
| 配置 | `src/agentd/config.py`（`cors_origins` / `stream_keepalive_s` / `stream_budget_s`） |
| 应用装配 | `src/agentd/main.py`（挂 router、CORS 顺序） |
| 后端测试 | `tests/test_stream.py`（10 个用例） |
| 前端 | `web/`（Vue 3.5 + TS 5.7 + Vite 6 + Pinia，17 个源文件） |

## 自动化检查

```
pytest -q                     136 passed in 20.39s
ruff check src tests scripts migrations      All checks passed!
mypy                          Success: no issues found in 45 source files
vue-tsc --noEmit              通过
vite build                    dist/index-*.js 118.51 kB（gzip 46.04 kB）
```

## SSE 端点行为（curl 实测）

任务 `561904ce`，共 9 条事件。

| 场景 | 请求 | 结果 |
|---|---|---|
| 全量回放 | 不带 `Last-Event-ID` | 9 帧，末帧 `event: stream_end` |
| 断点续传 | `Last-Event-ID: 5` | 只回 `id: 6 7 8 9` |
| 已到末尾 | `Last-Event-ID: 9` | 无数据帧，只有 `stream_end` |
| 游标非法 | `Last-Event-ID: abc` | 400 |
| 无凭证 | 不带 Authorization | 401 |
| 跨租户读取 | B 的 key 读 A 的任务 | 404（不是 403） |
| 任务不存在 | 全零 UUID | 404 |

跨租户返回 404 而不是 403 是刻意的：403 会告诉调用方「这个 ID 存在，只是你没权限」。

## 并发与连接池

10 条流同时订阅同一个任务：

```
stream1..stream10   frames=9  end=1     全部一致
pg_stat_activity    6                    连接数没随流数线性增长
:8000 established   0                    流结束后无残留
```

连接数停在 6 而不是 16，验证了「流内每次查询开短命 session」这条设计：
如果复用请求作用域的 `Db`，10 条流会各占一个池槽位，默认池（5 + 10 溢出）
会直接打满，后续请求全部排队。

## 浏览器端到端

用 ego-browser 驱动真实 Chromium，全程无 mock。

| 检查项 | 结果 |
|---|---|
| 未填 key 时只显示输入框 | 通过 |
| 填 key 后跳 `/tasks` 并渲染提交框 | 通过（`title=任务列表 · agentd`） |
| 提交任务后跳详情页 | 通过 |
| 运行中状态标签 | `实时连接中`，徽章 `运行中`，已收到 4 条事件 |
| 完成后状态标签 | `任务已结束`，徽章 `成功`，9 条事件 |
| 事件中文标签 | 状态变更 / 开始回合 / 调用工具 / 工具结果 / 结束回合 |
| 取消 | 徽章变 `已取消`，取消按钮消失，出现重试按钮，标签 `任务已结束` |
| 重试 | 徽章回 `成功`，事件累积到 11 条（第 3 条 `{"reason":"retry","attempts":2}`） |
| 筛选按钮 | `全部 / 排队中 / 运行中 / 成功 / 失败 / 已取消 / 超时` |
| 表格横向滚动容器 | 存在，`scrollWidth == clientWidth == 926@1100px` |
| 页面横向溢出 | 无（1400 / 1200 / 1000 / 1100 四个宽度下 `documentElement.scrollWidth == clientWidth`） |

截图存于 `D:\poss_k2s\_tmp\shots\`。注：ego 截图把 1525 CSS px 压到 1398 图像 px
（dpr 1.1），右侧看似被切是缩放造成的，不是布局问题——在视口右缘钉一条 12px
红条后，截图里红条位置证明图像边界与视口边界不等。

## 这一阶段修掉的三个真 bug

都有明确证据，不是预防性改动。

1. **事件名写错导致实时状态更新静默失效。**
   后端 `src/agentd/task_state.py:42` emit 的是 `status_changed`（带 ed），
   前端写的是 `status_change`。`applyEvent` 里的判断永不命中，
   头部状态只能靠手动刷新才更新，且不报任何错。

2. **正常结束被渲染成故障。**
   打开一个已跑完的任务时不会开流（`onMounted` 里 `detailIsTerminal` 直接跳过），
   于是 `streaming === false` 被渲染成「未连接」。加 `streamDone` 与
   `detailIsTerminal` 两级判断后分三态：`实时连接中` / `事件流已结束` / `任务已结束`。

3. **窄窗口下表格最后一列消失。**
   五列定宽合计超过容器宽度，没有被 `overflow` 容器包住时 `created_at` 直接裁掉。
   加 `.table-wrap { overflow-x: auto }`。

## 已知限制

- **`LocalLLM` 只认三条固定指令**（`列出当前目录的文件` / `列出当前目录文件` /
  `list files in the current directory`）。其他输入任务直接 `failed`，
  错误信息是 `本地执行器仅支持列出当前目录的文件`。接真实模型后此限制消失。
- **没有登录页、没有计费、没有移动端适配**，与手册「明确不做」一致。
- **Vite dev server 只绑 127.0.0.1**。Windows 侧浏览器通过 WSL 的 localhost
  转发访问；换别的机器访问需要 `--host 0.0.0.0` 并放行防火墙。
- **`web/dist` 未纳入版本库**，需要 `npm run build` 现场生成。
