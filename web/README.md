# agentd 控制台

Vue 3.5 + TypeScript 5.7（`strict` + `noUncheckedIndexedAccess` + `exactOptionalPropertyTypes`）
+ Vite 6 + Pinia。任务列表、详情、取消、重试、SSE 实时事件。

## 开发

```bash
npm ci
npm run dev        # http://127.0.0.1:5173
```

后端要在 `127.0.0.1:8000` 跑着。`vite.config.ts` 用 `server.proxy` 把
`/v1`、`/healthz`、`/readyz` 转发过去，所以浏览器只跟你说一个源，不用配 CORS。

```bash
npm run build      # vue-tsc --noEmit && vite build
npm run typecheck
```

## API key

没有登录页。打开页面先填 API key，存在 **`sessionStorage`**（关标签就没了）。
用 `npx tsx scripts/seed_dev.py` 之外的方式生成：

```bash
cd .. && .venv/bin/python scripts/seed_dev.py
```

**不要把 key 放进 `import.meta.env.VITE_*`。** Vite 会把它内联进 bundle，
任何人按 F12 都能读到。

## 实时事件

`src/api/sse.ts` 是手写的 `fetch` 流解析器，没有用 `EventSource`——后者不能
自定义请求头，带不了 `Authorization`。

两个实现细节值得记住：

- `TextDecoder(..., { stream: true })`：不加的话多字节字符被 chunk 边界切断会出乱码。
- `splitFrames()` 返回 `[已解析帧, 剩余不完整缓冲]`：网络分片不保证按帧边界到达。

断点续传靠 `Last-Event-ID` 请求头，服务端把它当 `after_seq`。`401/403/404`
不重试（重试也不会变），其余按指数退避，上限 15 秒。

## 结构

| 文件 | 职责 |
|---|---|
| `src/api/client.ts` | REST 调用、`ApiError`（带 `traceId`）、key 存取 |
| `src/api/sse.ts` | fetch 流解析、重连退避 |
| `src/stores/tasks.ts` | 列表与详情状态、`applyEvent` 单调守卫、`closeStream` |
| `src/views/TaskListView.vue` | 提交框、状态筛选、分页 |
| `src/views/TaskDetailView.vue` | 详情、事件时间线、取消与重试 |
| `src/components/` | 状态徽章、事件条目、key 输入 |

`applyEvent` 里 `if (event.seq <= lastSeq.value) return` 不是防御性代码：
重连后服务端会从 `after_seq` 重发，没有这条会出现重复事件。
