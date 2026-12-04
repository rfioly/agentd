/**
 * SSE 客户端。
 *
 * 为什么不用原生 `new EventSource(url)`：
 *   EventSource 不允许自定义请求头，而鉴权必须走 Authorization: Bearer。
 *   把 key 塞进 query 参数能绕过，但 key 会进 nginx access log、浏览器历史和
 *   Referer，属于典型的「能跑但会把凭据漏出去」。所以用 fetch + ReadableStream
 *   手写一个只覆盖本项目需要的 SSE 解析器。
 *
 * 手写要小心的三件事（都实际会出 bug）：
 *   1. 分帧：一个 chunk 可能是半帧，也可能是 3 帧半。必须维护 buffer，
 *      只处理以 \n\n 结尾的完整帧，剩下的留到下一轮。
 *   2. 多字节字符：TextDecoder 必须开 { stream: true }，否则中文字符被
 *      chunk 边界切断会变乱码。
 *   3. 重连位置：收到 `id:` 就记下来，重连时放进 Last-Event-ID 头。
 *      只在内存里记，不落盘——页面刷新后从头回放是可接受的。
 */

import { ApiError, authHeaders } from './client'
import type { TaskEvent } from '../types'

export interface StreamHandlers {
  onEvent: (event: TaskEvent) => void
  onEnd: () => void
  onError: (error: Error, willRetry: boolean) => void
  onOpen?: () => void
}

export interface StreamOptions {
  /** 最多重连几次。0 表示断开即放弃。 */
  maxRetries?: number
  /** 首次重连等待，之后指数退避。 */
  retryBaseMs?: number
  signal?: AbortSignal
}

interface ParsedFrame {
  id: string | null
  event: string | null
  data: string
}

/**
 * 把缓冲区里所有完整帧切出来，返回 [帧列表, 剩余buffer]。
 *
 * SSE 的帧分隔符是空行。规范允许 \r\n / \n / \r 三种换行，实际后端只会发
 * \n\n，但反代或某些中间件可能改写，所以三种都认。
 */
export function splitFrames(buffer: string): [ParsedFrame[], string] {
  const frames: ParsedFrame[] = []
  const separator = /\r\n\r\n|\n\n|\r\r/
  let rest = buffer

  for (;;) {
    const match = separator.exec(rest)
    if (match === null) break
    const raw = rest.slice(0, match.index)
    rest = rest.slice(match.index + match[0].length)
    if (raw.trim() === '') continue

    const frame: ParsedFrame = { id: null, event: null, data: '' }
    const lines = raw.split(/\r\n|\n|\r/)
    const dataLines: string[] = []
    for (const line of lines) {
      // 以冒号开头的是注释（keepalive 帧就是 `: keepalive`），直接丢。
      if (line.startsWith(':')) continue
      const colon = line.indexOf(':')
      const field = colon === -1 ? line : line.slice(0, colon)
      // 规范：冒号后如果紧跟一个空格，要吃掉那一个空格（只吃一个）。
      const rawValue = colon === -1 ? '' : line.slice(colon + 1)
      const value = rawValue.startsWith(' ') ? rawValue.slice(1) : rawValue
      if (field === 'id') frame.id = value
      else if (field === 'event') frame.event = value
      else if (field === 'data') dataLines.push(value)
    }
    frame.data = dataLines.join('\n')
    frames.push(frame)
  }

  return [frames, rest]
}

class TaskEventStream {
  private buffer = ''
  private lastEventId: string | null = null
  private retries = 0
  private closed = false
  private controller: AbortController | null = null

  constructor(
    private readonly taskId: string,
    private readonly handlers: StreamHandlers,
    private readonly options: StreamOptions,
  ) {}

  get isClosed(): boolean {
    return this.closed
  }

  close(): void {
    this.closed = true
    this.controller?.abort()
    this.controller = null
  }

  async start(): Promise<void> {
    const maxRetries = this.options.maxRetries ?? 5
    const base = this.options.retryBaseMs ?? 1000

    while (!this.closed) {
      try {
        await this.runOnce()
        // runOnce 正常返回 = 收到 stream_end 或服务端主动关流。
        if (!this.closed) this.handlers.onEnd()
        return
      } catch (error) {
        if (this.closed) return
        const err = error instanceof Error ? error : new Error(String(error))

        // 401/404 重试没有意义：key 错了重连一万次还是 401。
        const fatal =
          err instanceof ApiError && (err.status === 401 || err.status === 403 || err.status === 404)
        const canRetry = !fatal && this.retries < maxRetries
        this.handlers.onError(err, canRetry)
        if (!canRetry) return

        this.retries += 1
        const wait = Math.min(base * 2 ** (this.retries - 1), 15000)
        await new Promise((resolve) => setTimeout(resolve, wait))
      }
    }
  }

  private async runOnce(): Promise<void> {
    const controller = new AbortController()
    this.controller = controller
    const outer = this.options.signal
    const onOuterAbort = (): void => controller.abort()
    outer?.addEventListener('abort', onOuterAbort)

    try {
      const headers: Record<string, string> = {
        Accept: 'text/event-stream',
        ...authHeaders(),
      }
      if (this.lastEventId !== null) {
        headers['Last-Event-ID'] = this.lastEventId
      }

      const response = await fetch(`/v1/tasks/${this.taskId}/stream`, {
        headers,
        signal: controller.signal,
        cache: 'no-store',
      })

      if (!response.ok) {
        throw new ApiError(response.status, `stream failed: ${response.statusText}`, null)
      }
      if (response.body === null) {
        throw new Error('stream has no body')
      }

      this.handlers.onOpen?.()
      // 连接成功即重置退避，避免「连上-断-连上」累积到 15 秒。
      this.retries = 0
      this.buffer = ''

      const reader = response.body.getReader()
      const decoder = new TextDecoder('utf-8')
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        // stream: true 是关键——chunk 边界可能切断中文多字节序列。
        this.buffer += decoder.decode(value, { stream: true })
        const [frames, rest] = splitFrames(this.buffer)
        this.buffer = rest
        for (const frame of frames) {
          if (this.consume(frame)) return
        }
      }
      this.buffer += decoder.decode()
      const [tail] = splitFrames(this.buffer)
      for (const frame of tail) {
        if (this.consume(frame)) return
      }
    } finally {
      outer?.removeEventListener('abort', onOuterAbort)
      this.controller = null
    }
  }

  /** 返回 true 表示流应该结束。 */
  private consume(frame: ParsedFrame): boolean {
    if (frame.id !== null) {
      this.lastEventId = frame.id
    }
    if (frame.event === 'stream_end') {
      this.handlers.onEnd()
      this.closed = true
      return true
    }
    if (frame.event === 'task_event' && frame.data !== '') {
      try {
        const parsed = JSON.parse(frame.data) as TaskEvent
        this.handlers.onEvent(parsed)
      } catch {
        // 单帧 JSON 坏掉不该杀掉整条流：跳过它，后面的事件还有用。
      }
    }
    return false
  }
}

export function streamTaskEvents(
  taskId: string,
  handlers: StreamHandlers,
  options: StreamOptions = {},
): () => void {
  const stream = new TaskEventStream(taskId, handlers, options)
  void stream.start()
  return () => stream.close()
}
