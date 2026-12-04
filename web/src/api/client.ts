/**
 * HTTP 客户端。
 *
 * API key 存 sessionStorage 而不是 localStorage：localStorage 在同一个
 * 浏览器里跨标签页、跨重启永久共享，演示机被同事打开一次就把 key 留在
 * 那儿了。sessionStorage 关标签即失效，配合「每次演示前手动填」的用法
 * 更合适。
 *
 * key 绝不能进 import.meta.env.VITE_*：Vite 会把所有 VITE_ 前缀的变量
 * 编译进产物，任何人 F12 看 bundle 就能拿到。
 */

import type {
  CreateTaskInput,
  EventPage,
  Task,
  TaskAccepted,
  TaskDetail,
  TaskPage,
  TaskStatus,
} from '../types'

const KEY_STORAGE = 'agentd.apiKey'
const BASE = ''

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
    readonly traceId: string | null,
  ) {
    super(detail)
    this.name = 'ApiError'
  }
}

export function getApiKey(): string {
  return sessionStorage.getItem(KEY_STORAGE) ?? ''
}

export function setApiKey(key: string): void {
  if (key.trim() === '') {
    sessionStorage.removeItem(KEY_STORAGE)
    return
  }
  sessionStorage.setItem(KEY_STORAGE, key.trim())
}

export function authHeaders(): Record<string, string> {
  const key = getApiKey()
  return key === '' ? {} : { Authorization: `Bearer ${key}` }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers: {
      ...authHeaders(),
      ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }),
      ...init.headers,
    },
  })

  if (!response.ok) {
    // FastAPI 的错误体有两种形状：HTTPException 是 {detail}，
    // 校验失败是 {detail: [{msg, loc}]}。都归一成字符串，否则界面上
    // 会显示 [object Object]。
    let detail = response.statusText
    try {
      const body: unknown = await response.json()
      if (typeof body === 'object' && body !== null && 'detail' in body) {
        const raw = (body as { detail: unknown }).detail
        detail =
          typeof raw === 'string'
            ? raw
            : Array.isArray(raw)
              ? raw
                  .map((item) =>
                    typeof item === 'object' && item !== null && 'msg' in item
                      ? String((item as { msg: unknown }).msg)
                      : String(item),
                  )
                  .join('; ')
              : JSON.stringify(raw)
      }
    } catch {
      // 非 JSON 错误体（网关返回的 HTML 502 之类）就用 statusText。
    }
    throw new ApiError(response.status, detail, response.headers.get('X-Trace-Id'))
  }

  if (response.status === 204) {
    return undefined as T
  }
  return (await response.json()) as T
}

export interface ListTasksParams {
  status?: TaskStatus
  limit?: number
  cursor?: string
}

export const api = {
  createTask(input: string, signal: AbortSignal | null = null): Promise<TaskAccepted> {
    const body: CreateTaskInput = { input }
    return request<TaskAccepted>('/v1/tasks', {
      method: 'POST',
      signal,
      body: JSON.stringify(body),
    })
  },

  listTasks(params: ListTasksParams = {}, signal: AbortSignal | null = null): Promise<TaskPage> {
    const query = new URLSearchParams()
    if (params.status !== undefined) query.set('status', params.status)
    if (params.limit !== undefined) query.set('limit', String(params.limit))
    if (params.cursor !== undefined) query.set('cursor', params.cursor)
    const suffix = query.toString()
    return request<TaskPage>(`/v1/tasks${suffix === '' ? '' : `?${suffix}`}`, { signal })
  },

  getTask(id: string, signal: AbortSignal | null = null): Promise<TaskDetail> {
    return request<TaskDetail>(`/v1/tasks/${id}`, { signal })
  },

  cancelTask(id: string, signal: AbortSignal | null = null): Promise<Task> {
    return request<Task>(`/v1/tasks/${id}/cancel`, { method: 'POST', signal })
  },

  retryTask(id: string, signal: AbortSignal | null = null): Promise<Task> {
    return request<Task>(`/v1/tasks/${id}/retry`, { method: 'POST', signal })
  },

  listEvents(id: string, afterSeq = 0, limit = 200, signal: AbortSignal | null = null): Promise<EventPage> {
    const query = new URLSearchParams({ after_seq: String(afterSeq), limit: String(limit) })
    return request<EventPage>(`/v1/tasks/${id}/events?${query}`, { signal })
  },
}
