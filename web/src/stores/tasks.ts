/**
 * 任务状态管理。
 *
 * 用 Pinia 不为了「全局状态」这四个字，是为了解决一个具体问题：
 * 任务详情页同时由三条路径更新数据——HTTP 拉取、SSE 推送、用户点取消/重试
 * 后的返回值。三条路径各写各的 setState 就会互相覆盖（典型症状：SSE 把
 * 状态推成 running，随后一个晚到的 HTTP 响应把它改回 pending）。
 * 收在一个 store 里、用 seq 单调性做守卫，比在组件里打补丁可靠。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { api, ApiError } from '../api/client'
import { streamTaskEvents } from '../api/sse'
import type { Task, TaskDetail, TaskEvent, TaskStatus } from '../types'
import { isTerminal } from '../types'

export const useTasksStore = defineStore('tasks', () => {
  const items = ref<Task[]>([])
  const nextCursor = ref<string | null>(null)
  const listLoading = ref(false)
  const listError = ref<string | null>(null)
  const statusFilter = ref<TaskStatus | null>(null)

  const detail = ref<TaskDetail | null>(null)
  const events = ref<TaskEvent[]>([])
  const detailLoading = ref(false)
  const detailError = ref<string | null>(null)
  const streaming = ref(false)
  // streamDone 用来区分「任务跑完、流正常关闭」与「从未连上 / 出错断开」。
  // 只用 streaming 一个布尔量时，正常结束会被渲染成故障「未连接」。
  const streamDone = ref(false)
  const streamError = ref<string | null>(null)
  const lastSeq = ref(0)

  let stopStream: (() => void) | null = null

  const hasMore = computed(() => nextCursor.value !== null)
  const detailIsTerminal = computed(() =>
    detail.value === null ? true : isTerminal(detail.value.status),
  )

  function errorText(error: unknown): string {
    if (error instanceof ApiError) {
      return error.traceId === null
        ? `${error.status} ${error.detail}`
        : `${error.status} ${error.detail} (trace ${error.traceId})`
    }
    return error instanceof Error ? error.message : String(error)
  }

  function mergeTask(task: Task): void {
    const index = items.value.findIndex((row) => row.id === task.id)
    if (index === -1) {
      items.value = [task, ...items.value]
      return
    }
    // 用副本替换而不是原地改字段：Vue 的响应式能追踪数组下标赋值，
    // 但原地改嵌套对象时，某些 watch 的 flush 时序会让人误以为没更新。
    items.value = items.value.map((row, i) => (i === index ? task : row))
  }

  async function loadFirstPage(): Promise<void> {
    listLoading.value = true
    listError.value = null
    try {
      const page = await api.listTasks({
        ...(statusFilter.value === null ? {} : { status: statusFilter.value }),
        limit: 20,
      })
      items.value = page.items
      nextCursor.value = page.next_cursor
    } catch (error) {
      listError.value = errorText(error)
    } finally {
      listLoading.value = false
    }
  }

  async function loadMore(): Promise<void> {
    if (nextCursor.value === null || listLoading.value) return
    listLoading.value = true
    try {
      const page = await api.listTasks({
        ...(statusFilter.value === null ? {} : { status: statusFilter.value }),
        limit: 20,
        cursor: nextCursor.value,
      })
      // 去重：翻页期间新任务插到队首会让 cursor 分页出现重叠项。
      const seen = new Set(items.value.map((row) => row.id))
      items.value = [...items.value, ...page.items.filter((row) => !seen.has(row.id))]
      nextCursor.value = page.next_cursor
    } catch (error) {
      listError.value = errorText(error)
    } finally {
      listLoading.value = false
    }
  }

  async function setFilter(status: TaskStatus | null): Promise<void> {
    statusFilter.value = status
    nextCursor.value = null
    await loadFirstPage()
  }

  async function submit(input: string): Promise<string> {
    const accepted = await api.createTask(input)
    await loadFirstPage()
    return accepted.id
  }

  async function loadDetail(id: string): Promise<void> {
    detailLoading.value = true
    detailError.value = null
    try {
      const fresh = await api.getTask(id)
      detail.value = fresh
      mergeTask(fresh)
    } catch (error) {
      detailError.value = errorText(error)
    } finally {
      detailLoading.value = false
    }
  }

  async function loadEvents(id: string): Promise<void> {
    try {
      const page = await api.listEvents(id, 0, 1000)
      events.value = page.items
      lastSeq.value = page.items.at(-1)?.seq ?? 0
    } catch (error) {
      detailError.value = errorText(error)
    }
  }

  function applyEvent(event: TaskEvent): void {
    // seq 单调守卫。重连补发与实时推送可能重叠，没有这道闸门会出现
    // 同一条事件渲染两遍，接着用户看到「同一个工具调用了两次」。
    if (event.seq <= lastSeq.value) return
    lastSeq.value = event.seq
    events.value = [...events.value, event]

    // status_changed 事件里带 status 时顺手更新头部状态，
    // 省掉一次 HTTP 轮询；最终一致性仍由 task_detail 兜底。
    // 名字是 status_changed（带 ed），来自 agentd/task_state.py:42，
    // 写成 status_change 会让实时状态更新静默失效。
    const status = event.payload['status']
    if (event.type === 'status_changed' && typeof status === 'string') {
      void refreshStatusQuietly(event.task_id)
    }
  }

  async function refreshStatusQuietly(id: string): Promise<void> {
    try {
      const fresh = await api.getTask(id)
      if (detail.value?.id === id) {
        detail.value = fresh
      }
      mergeTask(fresh)
    } catch {
      // 静默：这是优化路径，失败了靠下一次 SSE 或用户手动刷新。
    }
  }

  function openStream(id: string): void {
    closeStream()
    streaming.value = true
    streamDone.value = false
    streamError.value = null

    stopStream = streamTaskEvents(id, {
      onEvent: (event) => {
        applyEvent(event)
      },
      onEnd: () => {
        streaming.value = false
        streamDone.value = true
        void loadDetail(id)
      },
      onError: (error, willRetry) => {
        streamError.value = willRetry
          ? `连接中断，正在重试：${error.message}`
          : `连接中断：${error.message}`
        if (!willRetry) streaming.value = false
      },
      onOpen: () => {
        streamError.value = null
      },
    })
  }

  function closeStream(): void {
    stopStream?.()
    stopStream = null
    streaming.value = false
    streamDone.value = false
  }

  async function cancel(id: string): Promise<void> {
    const updated = await api.cancelTask(id)
    detail.value = updated
    mergeTask(updated)
  }

  async function retry(id: string): Promise<void> {
    const updated = await api.retryTask(id)
    detail.value = updated
    mergeTask(updated)
    // 重试会重置 attempts 并重新排队，事件序列也从新的 seq 开始，
    // 所以要把本地游标清掉，否则新事件全被单调守卫挡掉。
    events.value = []
    lastSeq.value = 0
    openStream(id)
  }

  function reset(): void {
    closeStream()
    items.value = []
    nextCursor.value = null
    detail.value = null
    events.value = []
    lastSeq.value = 0
    listError.value = null
    detailError.value = null
    streamError.value = null
  }

  return {
    items,
    nextCursor,
    listLoading,
    listError,
    statusFilter,
    detail,
    events,
    detailLoading,
    detailError,
    streaming,
    streamDone,
    streamError,
    lastSeq,
    hasMore,
    detailIsTerminal,
    loadFirstPage,
    loadMore,
    setFilter,
    submit,
    loadDetail,
    loadEvents,
    openStream,
    closeStream,
    cancel,
    retry,
    reset,
  }
})
