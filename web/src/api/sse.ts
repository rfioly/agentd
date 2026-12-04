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
  afterSeq?: number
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

function delay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    function done(): void {
      clearTimeout(timer)
      signal.removeEventListener('abort', done)
      resolve()
    }
    const timer = setTimeout(done, ms)
    signal.addEventListener('abort', done, { once: true })
    if (signal.aborted) done()
  })
}

class TaskEventStream {
  private readonly controller = new AbortController()
  private readonly headers = authHeaders()
  private lastSeq: number
  private retries = 0

  constructor(
    private readonly taskId: string,
    private readonly handlers: StreamHandlers,
    private readonly options: StreamOptions,
  ) {
    this.lastSeq = options.afterSeq ?? 0
  }

  close(): void {
    this.controller.abort()
  }

  async start(): Promise<void> {
    const maxRetries = this.options.maxRetries ?? 5
    const base = this.options.retryBaseMs ?? 1000
    const outer = this.options.signal
    const signal = this.controller.signal
    const onOuterAbort = (): void => this.close()
    outer?.addEventListener('abort', onOuterAbort, { once: true })
    if (outer?.aborted) this.close()

    try {
      while (!signal.aborted) {
        try {
          await this.runOnce(signal)
        } catch (error) {
          if (signal.aborted) return
          const err = error instanceof Error ? error : new Error(String(error))
          const fatal =
            err instanceof ApiError &&
            (err.status === 401 || err.status === 403 || err.status === 404)
          const canRetry = !fatal && this.retries < maxRetries
          this.handlers.onError(err, canRetry)
          if (!canRetry) return

          this.retries += 1
          await delay(Math.min(base * 2 ** (this.retries - 1), 15000), signal)
          continue
        }
        if (!signal.aborted) this.handlers.onEnd()
        return
      }
    } finally {
      outer?.removeEventListener('abort', onOuterAbort)
      this.close()
    }
  }

  private async runOnce(signal: AbortSignal): Promise<void> {
    const headers: Record<string, string> = {
      Accept: 'text/event-stream',
      ...this.headers,
    }
    if (this.lastSeq > 0) headers['Last-Event-ID'] = String(this.lastSeq)

    const response = await fetch(`/v1/tasks/${this.taskId}/stream`, {
      headers,
      signal,
      cache: 'no-store',
    })
    if (!response.ok) {
      throw new ApiError(response.status, `stream failed: ${response.statusText}`, null)
    }
    if (response.body === null) throw new Error('stream has no body')

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''
    try {
      if (signal.aborted) return
      this.handlers.onOpen?.()
      while (!signal.aborted) {
        const { done, value } = await reader.read()
        if (signal.aborted) return
        buffer += done ? decoder.decode() : decoder.decode(value, { stream: true })
        const [frames, rest] = splitFrames(buffer)
        buffer = rest
        for (const frame of frames) {
          if (signal.aborted || this.consume(frame)) return
        }
        if (done) throw new Error('事件流在收到结束信号前关闭')
      }
    } finally {
      await reader.cancel().catch(() => undefined)
      reader.releaseLock()
    }
  }

  /** Return true only when the server explicitly closes the task stream. */
  private consume(frame: ParsedFrame): boolean {
    if (frame.event === 'stream_end') return true
    if (frame.event !== 'task_event') return false

    const parsed = JSON.parse(frame.data) as TaskEvent | null
    if (
      parsed === null ||
      parsed.task_id !== this.taskId ||
      !Number.isSafeInteger(parsed.seq) ||
      parsed.seq < 1 ||
      (frame.id !== null && frame.id !== String(parsed.seq))
    ) {
      throw new Error('事件流包含无效事件')
    }
    if (parsed.seq <= this.lastSeq) return false

    this.handlers.onEvent(parsed)
    this.lastSeq = parsed.seq
    this.retries = 0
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
